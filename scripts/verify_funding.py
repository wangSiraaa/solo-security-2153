#!/usr/bin/env python3
"""可重放的资助台验证脚本（verify_funding）。

用法示例::

    # 题面固定联调：两个书角、每柜 1 份、纸款池只余 1 份、会计口统一结算
    python3 scripts/verify_funding.py

    # 录入新的书角、件数与资助额，观察实际结果
    python3 scripts/verify_funding.py --corners 3 --pieces 2 --funding 10
    python3 scripts/verify_funding.py --corners 晨光书角,桥边书角,社区书屋 \
        --pieces 1,2,1 --funding 5 --mode both
    python3 scripts/verify_funding.py --story --check     # 全故事：类别矩阵+断网联调

退出码：``--check`` 时任何不变量校验失败返回 1；正常运行始终写出结果单
（Markdown + JSON）到 ``reports/``（或 --out/--json-out 指定位置）。

仅依赖标准库与本仓库 ``secureprint`` 包。所有时间均为脚本内固定/推进的
仿真时钟，因此同一组输入多次运行结果一致（可重放）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from secureprint.funding_scenarios import (  # noqa: E402
    run_category_matrix,
    run_full_story,
    run_offline_replay,
)

REPORT_DIR = os.path.join(ROOT, "reports")

REASON_CN = {
    "insufficient_balance": "纸款池余额不足：按手交先后，池内余份已被更早回单先用",
    "category_withdrawn": "资助约定撤掉了该类别：实交数不变，但该类不可入账，转欠结",
    "agreement_inactive": "资助约定已停用",
    "outside_window": "不在会计窗口的可入账时段",
    "no_agreement": "没有覆盖该资助类别的活动约定",
    "prealloc_exhausted": "柜面预拨额度已用完",
    "serial_already_charged": "该实纸已在另一笔实付中用过，票不得收回再用",
    "see_arrear_record": "见欠结记录",
}

STATUS_EMOJI = {
    "booked": "✅ 已实付/已入账",
    "partial": "🟡 部分入账",
    "arrears": "⛔ 待结/欠结",
    "prealloc_committed": "🔵 柜面预拨已承诺",
    "pending": "⏳ 待续办",
}


# ---------------------------------------------------------------------------
# input parsing
# ---------------------------------------------------------------------------
def parse_corners(text: str) -> List[Tuple[str, str]]:
    text = text.strip()
    if text.isdigit():
        n = int(text)
        return [(f"C{i + 1:02d}", f"书角{i + 1}") for i in range(n)]
    parts = [p.strip() for p in text.replace("，", ",").split(",") if p.strip()]
    out: List[Tuple[str, str]] = []
    for i, p in enumerate(parts):
        if ":" in p or "=" in p:
            sep = ":" if ":" in p else "="
            cid, name = p.split(sep, 1)
            out.append((cid.strip(), name.strip()))
        else:
            out.append((f"C{i + 1:02d}", p))
    return out


def parse_pieces(text: str, n_corners: int) -> List[int]:
    parts = [int(p) for p in text.replace("，", ",").split(",") if p.strip()]
    if len(parts) == 1:
        return parts * n_corners
    if len(parts) != n_corners:
        raise SystemExit(f"--pieces 个数({len(parts)})与书角数({n_corners})不一致")
    return parts


# ---------------------------------------------------------------------------
# markdown rendering
# ---------------------------------------------------------------------------
def _md_table(headers: List[str], rows: List[List[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |",
             "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(c) if c is not None else "" for c in row) + " |")
    return "\n".join(lines)


def render_offline_md(rep: Dict[str, Any], *, command: str, heading: str) -> str:
    inp = rep["inputs"]
    t = rep["totals"]
    checks = rep["checks"]
    lines: List[str] = []
    lines.append(f"## {heading}")
    lines.append("")
    lines.append(f"- 结算方式：`{rep['mode']}`（central=会计口统一结算；prealloc=柜面预拨额度）")
    corners = "、".join(f"{c['name']}({c['id']},{c['pieces']}份)" for c in inp["corners"])
    lines.append(f"- 录入输入：书角＝{corners}；资助额＝{inp['funding']:g} 元；"
                 f"每份纸款＝{inp['price']:g} 元；资助类别＝{inp['category']['code']}"
                 f"（{inp['category']['name']}）")
    net = rep["network"]
    lines.append(f"- 时间线：{net['outage_start']} 断网半班 → "
                 f"{net['reconnect_at']} 恢复联通 → 回单续办结算 "
                 f"{rep['rows'][0]['settled_at'] if rep['rows'] else ''}")
    lines.append("")
    lines.append("### 两处（各柜）付款状态与手交时间")
    rows = []
    for r in rep["rows"]:
        reason = REASON_CN.get(r["arrear_reason"] or "", r["arrear_reason"] or "")
        rows.append([
            f"{r['corner_name']}<br>{r['corner_id']}",
            r["order_id"],
            r["category"],
            r["pieces"],
            r["handed_at"],
            r["shift"],
            r["receipt_id"],
            r["paid_at"] or "—",
            STATUS_EMOJI.get(r["settlement_status"], r["settlement_status"]),
            reason,
        ])
    lines.append(_md_table(
        ["柜台", "订单", "资助类别", "件数", "手交时间", "手交班次", "收货票/回单",
         "实付/入账时间", "付款状态", "说明"],
        rows,
    ))
    lines.append("")
    lines.append("### 合计消耗")
    lines.append("")
    lines.append(_md_table(
        ["指标", "份数", "金额（元）"],
        [
            ["实际出柜（确实交手）", t["delivered_pieces"], f"{t['delivered_amount']:.2f}"],
            ["已入账 / 实付", t["booked_pieces"], f"{t['booked_amount']:.2f}"],
            ["待结 / 欠结", t["arrear_pieces"], f"{t['arrear_amount']:.2f}"],
            ["资助约定尚可支用余额（结算后）", "—", f"{t['agreement_balance_after']:.2f}"],
            ["资助约定已用额度", "—", f"{t['agreement_used_amount']:.2f}"],
        ],
    ))
    lines.append("")
    quota_rows = rep.get("quota_states") or rep.get("allocations") or []
    if quota_rows:
        lines.append("### 柜面预拨额度（结算时实际占用）")
        lines.append("")
        lines.append(_md_table(
            ["额度号", "柜台", "预拨（元）", "已承诺（元）", "剩余（元）"],
            [[q["quota_id"], q["corner_id"], f"{q['reserved_amount']:.2f}",
              f"{q['used_amount']:.2f}", f"{q['remaining_amount']:.2f}"]
             for q in quota_rows],
        ))
        lines.append("")
    lines.append("### 不变量校验（可重放自检）")
    lines.append("")
    for k, v in checks.items():
        if k == "clawback_error":
            continue
        mark = "✅" if v is True else ("—" if v in (None,) else "❌")
        lines.append(f"- {mark} `{k}` = {json.dumps(v, ensure_ascii=False)}")
    lines.append("")
    lines.append(f"复放命令：`{command}`")
    lines.append("")
    return "\n".join(lines)


def render_matrix_md(matrix: Dict[str, Any]) -> str:
    lines: List[str] = ["## 资助类别矩阵：一笔申请、两张不同类别试纸、各自成单", ""]

    def case_block(title: str, case: Dict[str, Any], note: str) -> None:
        lines.append(f"### {title}")
        lines.append(note)
        lines.append("")
        rows = []
        for r in case["rows"]:
            reason = REASON_CN.get(r["arrear_reason"] or "", r["arrear_reason"] or "")
            rows.append([
                r["side"], f"{r['corner_name']}({r['corner_id']})", r["order_id"],
                r["category"], r["pieces"], r["handed_at"],
                STATUS_EMOJI.get(r["status"], r["status"]),
                r["booking_id"] or "—", r["arrear_id"] or "—", reason,
            ])
        lines.append(_md_table(
            ["侧", "柜台", "订单", "类别", "件数", "手交时间", "结算状态",
             "入账号", "欠结号", "原因"],
            rows or [["—", "（无收货票：该单未实际出柜）", "", "", "", "", "", "", "", ""]],
        ))
        tt = case["totals"]
        lines.append("")
        lines.append(
            f"- 实际交付 **{tt['actually_delivered_pieces']}** 份；"
            f"可入账 **{tt['booked_pieces']}** 份 / {tt['booked_amount']:.2f} 元；"
            f"欠结 **{tt['arrear_pieces']}** 份 / {tt['arrear_amount']:.2f} 元；"
            f"约定余额 {tt['agreement_balance']:.2f} 元。"
        )
        lines.append("")

    c1 = matrix["case_1_both_orders_handed_over"]
    case_block(
        "情形一：两单都实际交出 → 两类均可入账",
        c1,
        "申请 APP-CAT-MATRIX 含 CAT-A（ORD-A）与 CAT-B（ORD-B）两条各自成单的线；"
        "两柜均完成柜员收货确认。",
    )
    sv = matrix["second_application_after_usage"]
    lines.append("### 随后另一件申请看得见已用额度")
    lines.append("")
    lines.append(
        f"- 新申请 {sv['app_id']} 提交后，约定已用 **{sv['agreement_used_pieces']}** 份 / "
        f"{sv['agreement_used_amount']:.2f} 元，余额 **{sv['agreement_balance_now']:.2f}** 元；"
        f"`new_application_sees_used_quota={sv['new_application_sees_used_quota']}`。"
    )
    lines.append("")
    c2 = matrix["case_2_application_unchanged_only_one_out"]
    case_block(
        "情形二：申请不变，只少做一次出柜 → 按真正交出的数目结算",
        c2,
        "ORD-B 的试纸仅完成提前暂签（`sign_claim`），没有到柜交货；"
        "暂签时刻：`delivered_at_sign=False`、台账 0 条、格子仍被活单占用。",
    )
    c3 = matrix["case_3_original_tickets_one_category_withdrawn"]
    case_block(
        "情形三：沿用原来两单的收货票（新干净世界复现），资助约定撤掉 CAT-B",
        c3,
        "实际交付数仍为 2 份；约定在结算前 `withdraw_category('CAT-B')`，"
        "CAT-A 照常入账，CAT-B 转为欠结——可入账份数由 2 变为 1。",
    )
    return "\n".join(lines)


def render_result_md(reports: List[Tuple[str, Dict[str, Any]]], *, command: str,
                     story: Dict[str, Any] | None) -> str:
    lines = [
        "# 资助台联调结果单（可重放验证）",
        "",
        "> 由 `scripts/verify_funding.py` 生成；时间为脚本仿真时钟，输入固定时结果可逐位复现。",
        "> 资助查询视图不含正文、不含提货柜员身份（见各报告 `checks.privacy_*`）。",
        "",
    ]
    for heading, rep in reports:
        lines.append(render_offline_md(rep, command=command, heading=heading))
    if story is not None:
        lines.append(render_matrix_md(story["category_matrix"]))
        lines.append(render_offline_md(
            story["offline_prealloc_generous"],
            command=command,
            heading="附：柜面预拨额度模式（资助额 2、两柜各 1 份 → 两柜断网均可承诺、恢复后均入账）",
        ))
    lines.append("---")
    lines.append("")
    lines.append("## 结论")
    lines.append("")
    lines.append("- 纸款在**确实出柜 + 柜员收货确认 + 收货票结算**时才用掉；"
                 "提前暂签、重复读票、作废未交的纸均不贡献份数。")
    lines.append("- 池余 1 份、两柜各实交 1 份时，按手交先后先交先结："
                 "一柜 `已实付`，另一柜 `待结/欠结`；合计消耗 1 份，待结 1 份。")
    lines.append("- 已实付的票幂等不可重复结算，其实纸序列号不可被另一笔回收再用。")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def run(args) -> int:
    corners = parse_corners(args.corners)
    pieces = parse_pieces(args.pieces, len(corners))
    command = "python3 scripts/verify_funding.py " + " ".join(
        [f"--corners {args.corners}", f"--pieces {args.pieces}",
         f"--funding {args.funding:g}", f"--price {args.price:g}",
         f"--mode {args.mode}"] + (["--story"] if args.story else [])
        + (["--check"] if args.check else [])
    )

    modes = ["central", "prealloc"] if args.mode == "both" else [args.mode]
    reports: List[Tuple[str, Dict[str, Any]]] = []
    for mode in modes:
        rep = run_offline_replay(
            corners, pieces, args.funding, price=args.price, mode=mode,
        )
        heading = ("断网半班联调 · 会计口统一结算（池余一份 × 两柜实交）"
                   if mode == "central"
                   else "断网半班联调 · 柜面预拨额度")
        reports.append((heading, rep))
        print(f"[{mode}] rows={len(rep['rows'])} totals={rep['totals']}")
        failed = [k for k, v in rep["checks"].items() if v is False]
        if failed:
            print(f"[{mode}] CHECK FAILURES: {failed}", file=sys.stderr)

    story = run_full_story() if args.story else None
    if story is not None:
        cm = story["category_matrix"]
        print("[story] matrix cases:",
              "c1 booked=", cm["case_1_both_orders_handed_over"]["totals"]["booked_pieces"],
              "c2 booked=", cm["case_2_application_unchanged_only_one_out"]["totals"]["booked_pieces"],
              "c3 booked=", cm["case_3_original_tickets_one_category_withdrawn"]["totals"]["booked_pieces"],
              "c3 arrear=", cm["case_3_original_tickets_one_category_withdrawn"]["totals"]["arrear_pieces"])

    md = render_result_md(reports, command=command, story=story)

    out_md = args.out or os.path.join(REPORT_DIR, "settlement_result.md")
    out_json = args.json_out or os.path.splitext(out_md)[0] + ".json"
    os.makedirs(os.path.dirname(os.path.abspath(out_md)), exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(out_json)), exist_ok=True)
    with open(out_md, "w", encoding="utf-8") as fh:
        fh.write(md)
    payload: Dict[str, Any] = {
        "command": command,
        "offline_runs": [r for _h, r in reports],
    }
    if story is not None:
        payload["story"] = story
        story_md = os.path.join(os.path.dirname(os.path.abspath(out_md)), "story_result.md")
        story_json = os.path.join(os.path.dirname(os.path.abspath(out_md)), "story_result.json")
        with open(story_md, "w", encoding="utf-8") as fh:
            fh.write(render_matrix_md(story["category_matrix"]))
            fh.write("\n\n" + render_offline_md(
                story["offline_central_narrative"], command=command,
                heading="附：题面固定断网叙事（central，资助额 1）"))
        with open(story_json, "w", encoding="utf-8") as fh:
            json.dump(story, fh, ensure_ascii=False, indent=2, default=str)
        print("wrote", story_md)
        print("wrote", story_json)
    with open(out_json, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)
    print("wrote", out_md)
    print("wrote", out_json)

    if args.check:
        all_checks_ok = True
        for _h, rep in reports:
            for k, v in rep["checks"].items():
                if v is False:
                    all_checks_ok = False
                    print(f"CHECK FAIL {rep['mode']}: {k}", file=sys.stderr)
        if story is not None:
            c1 = story["category_matrix"]["case_1_both_orders_handed_over"]["totals"]
            c2 = story["category_matrix"]["case_2_application_unchanged_only_one_out"]["totals"]
            c3 = story["category_matrix"]["case_3_original_tickets_one_category_withdrawn"]["totals"]
            expect = [(c1["booked_pieces"], 2), (c2["booked_pieces"], 1),
                      (c2["actually_delivered_pieces"], 1),
                      (c3["actually_delivered_pieces"], 2),
                      (c3["booked_pieces"], 1), (c3["arrear_pieces"], 1)]
            for got, want in expect:
                if got != want:
                    all_checks_ok = False
                    print(f"STORY CHECK FAIL: got {got}, want {want}", file=sys.stderr)
        if not all_checks_ok:
            return 1
        print("[verify] all invariant checks passed")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description="可重放的公益印件资助台验证：录入书角/件数/资助额，观察实际结算结果。")
    p.add_argument("--corners", default="晨光书角,桥边书角",
                   help="书角数量(如 3)或逗号分隔名称(如 晨光书角,桥边书角)；可用 ID:名称")
    p.add_argument("--pieces", default="1",
                   help="每书角件数(单个整数)或逗号分隔的逐角件数")
    p.add_argument("--funding", type=float, default=1.0, help="资助额（元）；单价默认 1 元/份")
    p.add_argument("--price", type=float, default=1.0, help="每份纸款单价（元/份）")
    p.add_argument("--mode", choices=["central", "prealloc", "both"], default="central",
                   help="断网结算方式：会计口统一结算 / 柜面预拨额度 / 两者都跑")
    p.add_argument("--story", action="store_true", help="额外生成类别矩阵与全故事报告")
    p.add_argument("--check", action="store_true", help="校验全部不变量与题面期望值，失败退出 1")
    p.add_argument("--out", help="结果单 Markdown 输出路径（默认 reports/settlement_result.md）")
    p.add_argument("--json-out", help="结果 JSON 输出路径（默认与 Markdown 同基名 .json）")
    args = p.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
