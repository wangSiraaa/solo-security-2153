"""Regression tests for Stage A: 暂签 (early provisional sign) must never deliver.

The brief's opening question — "签领条提前打出来，公益印件的纸款什么时候
才算用掉？" — is answered here at the service boundary:

* an old order marked ``in_person=False`` ("无须本人到柜", a book corner may
  send any teller of the day);
* one test sheet whose two faces are confirmed and which is still in its cell;
* the existing provisional-sign entry ``sign_claim`` is called with **no**
  counter-arrival action.

At that moment the program must answer: not delivered, cell still reserved and
not reusable by another slip, ledger empty.  Delivery stays a separate explicit
action (``deliver`` / ``prepare_release(present=True)``), and only then does the
paper enter the ledger and free the cell.

On the pre-fix code ``_sign`` auto-handed-over whenever
``not rec.must_collect_in_person``, so ``sign_claim`` on this exact world
reported ``delivered=True`` with a one-row ledger and a freed cell — the paper
cost would have been consumed by the early slip.
"""

import unittest

from secureprint import (
    AlreadyDelivered,
    ReleaseService,
    SameCellConflict,
)


def stage_a_world():
    """The exact Stage-A world; returns (svc, corner, order, serial, cell)."""
    svc = ReleaseService()
    corner, order, serial, cell = "BOOKCORNER-A", "OLD-ORDER-1", "TEST-SHEET-1", "C1"
    svc.add_cell(cell)
    svc.sign_commitment(
        corner, order, in_person=False,
        note="旧单：无须本人到柜（图书角当天任一柜员可提货）",
    )
    svc.submit_job(order, corner, pages=1, in_person=False)
    svc.place_confirmed_sheet(serial, order, 1, corner, cell)
    return svc, corner, order, serial, cell


class ProvisionalSignSeparationTests(unittest.TestCase):
    def test_early_sign_on_no_in_person_old_order_does_not_deliver(self):
        svc, corner, _order, serial, cell = stage_a_world()

        slip = svc.sign_claim(corner)  # 现有暂签入口；没有任何到柜动作

        # 1) 是否实际交付：否
        self.assertFalse(slip.delivered)
        who = svc.who_received(slip.ticket_id)
        self.assertFalse(who["delivered"])
        self.assertIsNone(who["delivered_at"])
        self.assertFalse(svc.ticket(slip.ticket_id)["delivered"])

        # 3) 台账条数：0（暂签不写台账）
        self.assertEqual(svc.ledger_entries(), [])
        self.assertEqual(len(svc.ledger_entries()), 0)

        # 试纸仍在格内、状态 in_cell
        sheet = svc.sheet(serial)
        self.assertEqual(sheet["status"], "in_cell")
        self.assertEqual(sheet["cell_id"], cell)

        # 2) 格子此刻不能重用：纸仍占格，且活暂签租约在身
        c = next(c for c in svc.cells() if c["cell_id"] == cell)
        self.assertEqual(c["sheet_serial"], serial)
        self.assertEqual(c["signed_to"], corner)
        self.assertEqual(svc.free_cells(), [])
        self.assertNotIn(cell, svc.free_cells_for(corner))

    def test_live_provisional_slip_blocks_second_sign_and_cell_reuse(self):
        svc, corner, _order, _serial, cell = stage_a_world()
        first = svc.sign_claim(corner)

        # 同一张纸/同一个格不能被第二条活暂签再签一次
        with self.assertRaises(SameCellConflict):
            svc.sign_claim(corner)

        # 直接往该格放新纸也被占用拦截
        svc.sign_commitment("BOOKCORNER-B", "OLD-ORDER-2", in_person=False)
        svc.submit_job("OLD-ORDER-2", "BOOKCORNER-B", pages=1, in_person=False)
        with self.assertRaises(Exception):
            svc.place_confirmed_sheet("TEST-SHEET-2", "OLD-ORDER-2", 1,
                                      "BOOKCORNER-B", cell)
        # 第一次暂签之后台账仍然为空，原票仍有效
        self.assertEqual(len(svc.ledger_entries()), 0)
        self.assertTrue(svc.validate_ticket(first.ticket_id))

    def test_explicit_delivery_is_the_only_consumption_moment(self):
        svc, corner, _order, serial, cell = stage_a_world()
        slip = svc.sign_claim(corner)

        # 明确提交交货（柜员收货确认）——正常用法保持不变
        out = svc.deliver(slip.ticket_id, present=True)
        self.assertTrue(out.delivered)
        self.assertEqual(out.sheets, [serial])

        # 交货后：台账 1 条、who_received 为真、格子清空可重用
        self.assertEqual(len(svc.ledger_entries()), 1)
        who = svc.who_received(slip.ticket_id)
        self.assertTrue(who["delivered"])
        self.assertEqual(who["sheets"], [serial])
        c = next(c for c in svc.cells() if c["cell_id"] == cell)
        self.assertIsNone(c["sheet_serial"])
        self.assertIsNone(c["signed_to"])
        self.assertEqual(svc.free_cells(), [cell])
        self.assertEqual(svc.sheet(serial)["status"], "delivered")

        # 同一张票重复交货被拒；已交货票不再可校验为可交；台账不重复
        with self.assertRaises(AlreadyDelivered):
            svc.deliver(slip.ticket_id, present=True)
        self.assertFalse(svc.validate_ticket(slip.ticket_id))
        self.assertEqual(len(svc.ledger_entries()), 1)

    def test_prepare_release_present_still_delivers_in_one_call(self):
        """The convenience entry keeps its explicit-delivery normal usage."""
        svc, corner, _order, serial, cell = stage_a_world()
        out = svc.prepare_release(corner, present=True)
        self.assertTrue(out.delivered)
        self.assertEqual(len(svc.ledger_entries()), 1)
        self.assertEqual(svc.who_received(out.ticket_id)["sheets"], [serial])
        self.assertEqual(svc.free_cells(), [cell])

    def test_prepare_release_without_present_only_signs(self):
        svc, corner, _order, _serial, _cell = stage_a_world()
        out = svc.prepare_release(corner, present=False)
        self.assertFalse(out.delivered)
        self.assertEqual(len(svc.ledger_entries()), 0)

    def test_revoked_early_slip_releases_cell_without_ledger(self):
        svc, corner, _order, _serial, cell = stage_a_world()
        slip = svc.sign_claim(corner)
        svc.revoke_ticket(slip.ticket_id, reason="柜员核实：暂签提前打出，未到柜")
        self.assertFalse(svc.validate_ticket(slip.ticket_id))
        self.assertEqual(len(svc.ledger_entries()), 0)
        c = next(c for c in svc.cells() if c["cell_id"] == cell)
        # revoke 释放租约，但纸仍物理在格 → 格仍非空，不能放第二张纸
        self.assertIsNone(c["signed_to"])
        self.assertEqual(c["sheet_serial"], "TEST-SHEET-1")
        # 重新暂签并明确交货，流程恢复
        new = svc.sign_claim(corner)
        out = svc.deliver(new.ticket_id, present=True)
        self.assertTrue(out.delivered)
        self.assertEqual(len(svc.ledger_entries()), 1)


if __name__ == "__main__":
    unittest.main()
