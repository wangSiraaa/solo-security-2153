"""Secret print-room release service (simulation).

Models an independent-lock pigeonhole pickup box for classified print jobs.
The governing rule: *a device accepting an order, a sheet being printed on
both faces, and a sheet dropping into a locked box are three different
events.*  Ownership is therefore never inferred from a stale work order; it is
reconstructed per physical sheet from its serial number, its per-face marks,
and sensor receipts, and a release is only signed against the *current*
verified state of the box.
"""

from .models import (
    Side, FaceMark, Sheet, Job, CustodyRecord, BoxCell, SensorReceipt,
    AuditEvent, ClaimSlip, LedgerEntry, LocKind, SheetStatus, AttributionState,
)
from .errors import (
    SecurityError, UnknownSheet, UnknownCell, AmbiguousOwnership,
    NotAuthorizedRecipient, CellOccupied, InvalidStateTransition,
    ForgedOwnership, SameCellConflict, ForeignContent, UnsafeLocation,
    NotComplete, RecipientAbsent, ReceiptInvalid, AlreadyDelivered,
    NoCommitment, NoFreeCell,
)
from .store import CustodyStore
from .service import ReleaseService, ReleaseOutcome
from .clock import ScriptedClock
from .funding import (
    AccountingWindow,
    FundingAgreement,
    FundingApplication,
    FundingCategory,
    FundingError,
    HandoverReceipt,
    ArrearRecord,
    BookingRecord,
    CounterQuota,
    ReceiptLine,
    ReceiptStatus,
    ArrearReason,
    PaidSerialReuse,
)
from .counter import CounterDesk
from .funding_scenarios import (
    NetworkGate,
    run_offline_replay,
    run_category_matrix,
    run_full_story,
)

__all__ = [
    "Side", "FaceMark", "Sheet", "Job", "CustodyRecord", "BoxCell",
    "SensorReceipt", "AuditEvent", "ClaimSlip", "LedgerEntry", "LocKind",
    "SheetStatus", "AttributionState", "SecurityError", "UnknownSheet",
    "UnknownCell", "AmbiguousOwnership", "NotAuthorizedRecipient",
    "CellOccupied", "InvalidStateTransition", "ForgedOwnership",
    "SameCellConflict", "ForeignContent", "UnsafeLocation", "NotComplete",
    "RecipientAbsent", "ReceiptInvalid", "AlreadyDelivered", "NoCommitment",
    "NoFreeCell", "CustodyStore", "ReleaseService", "ReleaseOutcome",
    "ScriptedClock",
    "AccountingWindow", "FundingAgreement", "FundingApplication",
    "FundingCategory", "FundingError", "HandoverReceipt", "ArrearRecord",
    "BookingRecord", "CounterQuota", "ReceiptLine", "ReceiptStatus",
    "ArrearReason", "PaidSerialReuse", "CounterDesk", "NetworkGate",
    "run_offline_replay", "run_category_matrix", "run_full_story",
]
