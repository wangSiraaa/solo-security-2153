"""Integration tests for the funding / settlement layer (资助台联调).

Covers the brief's settlement rules end to end through the real
``ReleaseService`` -> ``CounterDesk`` -> ``AccountingWindow`` chain:

* 暂签 (early provisional sign) never produces a receipt or consumes quota;
* repeated reading / repeated settlement of one ticket contributes once;
* paper voided before hand-over contributes zero;
* only real hand-overs seal 收货票 with category + shift + teller confirmation;
* the accounting window enforces active agreement, remaining balance and the
  bookable window, emitting 入账 or 欠结 records;
* one application with two categories / two orders behaves for both-delivered,
  one-omitted and category-withdrawn cases;
* the offline half-shift: two counters accept orders offline, one pool copy
  remains, reconnect continuation yields one paid + one pending and the
  no-clawback / privacy invariants;
* counter pre-allocated quota mode;
* the replay CLI accepts new corners / pieces / funding amounts.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

from secureprint import (
    AccountingWindow,
    ArrearReason,
    CounterDesk,
    FundingAgreement,
    FundingApplication,
    FundingCategory,
    HandoverReceipt,
    PaidSerialReuse,
    ReceiptLine,
    ReceiptStatus,
    ReleaseService,
    ScriptedClock,
    CustodyStore,
    run_category_matrix,
    run_offline_replay,
)
from secureprint.funding import ApplicationLine
from secureprint.funding_scenarios import run_full_story

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def make_agreement(**over) -> FundingAgreement:
    defaults = dict(
        agreement_id="AGR-T",
        funder="测试资助方",
        categories={
            "CAT-A": FundingCategory("CAT-A", "类别甲", 1.0),
            "CAT-B": FundingCategory("CAT-B", "类别乙", 1.0),
        },
        budget=10.0,
        balance=10.0,
        bookable_from="2026-12-04T08:00:00+00:00",
        bookable_to="2026-12-04T18:00:00+00:00",
        created_at="2026-12-04T08:00:00+00:00",
    )
    defaults.update(over)
    return FundingAgreement(**defaults)


def make_receipt(
    rid="RCP-T-1",
    *,
    corner="C1",
    order="ORD-1",
    category="CAT-A",
    serial="S1",
    pieces=1,
    amount_price=1.0,
    handed_at="2026-12-04T09:05:00+00:00",
    seq=1,
    app_id="APP-T",
    teller_id="T-CLERK-1",
) -> HandoverReceipt:
    return HandoverReceipt(
        receipt_id=rid,
        corner_id=corner,
        corner_name=f"书角{corner}",
        order_id=order,
        custody_ticket_id=f"T-{seq:04d}",
        shift="早班",
        handed_at=handed_at,
        lines=[ReceiptLine(serial=serial, category=category, pieces=pieces,
                           unit_price=amount_price)],
        seq=seq,
        application_id=app_id,
        teller_id=teller_id,
        offline=True,
        issued_at=handed_at,
    )


class CounterHandoverChainTests(unittest.TestCase):
    def test_provisional_sign_creates_no_receipt_and_no_ledger(self):
        clock = ScriptedClock("2026-12-04T08:00:00+00:00")
        desk = CounterDesk("C1", "晨光书角", clock=clock)
        desk.open_order("ORD-1", "CAT-A", pieces=1, in_person=False)
        clock.set("2026-12-04T09:00:00+00:00")
        slip = desk.sign_provisional()

        self.assertFalse(slip["delivered"])
        self.assertEqual(desk.receipts, [])           # 暂签不封收货票
        self.assertEqual(len(desk.svc.ledger_entries()), 0)  # 台账 0 条
        moment = desk.provisional_answer()
        self.assertFalse(moment["actually_delivered"])
        self.assertFalse(moment["cell_reusable"])      # 格子仍被活单占用
        self.assertEqual(desk.svc.free_cells(), [])

    def test_handover_seals_receipt_with_category_shift_and_teller(self):
        clock = ScriptedClock("2026-12-04T08:00:00+00:00")
        desk = CounterDesk("C1", "晨光书角", clock=clock)
        info = desk.open_order("ORD-1", "CAT-A", pieces=2, unit_price=1.0)
        self.assertEqual(len(info["serials"]), 2)
        clock.set("2026-12-04T09:00:00+00:00")
        slip = desk.sign_provisional()
        clock.set("2026-12-04T09:10:00+00:00")
        receipt = desk.confirm_handover(
            slip["ticket_id"], teller_id="T-W01", shift="断网半班",
            application_id="APP-1",
        )
        self.assertEqual(receipt.pieces, 2)
        self.assertEqual([ln.category for ln in receipt.lines], ["CAT-A", "CAT-A"])
        self.assertEqual(receipt.shift, "断网半班")
        self.assertEqual(receipt.teller_id, "T-W01")      # 交收侧保留柜员确认
        self.assertEqual(receipt.handed_at, "2026-12-04T09:10:00+00:00")
        self.assertEqual(receipt.status, ReceiptStatus.PENDING)
        # custody ledger now carries the confirmation metadata
        who = desk.svc.who_received(slip["ticket_id"])
        self.assertTrue(who["delivered"])
        self.assertEqual(who["received_by"], "T-W01")
        self.assertEqual(who["shift"], "断网半班")
        self.assertEqual(len(desk.svc.ledger_entries()), 1)
        # cells freed after hand-over -> reusable
        self.assertEqual(len(desk.svc.free_cells()), 2)

    def test_voided_sheet_before_handover_contributes_nothing(self):
        clock = ScriptedClock()
        desk = CounterDesk("C1", "晨光书角", clock=clock)
        desk.open_order("ORD-VOID", "CAT-A", pieces=1)
        slip = desk.sign_provisional()
        # 试纸在交手前卡纸作废 -> 隔离/处置，活暂签被失效
        desk.svc.mark_card_jam("ORD-VOID-S1", detail="定影卡纸")
        self.assertEqual(desk.svc.reconstruct("ORD-VOID-S1")["status"], "quarantined")
        with self.assertRaises(Exception):
            desk.confirm_handover(slip["ticket_id"], teller_id="T-W01", shift="早班")
        self.assertEqual(desk.receipts, [])
        self.assertEqual(desk.svc.ledger_entries(), [])

    def test_receipt_outbox_is_durable_jsonl(self):
        with tempfile.TemporaryDirectory() as tmp:
            outbox = os.path.join(tmp, "outbox.jsonl")
            clock = ScriptedClock()
            desk = CounterDesk("C1", "晨光书角", clock=clock, outbox_path=outbox)
            desk.open_order("ORD-1", "CAT-A")
            slip = desk.sign_provisional()
            desk.confirm_handover(slip["ticket_id"], teller_id="T-W01", shift="早班")
            rows = desk.load_outbox()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["receipt_id"], desk.receipts[0].receipt_id)
            self.assertEqual(rows[0]["teller_id"], "T-W01")

    def test_teller_and_shift_survive_sqlite_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "custody.db")
            clock = ScriptedClock()
            desk = CounterDesk("C1", "晨光书角", clock=clock, store_path=db)
            desk.open_order("ORD-1", "CAT-A")
            slip = desk.sign_provisional()
            desk.confirm_handover(slip["ticket_id"], teller_id="T-W07", shift="中班")
            desk.svc.save_and_close()
            reopened = ReleaseService.reopen(CustodyStore(db))
            who = reopened.who_received(slip["ticket_id"])
            self.assertTrue(who["delivered"])
            self.assertEqual(who["received_by"], "T-W07")
            self.assertEqual(who["shift"], "中班")
            reopened.save_and_close()


class AccountingWindowTests(unittest.TestCase):
    def setUp(self):
        self.win = AccountingWindow()
        self.ag = make_agreement()
        self.win.add_agreement(self.ag)
        self.app = FundingApplication(
            app_id="APP-T",
            lines=[ApplicationLine("ORD-1", "CAT-A", 1),
                   ApplicationLine("ORD-2", "CAT-B", 1)],
            created_at="2026-12-04T08:00:00+00:00",
        )
        self.win.submit_application(self.app)
        self.at = "2026-12-04T10:00:00+00:00"

    def test_booking_debits_balance_and_records_usage(self):
        r = make_receipt(app_id="APP-T")
        s = self.win.settle_receipt(r, at=self.at)
        self.assertEqual(s.status, ReceiptStatus.BOOKED)
        self.assertEqual(len(self.win.bookings), 1)
        b = self.win.bookings[0]
        self.assertEqual(b.category, "CAT-A")
        self.assertEqual(b.amount, 1.0)
        self.assertEqual(self.ag.balance, 9.0)
        usage = self.win.agreement_usage("AGR-T")
        self.assertEqual(usage["booked_pieces"], 1)
        self.assertEqual(usage["used_amount"], 1.0)

    def test_repeated_settle_is_idempotent_and_reading_changes_nothing(self):
        r = make_receipt()
        s1 = self.win.settle_receipt(r, at=self.at)
        s2 = self.win.settle_receipt(r, at=self.at)
        self.assertFalse(s1.duplicate)
        self.assertTrue(s2.duplicate)
        self.assertEqual(len(self.win.bookings), 1)
        self.assertEqual(self.ag.balance, 9.0)
        self.assertEqual(r.note_read(), 1)
        self.assertEqual(r.note_read(), 2)
        # batch re-run likewise
        again = self.win.settle_batch([r], at=self.at)
        self.assertTrue(all(x.duplicate for x in again))
        self.assertEqual(len(self.win.bookings), 1)

    def test_same_serial_cannot_be_charged_by_second_ticket(self):
        r1 = make_receipt(rid="RCP-1", serial="DUP-S")
        self.win.settle_receipt(r1, at=self.at)
        r2 = make_receipt(rid="RCP-2", corner="C2", order="ORD-2",
                          serial="DUP-S", seq=2)
        with self.assertRaises(PaidSerialReuse):
            self.win.settle_receipt(r2, at=self.at)
        self.assertEqual(len(self.win.bookings), 1)

    def test_insufficient_balance_produces_arrear_and_earlier_handover_wins_pool(self):
        ag = make_agreement(agreement_id="AGR-POOL", budget=1.0, balance=1.0)
        win = AccountingWindow()
        win.add_agreement(ag)
        r_early = make_receipt(rid="RCP-EARLY", serial="S-E",
                               handed_at="2026-12-04T09:05:00+00:00", seq=1)
        r_late = make_receipt(rid="RCP-LATE", corner="C2", order="ORD-2",
                              serial="S-L", handed_at="2026-12-04T09:20:00+00:00", seq=2)
        results = win.settle_batch([r_late, r_early], at=self.at)  # shuffled input
        by_id = {s.receipt_id: s for s in results}
        self.assertEqual(by_id["RCP-EARLY"].status, ReceiptStatus.BOOKED)
        self.assertEqual(by_id["RCP-LATE"].status, ReceiptStatus.ARREARS)
        ar = win.arrears[0]
        self.assertEqual(ar.reason, ArrearReason.INSUFFICIENT_BALANCE)
        self.assertEqual(ag.balance, 0.0)
        self.assertEqual(sum(b.pieces for b in win.bookings), 1)
        self.assertEqual(sum(a.pieces for a in win.arrears), 1)

    def test_withdrawn_category_becomes_arrear_without_balance_debit(self):
        self.ag.withdraw_category("CAT-B", at=self.at)
        r = make_receipt(rid="RCP-B", category="CAT-B", serial="S-B", seq=2)
        s = self.win.settle_receipt(r, at=self.at)
        self.assertEqual(s.status, ReceiptStatus.ARREARS)
        self.assertEqual(self.win.arrears[0].reason, ArrearReason.CATEGORY_WITHDRAWN)
        self.assertEqual(self.win.bookings, [])
        self.assertEqual(self.ag.balance, 10.0)  # 撤类不扣余额

    def test_outside_bookable_window_is_arrear(self):
        r = make_receipt()
        s = self.win.settle_receipt(r, at="2026-12-04T20:00:00+00:00")
        self.assertEqual(s.status, ReceiptStatus.ARREARS)
        self.assertEqual(self.win.arrears[0].reason, ArrearReason.OUTSIDE_BOOKABLE_WINDOW)

    def test_inactive_agreement_is_arrear(self):
        self.ag.deactivate(at=self.at)
        r = make_receipt()
        s = self.win.settle_receipt(r, at=self.at)
        self.assertEqual(s.status, ReceiptStatus.ARREARS)
        self.assertEqual(self.win.arrears[0].reason, ArrearReason.AGREEMENT_INACTIVE)

    def test_no_agreement_for_category_is_arrear(self):
        r = make_receipt(category="CAT-UNKNOWN", serial="S-X")
        s = self.win.settle_receipt(r, at=self.at)
        self.assertEqual(s.status, ReceiptStatus.ARREARS)
        self.assertEqual(self.win.arrears[0].reason, ArrearReason.NO_AGREEMENT)

    def test_funder_query_has_no_teller_or_serial_or_body(self):
        r = make_receipt(teller_id="T-SECRET-CLERK")
        self.win.settle_receipt(r, at=self.at)
        blob = json.dumps(self.win.funder_query(), ensure_ascii=False)
        self.assertNotIn("T-SECRET-CLERK", blob)
        self.assertNotIn("S1", blob)  # serial 不出现在资助查询
        view = r.funding_view()
        self.assertNotIn("teller_id", view)
        self.assertNotIn("serial", json.dumps(view))
        self.assertEqual({ln["category"] for ln in view["lines"]}, {"CAT-A"})


class CategoryMatrixScenarioTests(unittest.TestCase):
    def test_three_cases_match_brief(self):
        matrix = run_category_matrix()
        c1 = matrix["case_1_both_orders_handed_over"]["totals"]
        self.assertEqual(c1["actually_delivered_pieces"], 2)
        self.assertEqual(c1["booked_pieces"], 2)
        self.assertEqual(c1["arrear_pieces"], 0)
        sv = matrix["second_application_after_usage"]
        self.assertTrue(sv["new_application_sees_used_quota"])
        self.assertEqual(sv["agreement_used_pieces"], 2)
        self.assertEqual(sv["agreement_balance_now"], 8.0)

        c2 = matrix["case_2_application_unchanged_only_one_out"]["totals"]
        self.assertEqual(c2["actually_delivered_pieces"], 1)
        self.assertEqual(c2["booked_pieces"], 1)
        self.assertEqual(c2["arrear_pieces"], 0)
        # the omitted side only had a live provisional slip
        b_moment = matrix["case_2_application_unchanged_only_one_out"][
            "early_sign_moments"]["B"]["moment"]
        self.assertFalse(b_moment["actually_delivered"])
        self.assertEqual(b_moment["ledger_count"], 0)

        c3 = matrix["case_3_original_tickets_one_category_withdrawn"]["totals"]
        self.assertEqual(c3["actually_delivered_pieces"], 2)
        self.assertEqual(c3["booked_pieces"], 1)
        self.assertEqual(c3["arrear_pieces"], 1)
        arrear_rows = [r for r in matrix["case_3_original_tickets_one_category_withdrawn"]["rows"]
                       if r["status"] == "arrears"]
        self.assertEqual(len(arrear_rows), 1)
        self.assertEqual(arrear_rows[0]["category"], "CAT-B")
        self.assertEqual(arrear_rows[0]["arrear_reason"], "category_withdrawn")


class OfflineStoryTests(unittest.TestCase):
    def test_central_narrative_one_pool_copy_two_counters(self):
        rep = run_offline_replay(
            ("晨光书角", "桥边书角"), 1, 1.0, mode="central",
        )
        rows = rep["rows"]
        self.assertEqual([r["corner_id"] for r in rows], ["C01", "C02"])
        self.assertEqual(rows[0]["handed_at"], "2026-12-04T09:05:00+00:00")
        self.assertEqual(rows[1]["handed_at"], "2026-12-04T09:20:00+00:00")
        self.assertEqual(rows[0]["settlement_status"], "booked")
        self.assertEqual(rows[0]["paid_at"], "2026-12-04T10:00:10+00:00")
        self.assertEqual(rows[1]["settlement_status"], "arrears")
        self.assertEqual(rows[1]["arrear_reason"], "insufficient_balance")
        t = rep["totals"]
        self.assertEqual(t["delivered_pieces"], 2)
        self.assertEqual(t["booked_pieces"], 1)
        self.assertEqual(t["arrear_pieces"], 1)
        self.assertEqual(t["booked_amount"], 1.0)
        self.assertEqual(t["agreement_balance_after"], 0.0)
        for key, ok in rep["checks"].items():
            if key == "clawback_error":
                continue
            self.assertTrue(ok, msg=f"check {key} failed: {rep['checks']}")

    def test_prealloc_generous_both_counters_pay_offline_commit_then_reconcile(self):
        rep = run_offline_replay(
            ("晨光书角", "桥边书角"), 1, 2.0, mode="prealloc",
        )
        # both desks committed against their quota during the outage (status
        # captured at hand-over, before reconciliation advanced the ticket)
        self.assertTrue(all(r["offline_status"] == "prealloc_committed" for r in rep["rows"]))
        self.assertEqual({q["corner_id"] for q in rep["quota_states"]}, {"C01", "C02"})
        self.assertEqual(sum(q["used_amount"] for q in rep["quota_states"]), 2.0)
        # after reconnect both booked against preallocation, no double debit
        self.assertTrue(all(r["settlement_status"] == "booked" for r in rep["rows"]))
        self.assertTrue(all(r["funded_by"] == "preallocation" for r in rep["rows"]))
        self.assertEqual(rep["totals"]["booked_pieces"], 2)
        self.assertEqual(rep["totals"]["agreement_balance_after"], 0.0)
        self.assertTrue(rep["checks"]["idempotent_rerun_no_new_records"])

    def test_prealloc_scarce_funds_earlier_corner_gets_quota(self):
        rep = run_offline_replay(
            ("晨光书角", "桥边书角"), 1, 1.0, mode="prealloc",
        )
        by_corner = {r["corner_id"]: r for r in rep["rows"]}
        self.assertEqual(by_corner["C01"]["offline_status"], "prealloc_committed")
        self.assertEqual(by_corner["C01"]["settlement_status"], "booked")
        # C02 got no quota; its offline receipt stays pending and after
        # reconnect falls back to the empty shared pool -> arrears
        self.assertEqual(by_corner["C02"]["offline_status"], "pending")
        self.assertEqual(by_corner["C02"]["settlement_status"], "arrears")
        self.assertEqual(rep["totals"]["booked_pieces"], 1)
        self.assertEqual(rep["totals"]["arrear_pieces"], 1)

    def test_parameterized_new_corners_pieces_funding(self):
        rep = run_offline_replay(
            ["甲书角", "乙书角", "丙书角"], [2, 1, 3], 10.0,
            price=1.0, mode="central",
        )
        self.assertEqual([c["id"] for c in rep["inputs"]["corners"]], ["C01", "C02", "C03"])
        self.assertEqual(rep["totals"]["delivered_pieces"], 6)
        self.assertEqual(rep["totals"]["booked_pieces"], 6)
        self.assertEqual(rep["totals"]["arrear_pieces"], 0)
        self.assertEqual(rep["totals"]["agreement_balance_after"], 4.0)
        self.assertTrue(all(v is True for k, v in rep["checks"].items() if k != "clawback_error"))

    def test_full_story_assembles(self):
        story = run_full_story()
        self.assertIn("category_matrix", story)
        self.assertEqual(
            story["offline_central_narrative"]["totals"]["booked_pieces"], 1)
        self.assertEqual(
            story["offline_prealloc_generous"]["totals"]["booked_pieces"], 2)


class ReplayCliTests(unittest.TestCase):
    def test_cli_accepts_new_corners_pieces_funding_and_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            md = os.path.join(tmp, "result.md")
            js = os.path.join(tmp, "result.json")
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "verify_funding.py"),
                 "--corners", "3", "--pieces", "2", "--funding", "10",
                 "--mode", "both", "--check", "--out", md, "--json-out", js],
                cwd=ROOT, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
            self.assertTrue(os.path.exists(md))
            payload = json.load(open(js, encoding="utf-8"))
            self.assertEqual(len(payload["offline_runs"]), 2)
            for run in payload["offline_runs"]:
                self.assertEqual(run["totals"]["delivered_pieces"], 6)
                self.assertEqual(run["totals"]["booked_pieces"], 6)
                self.assertTrue(all(
                    v is True for k, v in run["checks"].items() if k != "clawback_error"))
            text = open(md, encoding="utf-8").read()
            self.assertIn("付款状态", text)
            self.assertIn("合计消耗", text)

    def test_cli_story_writes_matrix_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            md = os.path.join(tmp, "settlement_result.md")
            js = os.path.join(tmp, "settlement_result.json")
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "verify_funding.py"),
                 "--story", "--check", "--out", md, "--json-out", js],
                cwd=ROOT, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
            story_md = os.path.join(tmp, "story_result.md")
            story_js = os.path.join(tmp, "story_result.json")
            self.assertTrue(os.path.exists(story_md))
            story = json.load(open(story_js, encoding="utf-8"))
            self.assertEqual(
                story["category_matrix"]["case_3_original_tickets_one_category_withdrawn"][
                    "totals"]["booked_pieces"], 1)


if __name__ == "__main__":
    unittest.main()
