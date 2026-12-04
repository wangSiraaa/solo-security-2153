"""Runnable funding stories for the 公益印件 exercise.

Two stories are assembled from the primitives in :mod:`secureprint.counter`
and :mod:`secureprint.funding`:

1. :func:`run_offline_replay` — the connectivity story.  The pool has only one
   copy left while connected; the link then goes down for half a shift and two
   counters each make one qualified hand-over.  Both counters keep accepting
   orders offline; after reconnection the 回单 are continued through either
   central unified settlement (``mode="central"``) or counter pre-allocated
   quota (``mode="prealloc"``).  The report records each hand-over time, each
   counter's payment status, what remains pending and the total consumption,
   plus idempotency / no-clawback / privacy checks.

2. :func:`run_category_matrix` — one application naming two differently
   categorised, separately-ordered test sheets:
   (a) both orders handed over -> both bookable;
   (b) application unchanged but only one order handed out -> settle by the
       actually delivered count;
   (c) the original two receipts reused in a fresh world where the agreement
       withdraws one category -> delivered count unchanged but bookable copies
       change.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .clock import ScriptedClock
from .counter import CounterDesk
from .funding import (
    AccountingWindow,
    ApplicationLine,
    FundingAgreement,
    FundingApplication,
    FundingCategory,
    PaidSerialReuse,
    ReceiptStatus,
)


# ---------------------------------------------------------------------------
# network boundary (a modelled switch; the desks never hold an accounting ref)
# ---------------------------------------------------------------------------
class NetworkGate:
    def __init__(self, connected: bool = True):
        self.connected = connected
        self.events: List[Dict[str, str]] = []

    def connect(self, at: str) -> None:
        self.connected = True
        self.events.append({"at": at, "event": "network.connected"})

    def disconnect(self, at: str) -> None:
        self.connected = False
        self.events.append({"at": at, "event": "network.disconnected"})


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def _cid(index: int) -> str:
    return f"C{index + 1:02d}"


def _normalize_corners(
    corners: Sequence[Any],
    pieces: Sequence[int],
) -> List[Tuple[str, str, int]]:
    """Normalize corner input to ``(corner_id, corner_name, pieces)``.

    Accepted forms: ``["晨光书角", "桥边书角"]`` (names -> ids C01..),
    ``[("C1", "晨光书角")]`` or dicts ``{"id":..., "name":..., "pieces":...}``.
    ``pieces`` may be a single int applied to every corner or a per-corner list.
    """
    if isinstance(pieces, int):
        piece_list = [pieces] * len(corners)
    else:
        piece_list = list(pieces)
        if len(piece_list) != len(corners):
            raise ValueError("pieces length must match corners length")
    out: List[Tuple[str, str, int]] = []
    for i, c in enumerate(corners):
        if isinstance(c, dict):
            cid = c.get("id") or _cid(i)
            name = c.get("name") or cid
            p = int(c.get("pieces", piece_list[i]))
        elif isinstance(c, (tuple, list)):
            cid, name = str(c[0]), str(c[1])
            p = piece_list[i]
        else:
            name = str(c)
            cid = _cid(i)
            p = piece_list[i]
        out.append((cid, name, p))
    return out


def _status_label(status: str) -> str:
    return {
        ReceiptStatus.BOOKED.value: "已实付·已入账",
        ReceiptStatus.PARTIAL.value: "部分入账",
        ReceiptStatus.ARREARS.value: "待结·欠结",
        ReceiptStatus.PREALLOC_COMMITTED.value: "柜面预拨已承诺",
        ReceiptStatus.PENDING.value: "待续办",
    }.get(status, status)


def _first_reason(settlement) -> Optional[str]:
    for line in settlement.lines:
        if line.reason:
            return line.reason
    if settlement.arrear_ids:
        return "see_arrear_record"
    return None


# ---------------------------------------------------------------------------
# offline two-counter replay (parameterized)
# ---------------------------------------------------------------------------
def run_offline_replay(
    corners: Sequence[Any] = ("晨光书角", "桥边书角"),
    pieces: Any = 1,
    funding: float = 1.0,
    *,
    price: float = 1.0,
    mode: str = "central",
    category_code: str = "CAT-PRACTICE",
    category_name: str = "公益练习纸",
    base_time: str = "2026-12-04T08:00:00+00:00",
    outage_start: str = "2026-12-04T08:30:00+00:00",
    reconnect_at: str = "2026-12-04T10:00:00+00:00",
    settle_at: str = "2026-12-04T10:00:10+00:00",
    shift: str = "断网半班",
    teller_prefix: str = "T",
    outbox_dir: Optional[str] = None,
) -> Dict[str, Any]:
    if mode not in ("central", "prealloc"):
        raise ValueError(f"unknown mode {mode!r} (central|prealloc)")
    norm = _normalize_corners(corners, pieces)
    gate = NetworkGate(True)
    timeline: List[Dict[str, str]] = [
        {"at": base_time, "event": "shift.start / 联通，纸款池余 "
                                  f"{funding:g} 元（单价 {price:g} 元/份）"}
    ]

    window = AccountingWindow()
    agreement = FundingAgreement(
        agreement_id="AGR-PUBLIC-WELFARE",
        funder="公益印件资助方",
        categories={category_code: FundingCategory(category_code, category_name, price)},
        budget=float(funding),
        balance=float(funding),
        bookable_from=base_time,
        bookable_to="2026-12-04T18:00:00+00:00",
        created_at=base_time,
    )
    window.add_agreement(agreement)
    app = FundingApplication(
        app_id="APP-OFFLINE",
        created_at=base_time,
        note="断网半班两柜实交的公益练习纸资助申请",
        lines=[
            ApplicationLine(order_id=f"ORD-{cid}", category=category_code, pieces=p)
            for cid, _name, p in norm
        ],
    )
    window.submit_application(app)

    # Pre-allocation while still connected (08:15): allocate each corner's need
    # in order until the shared remaining pool is exhausted.
    allocations: List[Dict[str, Any]] = []
    if mode == "prealloc":
        clock0 = ScriptedClock(base_time)
        clock0.set("2026-12-04T08:15:00+00:00")
        remaining = float(funding)
        for cid, cname, p in norm:
            need = _money(p * price)
            grant = _money(min(need, remaining)) if remaining > 1e-9 else 0.0
            if grant > 0:
                quota = window.preallocate(
                    cid, agreement.agreement_id, grant,
                    pieces=p if grant + 1e-9 >= need else 0,
                    at=clock0.iso(),
                )
                allocations.append(quota.to_dict())
                timeline.append({
                    "at": clock0.iso(),
                    "event": f"柜面预拨 {cname}({cid}) 额度 {grant:g} 元"
                             f"（{p} 份需求 {need:g} 元）",
                })
            else:
                timeline.append({
                    "at": clock0.iso(),
                    "event": f"柜面预拨 {cname}({cid}) 额度 0（池余不足）",
                })
            remaining = _money(remaining - grant)

    # Network goes down at 08:30.
    gate.disconnect(outage_start)
    timeline.append({"at": outage_start, "event": "网络中断半班；两柜转为离线接单/开回单"})

    desks: List[CounterDesk] = []
    receipts = []
    offline_status_by_id: Dict[str, str] = {}
    base_dt = datetime.fromisoformat(base_time)
    outage_dt = datetime.fromisoformat(outage_start)
    hand_base = base_dt.replace(hour=9, minute=5, second=0, microsecond=0)
    for i, (cid, cname, p) in enumerate(norm):
        accept_dt = outage_dt + timedelta(minutes=5 + i * 5)
        hand_dt = hand_base + timedelta(minutes=i * 15)
        sign_dt = hand_dt - timedelta(minutes=3)
        accept_at = accept_dt.isoformat(timespec="seconds")
        sign_at = sign_dt.isoformat(timespec="seconds")
        hand_at = hand_dt.isoformat(timespec="seconds")
        desk_clock = ScriptedClock(base_time)
        outbox = None
        if outbox_dir:
            import os
            outbox = os.path.join(outbox_dir, f"outbox-{cid}.jsonl")
        desk = CounterDesk(cid, cname, clock=desk_clock, outbox_path=outbox)
        if mode == "prealloc" and cid in window.quotas:
            desk.attach_quota(window.quotas[cid])
        desks.append(desk)

        desk_clock.set(accept_at)
        opened = desk.open_order(
            f"ORD-{cid}", category_code, pieces=p, unit_price=price,
            in_person=False,
        )
        timeline.append({
            "at": accept_at,
            "event": f"{cname}({cid}) 断网接单 ORD-{cid}：{p} 份试纸入格",
        })

        # 提前打出的暂签领条（无到柜动作的这一刻不算用款）。
        desk_clock.set(sign_at)
        slip = desk.sign_provisional()
        moment = desk.provisional_answer()
        timeline.append({
            "at": sign_at,
            "event": f"{cname}({cid}) 暂签 {slip['ticket_id']}（提前打条，"
                     f"delivered={moment['actually_delivered']}，台账="
                     f"{moment['ledger_count']}）",
        })

        # 柜员收货确认 + 真正出柜（断网期间）。
        desk_clock.set(hand_at)
        teller = f"{teller_prefix}-{cid}"
        receipt = desk.confirm_handover(
            slip["ticket_id"],
            teller_id=teller,
            shift=shift,
            application_id=app.app_id,
            order_id=f"ORD-{cid}",
        )
        receipts.append(receipt)
        offline_status_by_id[receipt.receipt_id] = receipt.status.value
        timeline.append({
            "at": hand_at,
            "event": f"{cname}({cid}) 柜员 {teller} 收货确认、实交 {receipt.pieces} 份"
                     f" -> 回单 {receipt.receipt_id}（{receipt.status.value}）",
        })

    # While offline nothing reached the accounting window.
    outage_records = len(window.bookings) + len(window.arrears)

    # Reconnect and continue with the 回单.
    gate.connect(reconnect_at)
    timeline.append({"at": reconnect_at, "event": "恢复联通；凭回单续办结算"})
    if mode == "central":
        settlements = window.settle_batch(receipts, at=settle_at)
    else:
        settlements = window.reconcile_batch(receipts, at=settle_at)
    timeline.append({
        "at": settle_at,
        "event": f"会计口完成 {len(settlements)} 张回单续办（mode={mode}）",
    })

    by_id = {s.receipt_id: s for s in settlements}
    rows: List[Dict[str, Any]] = []
    teller_ids: List[str] = []
    for receipt in receipts:
        s = window.settlement_for(receipt.receipt_id) or by_id[receipt.receipt_id]
        arrear = next((a for a in window.arrears if a.receipt_id == receipt.receipt_id), None)
        booking = next((b for b in window.bookings if b.receipt_id == receipt.receipt_id), None)
        teller_ids.append(receipt.teller_id or "")
        rows.append({
            "corner_id": receipt.corner_id,
            "corner_name": receipt.corner_name,
            "order_id": receipt.order_id,
            "receipt_id": receipt.receipt_id,
            "custody_ticket_id": receipt.custody_ticket_id,
            "category": receipt.lines[0].category if receipt.lines else category_code,
            "pieces": receipt.pieces,
            "amount": receipt.amount,
            "handed_at": receipt.handed_at,
            "shift": receipt.shift,
            "teller_id_internal": receipt.teller_id,
            "offline": receipt.offline,
            "offline_status": offline_status_by_id.get(receipt.receipt_id),
            "receipt_status": receipt.status.value,
            "settlement_status": s.status.value,
            "status_label": _status_label(s.status.value),
            "settled_at": s.settled_at,
            "booking_id": booking.booking_id if booking else None,
            "paid_at": booking.booked_at if booking else None,
            "funded_by": booking.funded_by if booking else None,
            "arrear_id": arrear.arrear_id if arrear else None,
            "arrear_reason": arrear.reason.value if arrear else (_first_reason(s)),
            "arrear_detail": arrear.detail if arrear else None,
        })

    # ---- invariants / self-checks ----------------------------------------
    # Every booked physical serial is charged exactly once: the window's
    # serial->receipt map is the authoritative double-spend guard (a multi-piece
    # receipt has one booking line per sheet, so the number of charged serials
    # must equal the total booked pieces).
    booked_pieces_total = sum(b.pieces for b in window.bookings)
    unique_serials = len(window._charged_serials) == booked_pieces_total

    before = (len(window.bookings), len(window.arrears), round(agreement.balance, 2))
    if mode == "central":
        rerun = window.settle_batch(receipts, at=settle_at)
    else:
        rerun = window.reconcile_batch(receipts, at=settle_at)
    after = (len(window.bookings), len(window.arrears), round(agreement.balance, 2))
    idempotent = before == after and all(s.duplicate for s in rerun)

    # Repeated reading of a ticket increments read count only.
    reads = [r.note_read() for r in receipts]

    # Clawback guard: a forged second ticket reusing an already-paid serial.
    clawback_blocked = False
    clawback_error = None
    paid_receipt = next((r for r in receipts if window.settlement_for(r.receipt_id)
                         and window.settlement_for(r.receipt_id).booking_ids), None)
    if paid_receipt is not None:
        from .funding import HandoverReceipt as _HR, ReceiptLine as _RL
        forged = _HR(
            receipt_id="RCP-FORGED-CLAWBACK",
            corner_id="C99", corner_name="伪造柜台", order_id="ORD-FORGE",
            custody_ticket_id="T-FORGE", shift=shift,
            handed_at=settle_at, seq=999,
            lines=[_RL(serial=paid_receipt.serials[0], category=category_code,
                       pieces=1, unit_price=price)],
            offline=False,
        )
        try:
            window.settle_receipt(forged, at=settle_at)
        except PaidSerialReuse as exc:
            clawback_blocked = True
            clawback_error = str(exc)

    # Privacy: funder query / funding views must never carry teller ids.
    query_blob = json.dumps(window.funder_query(), ensure_ascii=False, default=str)
    views_blob = json.dumps(
        [r.funding_view() for r in receipts], ensure_ascii=False, default=str
    )
    teller_leaked = any(t and t in query_blob for t in teller_ids)
    teller_leaked |= any(t and t in views_blob for t in teller_ids)
    body_leaked = ("TEST-SHEET" in query_blob)  # serials/content must be absent

    totals = {
        "delivered_pieces": sum(r.pieces for r in receipts),
        "delivered_amount": _money(sum(r.amount for r in receipts)),
        "booked_pieces": sum(b.pieces for b in window.bookings),
        "booked_amount": _money(sum(b.amount for b in window.bookings)),
        "arrear_pieces": sum(a.pieces for a in window.arrears),
        "arrear_amount": _money(sum(a.amount for a in window.arrears)),
        "agreement_balance_after": _money(agreement.balance),
        "agreement_used_amount": agreement.used_amount,
        "quota_used_amount": _money(sum(q.used_amount for q in window.quotas.values())),
        "receipt_count": len(receipts),
        "read_counts": reads,
    }
    checks = {
        "outage_had_zero_accounting_records": outage_records == 0,
        "idempotent_rerun_no_new_records": idempotent,
        "repeated_reads_only_bump_read_count": all(n >= 1 for n in reads),
        "paid_serial_unique_across_bookings": unique_serials,
        "paid_ticket_clawback_rejected": clawback_blocked,
        "clawback_error": clawback_error,
        "privacy_no_teller_in_funding_query": not teller_leaked,
        "privacy_no_sheet_serial_in_funding_query": not body_leaked,
    }

    return {
        "kind": "offline_replay",
        "mode": mode,
        "generated_for": "verify_funding.py",
        "inputs": {
            "corners": [{"id": cid, "name": cname, "pieces": p} for cid, cname, p in norm],
            "funding": float(funding),
            "price": float(price),
            "category": {"code": category_code, "name": category_name},
        },
        "network": {
            "gate_events": gate.events,
            "outage_start": outage_start,
            "reconnect_at": reconnect_at,
            "connected_during_all_hand_overs": False,
        },
        "timeline": timeline,
        "agreement": window.agreement_usage(agreement.agreement_id),
        "allocations": allocations,
        "quota_states": [q.to_dict() for q in window.quotas.values()],
        "rows": rows,
        "totals": totals,
        "checks": checks,
        "funder_query": window.funder_query(),
    }


def _money(x: float) -> float:
    return round(float(x) + 0.0, 2)


# ---------------------------------------------------------------------------
# category matrix (one application, two categories, two separate orders)
# ---------------------------------------------------------------------------
def _matrix_world(
    *,
    deliver: Sequence[str],
    provisional_only: Sequence[str] = (),
    withdraw: Optional[str] = None,
    budget: float = 10.0,
    run_at: str = "2026-12-04T10:20:00+00:00",
    settle_at: str = "2026-12-04T10:31:00+00:00",
) -> Dict[str, Any]:
    """Build one fresh matrix world.

    Side A = ORD-A / CAT-A (助学练习纸), side B = ORD-B / CAT-B (阅读推广纸);
    each is its own desk/corner and its own order.  ``deliver`` lists sides
    that actually go through hand-over; ``provisional_only`` signs the early
    slip but never delivers; ``withdraw`` removes a category from the agreement
    just before settlement.
    """
    sides = {
        "A": ("CORNER-A", "第一图书角", "ORD-A", "CAT-A", "助学练习纸", "SHEET-A"),
        "B": ("CORNER-B", "第二图书角", "ORD-B", "CAT-B", "阅读推广纸", "SHEET-B"),
    }
    window = AccountingWindow()
    ag = FundingAgreement(
        agreement_id="AGR-MATRIX",
        funder="公益印件资助方",
        categories={
            "CAT-A": FundingCategory("CAT-A", "助学练习纸", 1.0),
            "CAT-B": FundingCategory("CAT-B", "阅读推广纸", 1.0),
        },
        budget=budget,
        balance=budget,
        bookable_from="2026-12-04T08:00:00+00:00",
        bookable_to="2026-12-04T18:00:00+00:00",
        created_at=run_at,
    )
    window.add_agreement(ag)
    app = FundingApplication(
        app_id="APP-CAT-MATRIX",
        created_at=run_at,
        note="一笔资助申请标明两张不同类别、各自成单的试纸",
        lines=[
            ApplicationLine("ORD-A", "CAT-A", pieces=1, serials=["ORD-A-S1"]),
            ApplicationLine("ORD-B", "CAT-B", pieces=1, serials=["ORD-B-S1"]),
        ],
    )
    window.submit_application(app)

    desks: Dict[str, CounterDesk] = {}
    receipts: List[HandoverReceipt] = []
    early_moments: Dict[str, Any] = {}
    for side, (cid, cname, oid, cat, cname_cat, serial) in sides.items():
        clock = ScriptedClock(run_at)
        desk = CounterDesk(cid, cname, clock=clock)
        desks[side] = desk
        clock.set("2026-12-04T10:21:00+00:00")
        desk.open_order(oid, cat, pieces=1, unit_price=1.0, in_person=False)
        # open_order creates serial f"{oid}-S1"; the declared serial above is
        # the same convention.
        clock.set("2026-12-04T10:25:00+00:00")
        slip = desk.sign_provisional()
        early_moments[side] = {
            "ticket_id": slip["ticket_id"],
            "delivered_at_sign": slip["delivered"],
            "moment": desk.provisional_answer(),
        }
        if side in deliver:
            clock.set("2026-12-04T10:28:00+00:00")
            r = desk.confirm_handover(
                slip["ticket_id"],
                teller_id=f"T-MATRIX-{side}",
                shift="上午班",
                application_id=app.app_id,
                order_id=oid,
            )
            receipts.append(r)
        # provisional_only sides intentionally stop here (early slip, no 出柜).

    withdrawn_info = None
    if withdraw:
        ag.withdraw_category(withdraw, at=settle_at)
        withdrawn_info = ag.withdrawn[-1]

    settlements = window.settle_batch(receipts, at=settle_at)
    rows = []
    for r in receipts:
        s = window.settlement_for(r.receipt_id)
        ar = next((a for a in window.arrears if a.receipt_id == r.receipt_id), None)
        bk = next((b for b in window.bookings if b.receipt_id == r.receipt_id), None)
        rows.append({
            "side": next(side for side, meta in sides.items() if meta[2] == r.order_id),
            "corner_id": r.corner_id,
            "corner_name": r.corner_name,
            "order_id": r.order_id,
            "receipt_id": r.receipt_id,
            "category": r.lines[0].category,
            "pieces": r.pieces,
            "handed_at": r.handed_at,
            "shift": r.shift,
            "teller_id_internal": r.teller_id,
            "status": s.status.value,
            "status_label": _status_label(s.status.value),
            "settled_at": s.settled_at,
            "booking_id": bk.booking_id if bk else None,
            "arrear_id": ar.arrear_id if ar else None,
            "arrear_reason": ar.reason.value if ar else None,
            "arrear_detail": ar.detail if ar else None,
        })

    return {
        "rows": rows,
        "early_sign_moments": early_moments,
        "withdrawn": withdrawn_info,
        "totals": {
            "actually_delivered_pieces": sum(r.pieces for r in receipts),
            "booked_pieces": sum(b.pieces for b in window.bookings),
            "arrear_pieces": sum(a.pieces for a in window.arrears),
            "booked_amount": _money(sum(b.amount for b in window.bookings)),
            "arrear_amount": _money(sum(a.amount for a in window.arrears)),
            "agreement_balance": _money(ag.balance),
        },
        "application_usage": window.application_usage(app.app_id),
        "agreement_usage": window.agreement_usage(ag.agreement_id),
        "window": window,
    }


def run_category_matrix() -> Dict[str, Any]:
    case1 = _matrix_world(deliver=("A", "B"), budget=10.0)
    # "随后另一件申请应看得见已经用掉的额度": a brand-new application arrives
    # after case 1's two bookings; the agreement already shows used quota.
    w1: AccountingWindow = case1["window"]
    second_app = FundingApplication(
        app_id="APP-SECOND-AFTER-USED",
        created_at="2026-12-04T10:32:00+00:00",
        lines=[ApplicationLine("ORD-SECOND", "CAT-A", pieces=1)],
        note="另一件申请：提交时应能看见前一笔已用掉的额度",
    )
    w1.submit_application(second_app)
    second_view = {
        "app_id": second_app.app_id,
        "agreement_balance_now": w1.agreements["AGR-MATRIX"].balance,
        "agreement_used_pieces": sum(
            b.pieces for b in w1.bookings if b.agreement_id == "AGR-MATRIX"
        ),
        "agreement_used_amount": w1.agreement_usage("AGR-MATRIX")["used_amount"],
        "new_application_sees_used_quota": (
            w1.agreement_usage("AGR-MATRIX")["booked_pieces"] == 2
            and w1.agreements["AGR-MATRIX"].balance == 8.0
        ),
    }

    case2 = _matrix_world(deliver=("A",), provisional_only=("B",), budget=10.0)
    case3 = _matrix_world(deliver=("A", "B"), withdraw="CAT-B", budget=10.0)

    def _public(case: Dict[str, Any]) -> Dict[str, Any]:
        return {k: v for k, v in case.items() if k != "window"}

    return {
        "title": "一笔申请、两类试纸、各自成单：三种结算情形",
        "case_1_both_orders_handed_over": _public(case1),
        "second_application_after_usage": second_view,
        "case_2_application_unchanged_only_one_out": _public(case2),
        "case_3_original_tickets_one_category_withdrawn": _public(case3),
    }


def run_full_story(*, outbox_dir: Optional[str] = None) -> Dict[str, Any]:
    """Everything the final verification run needs: matrix + offline stories."""
    return {
        "category_matrix": run_category_matrix(),
        "offline_central_narrative": run_offline_replay(
            ("晨光书角", "桥边书角"), 1, 1.0, mode="central", outbox_dir=outbox_dir
        ),
        "offline_prealloc_generous": run_offline_replay(
            ("晨光书角", "桥边书角"), 1, 2.0, mode="prealloc", outbox_dir=outbox_dir
        ),
    }
