#!/usr/bin/env python3
"""Stage-A probe — 签领条提前打出来，公益印件的纸款什么时候才算用掉？

This probe builds the brief's exact starting world against the code checked
out in *this* worktree:

* an old order explicitly marked ``in_person=False`` ("标为无须本人到柜的旧单",
  the book corner may send any teller of the day);
* one test sheet whose two faces are already confirmed and which is still
  sitting in its locked cell ("两面已经确定、仍在格内的试纸");
* a call to the **existing provisional-sign entry**
  (:meth:`ReleaseService.sign_claim`, the 暂签入口) with **no** counter
  arrival / hand-over action afterwards.

It records the three answers the task asks for at that exact moment:

1. 是否实际交付 — is the paper actually delivered?
2. 格子能否重用 — can the cell be reused right now?
3. 台账条数 — how many ledger entries exist?

It then exercises the explicit delivery path (``deliver``) to prove the normal
"明确提交交货" usage is preserved and is the *only* moment a sheet enters the
ledger.  The script is version-tolerant: it runs against the pre-fix code
(where ``sign_claim`` on an ``in_person=False`` record auto-hand-overs) and
against the fixed code (where 暂签 never delivers).

Output: one JSON object on stdout.  ``--check`` asserts the required contract
(provisional sign ≠ delivery) and exits non-zero if it is violated.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from secureprint import ReleaseService  # noqa: E402

CORNER = "BOOKCORNER-A"
ORDER = "OLD-ORDER-1"
SERIAL = "TEST-SHEET-1"
CELL = "C1"


def _cell(svc: ReleaseService, cell_id: str) -> Dict[str, Any]:
    return next(c for c in svc.cells() if c["cell_id"] == cell_id)


def _safe_call(fn, *args, **kwargs) -> Dict[str, Any]:
    try:
        value = fn(*args, **kwargs)
        return {"ok": True, "value": value}
    except Exception as exc:  # noqa: BLE001 - the probe records every refusal
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def run_probe() -> Dict[str, Any]:
    svc = ReleaseService()
    svc.add_cell(CELL)
    # 旧单：标为“无须本人到柜”——图书角可派当天任一柜员提货。
    svc.sign_commitment(
        CORNER,
        ORDER,
        in_person=False,
        note="旧单：无须本人到柜（公益印件，图书角当天任一柜员可提货）",
    )
    svc.submit_job(ORDER, CORNER, pages=1, in_person=False)
    # 两面已经确定、仍在格内的试纸（普通营业路径放置）。
    svc.place_confirmed_sheet(SERIAL, ORDER, 1, CORNER, CELL)

    report: Dict[str, Any] = {
        "scenario": "early-printed claim slip on a no-in-person old order",
        "setup": {
            "corner": CORNER,
            "order": ORDER,
            "serial": SERIAL,
            "cell": CELL,
            "order_in_person": False,
            "action_under_test": "ReleaseService.sign_claim (existing 暂签入口)",
            "counter_arrival_or_delivery_action": False,
        },
        "moment_after_provisional_sign": {},
        "explicit_delivery_phase": {},
    }
    moment = report["moment_after_provisional_sign"]

    sign = _safe_call(svc.sign_claim, CORNER)
    if not sign["ok"]:
        moment["sign_claim"] = sign
        return report
    slip = sign["value"]
    tid = slip.ticket_id
    moment["sign_claim_outcome"] = slip.to_dict()

    moment["question_1_actually_delivered"] = bool(slip.delivered)
    moment["who_received"] = svc.who_received(tid)
    moment["question_3_ledger_count"] = len(svc.ledger_entries())
    moment["ledger_entries"] = svc.ledger_entries()

    cell = _cell(svc, CELL)
    sheet = svc.sheet(SERIAL)
    moment["cell_snapshot"] = cell
    moment["sheet_status"] = sheet["status"]
    moment["free_cells"] = svc.free_cells()
    # 格子可重用 = 物理纸已离开（sheet_serial 清空）且暂签租约已释放。
    moment["question_2_cell_reusable"] = bool(
        cell["sheet_serial"] is None and cell["signed_to"] is None
    )
    moment["ticket_snapshot"] = svc.ticket(tid)

    # Reuse guard: a second provisional sign for the same set while the first
    # slip is live must be refused (same sheet/cell), not create a second claim.
    second = _safe_call(svc.sign_claim, CORNER)
    if second["ok"]:
        moment["reuse_attempt_second_sign"] = {
            "blocked": False,
            "new_ticket_id": second["value"].ticket_id,
        }
        moment["question_2_reuse_blocked_by_live_slip"] = False
    else:
        moment["reuse_attempt_second_sign"] = {"blocked": True, **second}
        moment["question_2_reuse_blocked_by_live_slip"] = True

    # --- preserved normal usage: explicit submission of delivery ---
    phase2 = report["explicit_delivery_phase"]
    if not slip.delivered:
        delivered = _safe_call(svc.deliver, tid, present=True)
        if delivered["ok"]:
            out = delivered["value"]
            phase2["deliver_outcome"] = out.to_dict()
            phase2["delivered"] = bool(out.delivered)
        else:
            phase2["deliver_error"] = delivered["error"]
            phase2["delivered"] = False
    else:
        # Pre-fix behaviour: the provisional sign already handed the paper
        # over, so the "explicit" delivery is a duplicate.
        again = _safe_call(svc.deliver, tid, present=True)
        phase2["note"] = "sign_claim had already auto-delivered on the old code"
        phase2["deliver_again"] = again

    phase2["ledger_count_after_explicit_delivery"] = len(svc.ledger_entries())
    phase2["cell_after_delivery"] = _cell(svc, CELL)
    phase2["cell_reusable_after_delivery"] = bool(
        _cell(svc, CELL)["sheet_serial"] is None
        and _cell(svc, CELL)["signed_to"] is None
    )
    phase2["who_received"] = svc.who_received(tid)
    return report


CONTRACT = {
    "moment.question_1_actually_delivered": False,
    "moment.question_2_cell_reusable": False,
    "moment.question_2_reuse_blocked_by_live_slip": True,
    "moment.question_3_ledger_count": 0,
    "phase2.delivered": True,
    "phase2.ledger_count_after_explicit_delivery": 1,
    "phase2.cell_reusable_after_delivery": True,
}


def check_contract(report: Dict[str, Any]) -> List[str]:
    m = report["moment_after_provisional_sign"]
    p2 = report["explicit_delivery_phase"]
    actual = {
        "moment.question_1_actually_delivered": m.get("question_1_actually_delivered"),
        "moment.question_2_cell_reusable": m.get("question_2_cell_reusable"),
        "moment.question_2_reuse_blocked_by_live_slip": m.get(
            "question_2_reuse_blocked_by_live_slip"
        ),
        "moment.question_3_ledger_count": m.get("question_3_ledger_count"),
        "phase2.delivered": p2.get("delivered"),
        "phase2.ledger_count_after_explicit_delivery": p2.get(
            "ledger_count_after_explicit_delivery"
        ),
        "phase2.cell_reusable_after_delivery": p2.get("cell_reusable_after_delivery"),
    }
    failures = [
        f"{key}: expected {want!r}, got {actual.get(key)!r}"
        for key, want in CONTRACT.items()
        if actual.get(key) != want
    ]
    return failures


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="assert the fixed 暂签≠交货 contract; exit 1 on violation",
    )
    args = parser.parse_args(argv)

    report = run_probe()
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))

    if args.check:
        failures = check_contract(report)
        if failures:
            print("\n[probe] CONTRACT VIOLATIONS:", file=sys.stderr)
            for f in failures:
                print("  - " + f, file=sys.stderr)
            return 1
        print("\n[probe] contract OK: 暂签未交付、格子被活单占用、台账 0 条；"
              "明确交货后才入账并释放格子。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
