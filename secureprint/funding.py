"""Funding / settlement layer for the public-welfare practice-paper programme.

Business rule (the whole point of the exercise):

    The funder pays only for paper that has *actually left the counter*
    (确实出柜).  A provisional sign (暂签 / an early-printed claim slip) only
    reserves cells; re-reading the same receipt ticket changes nothing; paper
    voided before hand-over never reaches a receipt.  Only a
    :class:`HandoverReceipt` produced from a real delivery can be settled, and
    each receipt / physical sheet is settled at most once.

The layer keeps three things separate, mirroring the release service:

* :class:`FundingAgreement` — the accounting window's *active agreement*: which
  funding categories it covers, its remaining usable balance (尚可支用余额) and
  the bookable time window (可入账时段);
* :class:`FundingApplication` — a funder application whose lines name orders
  and categories (one application may carry several categories, each order is
  its own 单);
* :class:`HandoverReceipt` — the 收货票 / 回单 sealed by the 制版柜 at the real
  hand-over, recording the taken sheets, their categories and the hand-over
  shift (and, internally, the receiving teller).

:class:`AccountingWindow` turns receipts + applications into
:class:`BookingRecord` (真实入账 / paid) or :class:`ArrearRecord` (欠结 /
pending settlement).  It is idempotent per receipt and guards every serial
against being charged twice — an already-paid ticket can never be clawed back
and reused for another payment.

The funder-facing query (:meth:`AccountingWindow.funder_query` and
:meth:`HandoverReceipt.funding_view`) deliberately contains **no document body
and no teller identity**; funding only needs category-level quantities, money
and payment status.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence

from .clock import parse_instant


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# errors / enums
# ---------------------------------------------------------------------------
class FundingError(Exception):
    """Base class for funding/settlement refusals."""


class PaidSerialReuse(FundingError):
    """A physical sheet already charged under one paid ticket is presented again."""


class UnknownReceipt(FundingError):
    """No hand-over receipt with the given id is known to the accounting window."""


class ReceiptStatus(str, Enum):
    PENDING = "pending"                         # 离线回单已开，待会计口续办
    PREALLOC_COMMITTED = "prealloc_committed"   # 柜面预拨额度内已本地承诺
    BOOKED = "booked"                           # 已生成入账记录（实付）
    PARTIAL = "partial"                         # 同票部分类别入账、部分欠结
    ARREARS = "arrears"                         # 已生成欠结记录（待结）


class ArrearReason(str, Enum):
    INSUFFICIENT_BALANCE = "insufficient_balance"   # 尚可支用余额不足
    CATEGORY_WITHDRAWN = "category_withdrawn"        # 资助约定撤掉了该类别
    AGREEMENT_INACTIVE = "agreement_inactive"       # 活动约定已停用
    OUTSIDE_BOOKABLE_WINDOW = "outside_window"      # 不在可入账时段
    NO_AGREEMENT = "no_agreement"                   # 没有覆盖该类别的约定
    PREALLOC_EXHAUSTED = "prealloc_exhausted"       # 柜面预拨额度用完
    SERIAL_ALREADY_CHARGED = "serial_already_charged"


class SettlementMode(str, Enum):
    CENTRAL = "central"          # 会计口统一结算：回单恢复联通后统一入账
    PREALLOC = "prealloc"        # 柜面预拨额度：断网时柜面在预拨额内承诺


def _money(x: float) -> float:
    return round(float(x) + 0.0, 2)


# ---------------------------------------------------------------------------
# agreements / applications
# ---------------------------------------------------------------------------
@dataclass
class FundingCategory:
    """One funded paper category (资助类别), priced per copy (份)."""

    code: str
    name: str
    unit_price: float = 1.0  # 每份纸款（元）；仿真默认 1 元/份，便于“池余一份”

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "unit_price": _money(self.unit_price),
        }


@dataclass
class FundingAgreement:
    """An active funding agreement held by the accounting window.

    ``budget`` is the funded amount (资助额); ``balance`` is the remaining
    usable amount (尚可支用余额).  A category is removed from ``categories``
    when the agreement withdraws it (撤掉其中一类); the removal is kept in
    ``withdrawn`` for the settlement reason and audit trail.
    """

    agreement_id: str
    funder: str
    categories: Dict[str, FundingCategory] = field(default_factory=dict)
    budget: float = 0.0
    balance: float = 0.0
    bookable_from: Optional[str] = None
    bookable_to: Optional[str] = None
    active: bool = True
    created_at: Optional[str] = None
    withdrawn: List[Dict[str, Any]] = field(default_factory=list)
    events: List[Dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.balance == 0.0 and self.budget:
            self.balance = self.budget

    # -- category / window --------------------------------------------------
    def category(self, code: str) -> Optional[FundingCategory]:
        cat = self.categories.get(code)
        return cat if cat is not None else None

    def withdraw_category(self, code: str, at: Optional[str] = None) -> None:
        cat = self.categories.pop(code, None)
        if cat is None:
            raise FundingError(f"agreement {self.agreement_id} does not fund {code!r}")
        self.withdrawn.append({"code": code, "name": cat.name, "at": at})
        self.events.append(
            {"at": at, "kind": "category.withdrawn", "category": code}
        )

    def deactivate(self, at: Optional[str] = None) -> None:
        self.active = False
        self.events.append({"at": at, "kind": "agreement.deactivated"})

    def in_bookable_window(self, at: Optional[str]) -> bool:
        if at is None:
            return True
        instant = parse_instant(at)
        start = parse_instant(self.bookable_from)
        end = parse_instant(self.bookable_to)
        if start is not None and instant is not None and instant < start:
            return False
        if end is not None and instant is not None and instant > end:
            return False
        return True

    def remaining_copies(self, category_code: str) -> int:
        cat = self.category(category_code)
        if cat is None or cat.unit_price <= 0:
            return 0
        return int(self.balance // cat.unit_price)

    def debit(self, amount: float) -> None:
        self.balance = _money(self.balance - amount)

    @property
    def used_amount(self) -> float:
        return _money(self.budget - self.balance)

    def to_dict(self) -> dict:
        return {
            "agreement_id": self.agreement_id,
            "funder": self.funder,
            "active": self.active,
            "categories": {k: v.to_dict() for k, v in self.categories.items()},
            "withdrawn": list(self.withdrawn),
            "budget": _money(self.budget),
            "balance": _money(self.balance),
            "used_amount": self.used_amount,
            "bookable_from": self.bookable_from,
            "bookable_to": self.bookable_to,
            "created_at": self.created_at,
            "events": list(self.events),
        }


@dataclass
class ApplicationLine:
    """One order line of a funding application: an order in one category."""

    order_id: str
    category: str
    pieces: int = 1
    serials: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "order_id": self.order_id,
            "category": self.category,
            "pieces": self.pieces,
            "serials": list(self.serials),
        }


@dataclass
class FundingApplication:
    """A funding application (资助申请).  It never consumes quota by itself;
    quota is consumed only when its delivered receipts are settled."""

    app_id: str
    lines: List[ApplicationLine] = field(default_factory=list)
    created_at: Optional[str] = None
    note: str = ""

    def line_for_order(self, order_id: str) -> Optional[ApplicationLine]:
        for line in self.lines:
            if line.order_id == order_id:
                return line
        return None

    def categories(self) -> List[str]:
        seen: List[str] = []
        for line in self.lines:
            if line.category not in seen:
                seen.append(line.category)
        return seen

    def to_dict(self) -> dict:
        return {
            "app_id": self.app_id,
            "created_at": self.created_at,
            "note": self.note,
            "lines": [ln.to_dict() for ln in self.lines],
        }


# ---------------------------------------------------------------------------
# receipts (收货票 / 回单)
# ---------------------------------------------------------------------------
@dataclass
class ReceiptLine:
    serial: str
    category: str
    pieces: int = 1
    unit_price: float = 1.0

    @property
    def amount(self) -> float:
        return _money(self.pieces * self.unit_price)

    def to_dict(self) -> dict:
        return {
            "serial": self.serial,
            "category": self.category,
            "pieces": self.pieces,
            "unit_price": _money(self.unit_price),
            "amount": self.amount,
        }


@dataclass
class HandoverReceipt:
    """The ticket the 制版柜 signs *at the real hand-over*.

    It seals the actually-taken sheets, each one's funding category and the
    hand-over shift.  ``teller_id`` is the book-corner teller's receipt
    confirmation and is kept for the 交收 record only; it is stripped from
    :meth:`funding_view` / the funder query.
    """

    receipt_id: str
    corner_id: str
    corner_name: str
    order_id: str
    custody_ticket_id: str
    shift: str
    handed_at: str
    lines: List[ReceiptLine]
    seq: int = 0
    application_id: Optional[str] = None
    teller_id: Optional[str] = None
    offline: bool = True
    issued_at: Optional[str] = None
    status: ReceiptStatus = ReceiptStatus.PENDING
    committed_at: Optional[str] = None
    prealloc_id: Optional[str] = None
    settled_at: Optional[str] = None
    read_count: int = 0

    @property
    def pieces(self) -> int:
        return sum(ln.pieces for ln in self.lines)

    @property
    def amount(self) -> float:
        return _money(sum(ln.amount for ln in self.lines))

    @property
    def serials(self) -> List[str]:
        return [ln.serial for ln in self.lines]

    def note_read(self) -> int:
        """A repeated read of the same ticket: observable, never financial."""
        self.read_count += 1
        return self.read_count

    def funding_view(self) -> Dict[str, Any]:
        """Privacy-safe funding view: no teller, no sheet body/serial content."""
        return {
            "receipt_id": self.receipt_id,
            "application_id": self.application_id,
            "corner_id": self.corner_id,
            "corner_name": self.corner_name,
            "order_id": self.order_id,
            "shift": self.shift,
            "handed_at": self.handed_at,
            "offline": self.offline,
            "status": self.status.value,
            "committed_at": self.committed_at,
            "settled_at": self.settled_at,
            "lines": [
                {"category": ln.category, "pieces": ln.pieces, "amount": ln.amount}
                for ln in self.lines
            ],
            "pieces": self.pieces,
            "amount": self.amount,
        }

    def to_dict(self) -> dict:
        return {
            "receipt_id": self.receipt_id,
            "corner_id": self.corner_id,
            "corner_name": self.corner_name,
            "order_id": self.order_id,
            "application_id": self.application_id,
            "custody_ticket_id": self.custody_ticket_id,
            "teller_id": self.teller_id,
            "shift": self.shift,
            "handed_at": self.handed_at,
            "issued_at": self.issued_at,
            "offline": self.offline,
            "status": self.status.value,
            "committed_at": self.committed_at,
            "prealloc_id": self.prealloc_id,
            "settled_at": self.settled_at,
            "read_count": self.read_count,
            "lines": [ln.to_dict() for ln in self.lines],
            "pieces": self.pieces,
            "amount": self.amount,
        }


# ---------------------------------------------------------------------------
# records produced by the accounting window
# ---------------------------------------------------------------------------
@dataclass
class BookingRecord:
    booking_id: str
    receipt_id: str
    agreement_id: str
    corner_id: str
    order_id: str
    category: str
    pieces: int
    unit_price: float
    amount: float
    handed_at: str
    booked_at: str
    application_id: Optional[str] = None
    funded_by: str = "agreement_balance"  # or "preallocation"
    custody_ticket_id: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "booking_id": self.booking_id,
            "receipt_id": self.receipt_id,
            "agreement_id": self.agreement_id,
            "application_id": self.application_id,
            "corner_id": self.corner_id,
            "order_id": self.order_id,
            "category": self.category,
            "pieces": self.pieces,
            "unit_price": _money(self.unit_price),
            "amount": _money(self.amount),
            "handed_at": self.handed_at,
            "booked_at": self.booked_at,
            "funded_by": self.funded_by,
            "custody_ticket_id": self.custody_ticket_id,
        }


@dataclass
class ArrearRecord:
    arrear_id: str
    receipt_id: str
    corner_id: str
    order_id: str
    category: str
    pieces: int
    amount: float
    handed_at: str
    recorded_at: str
    reason: ArrearReason
    detail: str = ""
    agreement_id: Optional[str] = None
    application_id: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "arrear_id": self.arrear_id,
            "receipt_id": self.receipt_id,
            "agreement_id": self.agreement_id,
            "application_id": self.application_id,
            "corner_id": self.corner_id,
            "order_id": self.order_id,
            "category": self.category,
            "pieces": self.pieces,
            "amount": _money(self.amount),
            "handed_at": self.handed_at,
            "recorded_at": self.recorded_at,
            "reason": self.reason.value if isinstance(self.reason, ArrearReason) else self.reason,
            "detail": self.detail,
        }


@dataclass
class CounterQuota:
    """A counter's pre-allocated float (柜面预拨额度), reserved from the
    agreement while connectivity was still available."""

    quota_id: str
    corner_id: str
    agreement_id: str
    reserved_amount: float
    reserved_pieces: int = 0
    used_amount: float = 0.0
    used_pieces: int = 0
    granted_at: Optional[str] = None

    @property
    def remaining_amount(self) -> float:
        return _money(self.reserved_amount - self.used_amount)

    def can_commit(self, amount: float, pieces: int = 0) -> bool:
        return self.used_amount + amount <= self.reserved_amount + 1e-9

    def commit(self, amount: float, pieces: int = 1) -> None:
        if not self.can_commit(amount, pieces):
            raise FundingError(
                f"quota {self.quota_id} for {self.corner_id} exhausted: "
                f"remaining {self.remaining_amount}, asked {_money(amount)}"
            )
        self.used_amount = _money(self.used_amount + amount)
        self.used_pieces += pieces

    def to_dict(self) -> dict:
        return {
            "quota_id": self.quota_id,
            "corner_id": self.corner_id,
            "agreement_id": self.agreement_id,
            "reserved_amount": _money(self.reserved_amount),
            "reserved_pieces": self.reserved_pieces,
            "used_amount": _money(self.used_amount),
            "used_pieces": self.used_pieces,
            "remaining_amount": self.remaining_amount,
            "granted_at": self.granted_at,
        }


@dataclass
class LineSettlement:
    category: str
    pieces: int
    amount: float
    outcome: ReceiptStatus
    record_id: Optional[str] = None
    reason: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "category": self.category,
            "pieces": self.pieces,
            "amount": _money(self.amount),
            "outcome": self.outcome.value if isinstance(self.outcome, ReceiptStatus) else self.outcome,
            "record_id": self.record_id,
            "reason": self.reason,
        }


@dataclass
class ReceiptSettlement:
    receipt_id: str
    status: ReceiptStatus
    lines: List[LineSettlement] = field(default_factory=list)
    booking_ids: List[str] = field(default_factory=list)
    arrear_ids: List[str] = field(default_factory=list)
    settled_at: Optional[str] = None
    duplicate: bool = False

    def to_dict(self) -> dict:
        return {
            "receipt_id": self.receipt_id,
            "status": self.status.value,
            "duplicate": self.duplicate,
            "settled_at": self.settled_at,
            "booking_ids": list(self.booking_ids),
            "arrear_ids": list(self.arrear_ids),
            "lines": [ln.to_dict() for ln in self.lines],
        }


# ---------------------------------------------------------------------------
# accounting window
# ---------------------------------------------------------------------------
class AccountingWindow:
    """The 会计窗口: agreements + applications in, booking/arrear records out."""

    def __init__(self, clock=None):
        self._clock = clock or _utc_now
        self.agreements: Dict[str, FundingAgreement] = {}
        self.applications: Dict[str, FundingApplication] = {}
        self.bookings: List[BookingRecord] = []
        self.arrears: List[ArrearRecord] = []
        self.quotas: Dict[str, CounterQuota] = {}  # keyed by corner_id
        self._settled: Dict[str, ReceiptSettlement] = {}
        self._charged_serials: Dict[str, str] = {}  # serial -> receipt_id
        self._booking_seq = itertools.count(1)
        self._arrear_seq = itertools.count(1)
        self._quota_seq = itertools.count(1)

    def _now(self, at: Optional[str] = None) -> str:
        if at is not None:
            return at
        now = self._clock()
        return now if isinstance(now, str) else ""

    # -- setup --------------------------------------------------------------
    def add_agreement(self, agreement: FundingAgreement) -> FundingAgreement:
        self.agreements[agreement.agreement_id] = agreement
        return agreement

    def submit_application(self, application: FundingApplication) -> FundingApplication:
        self.applications[application.app_id] = application
        return application

    def preallocate(
        self,
        corner_id: str,
        agreement_id: str,
        amount: float,
        *,
        pieces: int = 0,
        at: Optional[str] = None,
    ) -> CounterQuota:
        """Reserve a counter float from the agreement's remaining balance.

        The reservation debits the agreement immediately (the money is no
        longer part of the shared pool); offline counter commits then draw
        against the quota and reconciliation books without a second debit.
        """
        ag = self.agreements.get(agreement_id)
        if ag is None:
            raise FundingError(f"unknown agreement {agreement_id!r}")
        if not ag.active:
            raise FundingError(f"agreement {agreement_id} inactive; cannot preallocate")
        amount = _money(amount)
        if amount > ag.balance + 1e-9:
            raise FundingError(
                f"preallocation {amount} exceeds remaining balance {ag.balance} "
                f"of {agreement_id}"
            )
        qid = f"QUOTA-{next(self._quota_seq):04d}"
        quota = CounterQuota(
            quota_id=qid,
            corner_id=corner_id,
            agreement_id=agreement_id,
            reserved_amount=amount,
            reserved_pieces=pieces,
            granted_at=self._now(at),
        )
        ag.debit(amount)
        self.quotas[corner_id] = quota
        return quota

    # -- queries ------------------------------------------------------------
    def settlement_for(self, receipt_id: str) -> Optional[ReceiptSettlement]:
        return self._settled.get(receipt_id)

    def receipt_status(self, receipt_id: str) -> Optional[str]:
        s = self._settled.get(receipt_id)
        return s.status.value if s else None

    def agreement_usage(self, agreement_id: str) -> Dict[str, Any]:
        ag = self.agreements.get(agreement_id)
        if ag is None:
            raise FundingError(f"unknown agreement {agreement_id!r}")
        booked = [b for b in self.bookings if b.agreement_id == agreement_id]
        return {
            "agreement_id": agreement_id,
            "funder": ag.funder,
            "active": ag.active,
            "budget": _money(ag.budget),
            "balance": _money(ag.balance),
            "used_amount": ag.used_amount,
            "booked_pieces": sum(b.pieces for b in booked),
            "booked_amount": _money(sum(b.amount for b in booked)),
            "categories": [c.to_dict() for c in ag.categories.values()],
            "withdrawn_categories": list(ag.withdrawn),
            "bookable_from": ag.bookable_from,
            "bookable_to": ag.bookable_to,
        }

    def application_usage(self, app_id: str) -> Dict[str, Any]:
        app = self.applications.get(app_id)
        if app is None:
            raise FundingError(f"unknown application {app_id!r}")
        bookings = [b for b in self.bookings if b.application_id == app_id]
        arrears = [a for a in self.arrears if a.application_id == app_id]
        return {
            "app_id": app_id,
            "lines": [ln.to_dict() for ln in app.lines],
            "booked_pieces": sum(b.pieces for b in bookings),
            "booked_amount": _money(sum(b.amount for b in bookings)),
            "arrear_pieces": sum(a.pieces for a in arrears),
            "arrear_amount": _money(sum(a.amount for a in arrears)),
            "booking_ids": [b.booking_id for b in bookings],
            "arrear_ids": [a.arrear_id for a in arrears],
        }

    def funder_query(self) -> Dict[str, Any]:
        """Privacy-safe funding statement: aggregates + statuses, no body/teller."""
        return {
            "agreements": [self.agreement_usage(a) for a in self.agreements],
            "bookings": [b.to_dict() for b in self.bookings],
            "arrears": [a.to_dict() for a in self.arrears],
            "quotas": [q.to_dict() for q in self.quotas.values()],
            "totals": {
                "booked_pieces": sum(b.pieces for b in self.bookings),
                "booked_amount": _money(sum(b.amount for b in self.bookings)),
                "arrear_pieces": sum(a.pieces for a in self.arrears),
                "arrear_amount": _money(sum(a.amount for a in self.arrears)),
            },
            "privacy": "no document body and no teller identity are included",
        }

    # -- resolution ---------------------------------------------------------
    def _resolve_category(
        self, category: str, at: str
    ) -> tuple[Optional[FundingAgreement], Optional[FundingCategory], Optional[ArrearReason], str]:
        """Return (agreement, category_terms, arrear_reason, detail)."""
        for ag in self.agreements.values():
            cat = ag.category(category)
            if cat is not None:
                if not ag.active:
                    return (ag, cat, ArrearReason.AGREEMENT_INACTIVE,
                            f"agreement {ag.agreement_id} is inactive")
                if not ag.in_bookable_window(at):
                    return (ag, cat, ArrearReason.OUTSIDE_BOOKABLE_WINDOW,
                            f"at {at} outside bookable window "
                            f"[{ag.bookable_from}, {ag.bookable_to}]")
                return ag, cat, None, ""
        # No active agreement currently funds the category: distinguish a
        # withdrawal / deactivation from "never existed".
        for ag in self.agreements.values():
            if any(w.get("code") == category for w in ag.withdrawn):
                return (ag, None, ArrearReason.CATEGORY_WITHDRAWN,
                        f"agreement {ag.agreement_id} withdrew category {category}")
            if category in ag.categories and not ag.active:
                return (ag, None, ArrearReason.AGREEMENT_INACTIVE,
                        f"agreement {ag.agreement_id} is inactive")
        return (None, None, ArrearReason.NO_AGREEMENT,
                f"no active agreement funds category {category!r}")

    def _guard_serials(self, receipt: HandoverReceipt) -> None:
        for serial in receipt.serials:
            owner = self._charged_serials.get(serial)
            if owner is not None and owner != receipt.receipt_id:
                raise PaidSerialReuse(
                    f"serial {serial} was already paid under receipt {owner}; "
                    f"paid tickets cannot be clawed back and reused for {receipt.receipt_id}"
                )

    # -- settlement ---------------------------------------------------------
    def settle_receipt(
        self,
        receipt: HandoverReceipt,
        *,
        at: Optional[str] = None,
    ) -> ReceiptSettlement:
        """Settle one receipt against agreement balance (会计口统一结算).

        Idempotent: repeating the call (or re-reading/re-submitting the same
        ticket) returns the prior result with ``duplicate=True`` and creates no
        new records and consumes no balance.
        """
        if receipt.receipt_id in self._settled:
            prior = self._settled[receipt.receipt_id]
            receipt.status = prior.status
            receipt.settled_at = prior.settled_at
            return replace(prior, duplicate=True)

        self._guard_serials(receipt)
        settled_at = self._now(at)
        result = ReceiptSettlement(
            receipt_id=receipt.receipt_id,
            status=ReceiptStatus.BOOKED,
            settled_at=settled_at,
        )
        all_booked = True
        any_arrear = False
        for line in receipt.lines:
            ls = self._settle_line_central(receipt, line, settled_at, result)
            result.lines.append(ls)
            if ls.outcome is not ReceiptStatus.BOOKED:
                all_booked = False
                if ls.outcome is ReceiptStatus.ARREARS:
                    any_arrear = True
        if all_booked:
            result.status = ReceiptStatus.BOOKED
        elif any_arrear and not result.booking_ids:
            result.status = ReceiptStatus.ARREARS
        elif any_arrear:
            result.status = ReceiptStatus.PARTIAL
        else:
            result.status = ReceiptStatus.PENDING
        receipt.status = result.status
        receipt.settled_at = settled_at
        self._settled[receipt.receipt_id] = result
        return replace(result, duplicate=False)

    def _settle_line_central(
        self,
        receipt: HandoverReceipt,
        line,
        settled_at: str,
        result: ReceiptSettlement,
    ) -> LineSettlement:
        ag, cat, reason, detail = self._resolve_category(line.category, settled_at)
        if reason is not None or ag is None or cat is None:
            return self._make_arrear(receipt, line, settled_at, result,
                                     reason or ArrearReason.NO_AGREEMENT, detail,
                                     agreement_id=ag.agreement_id if ag else None)
        amount = _money(line.pieces * cat.unit_price)
        if ag.balance + 1e-9 < amount:
            return self._make_arrear(
                receipt, line, settled_at, result,
                ArrearReason.INSUFFICIENT_BALANCE,
                f"agreement {ag.agreement_id} balance {ag.balance} < {amount} "
                f"(category {line.category} price {cat.unit_price})",
                agreement_id=ag.agreement_id,
                amount=amount,
            )
        booking = BookingRecord(
            booking_id=f"BK-{next(self._booking_seq):05d}",
            receipt_id=receipt.receipt_id,
            agreement_id=ag.agreement_id,
            application_id=receipt.application_id,
            corner_id=receipt.corner_id,
            order_id=receipt.order_id,
            category=line.category,
            pieces=line.pieces,
            unit_price=cat.unit_price,
            amount=amount,
            handed_at=receipt.handed_at,
            booked_at=settled_at,
            funded_by="agreement_balance",
            custody_ticket_id=receipt.custody_ticket_id,
        )
        ag.debit(amount)
        self.bookings.append(booking)
        result.booking_ids.append(booking.booking_id)
        for serial in _serials_of_line(receipt, line):
            self._charged_serials[serial] = receipt.receipt_id
        return LineSettlement(
            category=line.category, pieces=line.pieces, amount=amount,
            outcome=ReceiptStatus.BOOKED, record_id=booking.booking_id,
        )

    def reconcile_receipt(
        self,
        receipt: HandoverReceipt,
        *,
        at: Optional[str] = None,
    ) -> ReceiptSettlement:
        """Reconnect continuation (凭回单续办).

        A receipt the counter already committed against a pre-allocated quota
        is booked against that quota (no second balance debit); every other
        receipt falls back to central balance settlement.  Idempotent.
        """
        if receipt.receipt_id in self._settled:
            prior = self._settled[receipt.receipt_id]
            receipt.status = prior.status
            receipt.settled_at = prior.settled_at
            return replace(prior, duplicate=True)

        if receipt.status is ReceiptStatus.PREALLOC_COMMITTED and receipt.prealloc_id:
            quota = next(
                (q for q in self.quotas.values() if q.quota_id == receipt.prealloc_id),
                None,
            )
            if quota is not None and quota.corner_id == receipt.corner_id:
                return self._settle_prealloc(receipt, quota, at=at)
            # quota vanished/mismatched -> fall through to central
        return self.settle_receipt(receipt, at=at)

    def _settle_prealloc(
        self, receipt: HandoverReceipt, quota: CounterQuota, *, at: Optional[str]
    ) -> ReceiptSettlement:
        self._guard_serials(receipt)
        settled_at = self._now(at)
        result = ReceiptSettlement(
            receipt_id=receipt.receipt_id,
            status=ReceiptStatus.BOOKED,
            settled_at=settled_at,
        )
        ag = self.agreements.get(quota.agreement_id)
        all_booked = True
        for line in receipt.lines:
            cat = ag.category(line.category) if ag else None
            price = cat.unit_price if cat else line.unit_price
            amount = _money(line.pieces * price)
            # The counter already committed the amount offline; reconcile only
            # records the booking and guards serials.
            booking = BookingRecord(
                booking_id=f"BK-{next(self._booking_seq):05d}",
                receipt_id=receipt.receipt_id,
                agreement_id=quota.agreement_id,
                application_id=receipt.application_id,
                corner_id=receipt.corner_id,
                order_id=receipt.order_id,
                category=line.category,
                pieces=line.pieces,
                unit_price=price,
                amount=amount,
                handed_at=receipt.handed_at,
                booked_at=settled_at,
                funded_by="preallocation",
                custody_ticket_id=receipt.custody_ticket_id,
            )
            self.bookings.append(booking)
            result.booking_ids.append(booking.booking_id)
            result.lines.append(LineSettlement(
                category=line.category, pieces=line.pieces, amount=amount,
                outcome=ReceiptStatus.BOOKED, record_id=booking.booking_id,
            ))
            for serial in _serials_of_line(receipt, line):
                self._charged_serials[serial] = receipt.receipt_id
        receipt.status = ReceiptStatus.BOOKED
        receipt.settled_at = settled_at
        self._settled[receipt.receipt_id] = result
        return replace(result, duplicate=False)

    def _make_arrear(
        self,
        receipt: HandoverReceipt,
        line: ReceiptLine,
        recorded_at: str,
        result: ReceiptSettlement,
        reason: ArrearReason,
        detail: str,
        *,
        agreement_id: Optional[str] = None,
        amount: Optional[float] = None,
    ) -> LineSettlement:
        amt = _money(line.pieces * line.unit_price) if amount is None else _money(amount)
        rec = ArrearRecord(
            arrear_id=f"AR-{next(self._arrear_seq):05d}",
            receipt_id=receipt.receipt_id,
            agreement_id=agreement_id,
            application_id=receipt.application_id,
            corner_id=receipt.corner_id,
            order_id=receipt.order_id,
            category=line.category,
            pieces=line.pieces,
            amount=amt,
            handed_at=receipt.handed_at,
            recorded_at=recorded_at,
            reason=reason,
            detail=detail,
        )
        self.arrears.append(rec)
        result.arrear_ids.append(rec.arrear_id)
        return LineSettlement(
            category=line.category, pieces=line.pieces, amount=amt,
            outcome=ReceiptStatus.ARREARS, record_id=rec.arrear_id,
            reason=reason.value,
        )

    # -- batches ------------------------------------------------------------
    def settle_batch(
        self,
        receipts: Sequence[HandoverReceipt],
        *,
        at: Optional[str] = None,
        order_by_handover: bool = True,
    ) -> List[ReceiptSettlement]:
        """Settle a batch in hand-over order (先交先结) so a single remaining
        pool copy is deterministically assigned to the earliest real handover."""
        ordered = list(receipts)
        if order_by_handover:
            ordered.sort(key=lambda r: (r.handed_at, r.seq, r.receipt_id))
        return [self.settle_receipt(r, at=at) for r in ordered]

    def reconcile_batch(
        self,
        receipts: Sequence[HandoverReceipt],
        *,
        at: Optional[str] = None,
        order_by_handover: bool = True,
    ) -> List[ReceiptSettlement]:
        ordered = list(receipts)
        if order_by_handover:
            ordered.sort(key=lambda r: (r.handed_at, r.seq, r.receipt_id))
        return [self.reconcile_receipt(r, at=at) for r in ordered]


def _serials_of_line(receipt: HandoverReceipt, line: ReceiptLine) -> List[str]:
    """Map a settled line back to the concrete serials it sealed.

    Receipt lines carry one serial each in this programme (a line per physical
    sheet/category); if a line ever bundles pieces without distinct serials,
    fall back to the receipt's serials in order.
    """
    if line.serial:
        return [line.serial]
    return list(receipt.serials)
