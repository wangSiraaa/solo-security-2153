"""Counter desk (制版柜 / 图书角柜台) adapter for the funding programme.

A :class:`CounterDesk` owns a real :class:`~secureprint.service.ReleaseService`
for one counter/corner and drives the same safe custody flow as the rest of the
system:

    open order (无须本人到柜, in_person=False)
      -> place face-confirmed sheets into locked cells
      -> sign_claim()            # 暂签：提前打出领条，只预占格位，不交货
      -> deliver(..., teller, shift)  # 柜员收货确认 = 真正出柜
      -> HandoverReceipt         # 封纸条数/类别/手交班次，进回单 outbox

The desk has **no reference to the accounting window**, so it keeps accepting
orders and issuing receipts while the link is down.  Receipts are appended to an
optional JSONL outbox (回单册) so they survive and can be replayed after
reconnection ("凭回单续办").

In the 柜面预拨额度 mode the desk holds a :class:`~secureprint.funding.CounterQuota`
granted while online; at hand-over it commits the pieces locally against the
float and marks the receipt ``prealloc_committed``.
"""

from __future__ import annotations

import itertools
import json
import os
from typing import Any, Dict, List, Optional

from .clock import ScriptedClock
from .funding import (
    CounterQuota,
    HandoverReceipt,
    ReceiptLine,
    ReceiptStatus,
)
from .service import ReleaseService
from .store import CustodyStore


class CounterDesk:
    def __init__(
        self,
        corner_id: str,
        corner_name: Optional[str] = None,
        *,
        clock: Optional[ScriptedClock] = None,
        store_path: Optional[str] = None,
        outbox_path: Optional[str] = None,
    ):
        self.corner_id = corner_id
        self.corner_name = corner_name or corner_id
        self.clock = clock or ScriptedClock()
        self.store = CustodyStore(store_path) if store_path else None
        self.svc = ReleaseService(store=self.store, clock=self.clock)
        self.outbox_path = outbox_path
        if outbox_path:
            parent = os.path.dirname(os.path.abspath(outbox_path))
            os.makedirs(parent, exist_ok=True)
        self.receipts: List[HandoverReceipt] = []
        self._receipt_seq = itertools.count(1)
        self._serial_category: Dict[str, str] = {}
        self._serial_price: Dict[str, float] = {}
        self._order_meta: Dict[str, Dict[str, Any]] = {}
        self._last_ticket_id: Optional[str] = None
        self.quota: Optional[CounterQuota] = None

    # -- setup / order intake (works offline) -------------------------------
    def attach_quota(self, quota: CounterQuota) -> CounterQuota:
        if quota.corner_id != self.corner_id:
            raise ValueError(
                f"quota {quota.quota_id} belongs to {quota.corner_id}, "
                f"not desk {self.corner_id}"
            )
        self.quota = quota
        return quota

    def open_order(
        self,
        order_id: str,
        category: str,
        *,
        pieces: int = 1,
        unit_price: float = 1.0,
        in_person: bool = False,
        recipient: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Accept an order and place its confirmed test/practice sheets.

        The book-corner order is ``in_person=False`` by default: the corner may
        send any teller of the day.  Each piece is a distinct physical sheet in
        its own locked cell (the core model is one sheet per cell).
        """
        if pieces < 1:
            raise ValueError("pieces must be >= 1")
        rec = recipient or self.corner_id
        # Commitment/job first: registering a physical sheet requires the job.
        # The book-corner order is in_person=False by default (当天任一柜员).
        self.svc.sign_commitment(
            rec,
            order_id,
            in_person=in_person,
            note=f"图书角 {self.corner_name}({self.corner_id}) 订单 {order_id}；"
                 f"资助类别 {category}；无须本人到柜，当天任一柜员可提货",
        )
        self.svc.submit_job(order_id, rec, pages=pieces, in_person=in_person)
        cell_ids: List[str] = []
        serials: List[str] = []
        for page in range(1, pieces + 1):
            cell_id = f"CELL-{self.corner_id}-{order_id}-P{page}"
            serial = f"{order_id}-S{page}"
            self.svc.add_cell(cell_id, owner=rec)
            self.svc.place_confirmed_sheet(
                serial, order_id, page, rec, cell_id
            )
            cell_ids.append(cell_id)
            serials.append(serial)
            self._serial_category[serial] = category
            self._serial_price[serial] = unit_price
        self._order_meta[order_id] = {
            "category": category,
            "pieces": pieces,
            "unit_price": unit_price,
            "recipient": rec,
            "cell_ids": cell_ids,
            "serials": serials,
        }
        return {
            "order_id": order_id,
            "corner_id": self.corner_id,
            "recipient": rec,
            "category": category,
            "pieces": pieces,
            "cell_ids": cell_ids,
            "serials": serials,
        }

    # -- provisional sign (暂签): early slip, no delivery -------------------
    def sign_provisional(self, recipient: Optional[str] = None) -> Dict[str, Any]:
        """Call the existing 暂签 entry; returns the slip dict (delivered=False)."""
        rec = recipient or self.corner_id
        outcome = self.svc.sign_claim(rec)
        self._last_ticket_id = outcome.ticket_id
        return self.svc.ticket(outcome.ticket_id)

    # -- real hand-over with teller confirmation -> sealed receipt ----------
    def confirm_handover(
        self,
        ticket_id: Optional[str] = None,
        *,
        teller_id: str,
        shift: str,
        application_id: Optional[str] = None,
        order_id: Optional[str] = None,
    ) -> HandoverReceipt:
        """Perform the explicit delivery and seal the funding receipt.

        This is the ONLY place a counter creates a :class:`HandoverReceipt`, so
        receipts correspond exactly to real out-of-counter hand-overs.
        """
        tid = ticket_id or self._last_ticket_id
        if tid is None:
            raise RuntimeError("no provisional claim ticket available to hand over")
        slip_before = self.svc.ticket(tid)
        # Explicit delivery with the teller's receipt confirmation + shift.
        outcome = self.svc.deliver(
            tid,
            present=True,
            received_by=teller_id,
            shift=shift,
        )
        slip = self.svc.ticket(tid)
        # Resolve the order id from the ticket's recipient metadata when the
        # caller did not pass it explicitly.
        oid = order_id or self._order_id_for_recipient(slip["recipient"])
        meta = self._order_meta.get(oid, {})

        lines: List[ReceiptLine] = []
        for serial in outcome.sheets:
            category = self._serial_category.get(
                serial, meta.get("category", "UNCLASSIFIED")
            )
            price = float(self._serial_price.get(
                serial, meta.get("unit_price", 1.0)
            ))
            lines.append(ReceiptLine(
                serial=serial, category=category, pieces=1, unit_price=price
            ))

        seq = next(self._receipt_seq)
        receipt = HandoverReceipt(
            receipt_id=f"RCP-{self.corner_id}-{seq:04d}",
            corner_id=self.corner_id,
            corner_name=self.corner_name,
            order_id=oid,
            custody_ticket_id=tid,
            shift=shift,
            handed_at=slip["delivered_at"] or self.clock.iso(),
            lines=lines,
            seq=seq,
            application_id=application_id,
            teller_id=teller_id,
            offline=True,
            issued_at=self.clock.iso(),
            status=ReceiptStatus.PENDING,
        )

        # Counter pre-allocated quota: commit locally while offline if room.
        if self.quota is not None:
            if self.quota.can_commit(receipt.amount, receipt.pieces):
                self.quota.commit(receipt.amount, receipt.pieces)
                receipt.status = ReceiptStatus.PREALLOC_COMMITTED
                receipt.prealloc_id = self.quota.quota_id
                receipt.committed_at = receipt.handed_at
            # else: leave PENDING; after reconnect it falls back to the shared
            # agreement balance (and may become an arrear if the pool is empty).

        self.receipts.append(receipt)
        self._append_outbox(receipt)
        self._last_ticket_id = None
        return receipt

    def _order_id_for_recipient(self, recipient: str) -> Optional[str]:
        for oid, meta in self._order_meta.items():
            if meta.get("recipient") == recipient:
                return oid
        # Fall back to the single order this desk opened.
        if len(self._order_meta) == 1:
            return next(iter(self._order_meta))
        return None

    def _append_outbox(self, receipt: HandoverReceipt) -> None:
        if not self.outbox_path:
            return
        with open(self.outbox_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(receipt.to_dict(), ensure_ascii=False) + "\n")

    def load_outbox(self) -> List[Dict[str, Any]]:
        """Read the durable 回单册 (used to continue after reconnect)."""
        if not self.outbox_path or not os.path.exists(self.outbox_path):
            return []
        rows: List[Dict[str, Any]] = []
        with open(self.outbox_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        return rows

    # -- convenience --------------------------------------------------------
    def provisional_answer(self) -> Dict[str, Any]:
        """The Stage-A three-answer snapshot for the current live slip."""
        if self._last_ticket_id is None:
            return {"has_live_slip": False}
        tid = self._last_ticket_id
        who = self.svc.who_received(tid)
        cell = next(
            (c for c in self.svc.cells() if c["cell_id"] in self.svc.ticket(tid)["cell_ids"]),
            None,
        )
        return {
            "ticket_id": tid,
            "actually_delivered": bool(who["delivered"]),
            "who_received": who,
            "ledger_count": len(self.svc.ledger_entries()),
            "cell": cell,
            "cell_reusable": bool(
                cell is not None
                and cell["sheet_serial"] is None
                and cell["signed_to"] is None
            ),
        }
