# 阶段一记录：签领条提前打出时，公益印件的纸款算不算用掉？

## 题面动作序列

1. 原提交 `e4f9c8a Initial task materials 2153` 放入临时 Git 工作树
   `/tmp/sp-stage-a`（分支 `stage-a/early-sign-fix`）。
2. 办一张**标为无须本人到柜的旧单**：
   `sign_commitment("BOOKCORNER-A", "OLD-ORDER-1", in_person=False)` +
   `submit_job("OLD-ORDER-1", ..., in_person=False)`。
   公益印件允许图书角派**当天任一柜员**提货，因此下单主体（书角）不要求本人到柜。
3. 放一张**两面已经确定、仍在格内的试纸**：
   `place_confirmed_sheet("TEST-SHEET-1", "OLD-ORDER-1", 1, "BOOKCORNER-A", "C1")`
   （正/背两面候选均唯一为 `BOOKCORNER-A`，最新回执为 `CELL=C1`）。
4. 调用**现有暂签入口** `ReleaseService.sign_claim("BOOKCORNER-A")`，
   **不发生任何到柜/交货动作**。

复现命令（在该工作树根目录）：

```bash
python3 scripts/probe_early_slip.py            # 输出完整 JSON 记录
python3 scripts/probe_early_slip.py --check   # 校验“暂签≠交货”契约
```

原始 JSON 记录：`reports/stage_a_probe_original.json`（修复前）、
`reports/stage_a_probe_fixed.json`（修复后）。

## 修复前（原提交代码）程序此刻的回答 —— 错误

| 问题 | 程序回答 | 证据 |
|------|----------|------|
| 是否实际交付？ | **是（错误）**：`sign_claim` 返回 `delivered=True`；`who_received(T-0001).delivered=True` 且已有 `delivered_at` | `stage_a_probe_original.json -> moment_after_provisional_sign.question_1_actually_delivered = true` |
| 格子能否重用？ | **能（错误）**：`C1.sheet_serial=None, signed_to=None`，`free_cells()=['C1']`；试纸状态已是 `delivered` | `cell_snapshot`、`sheet_status="delivered"` |
| 台账条数？ | **1 条（错误）**：暂签入口直接写出一条 `LedgerEntry` | `question_3_ledger_count = 1` |

根因：`ReleaseService._sign` 末尾有

```python
if not rec.must_collect_in_person or present:
    delivered = self._hand_over(ticket)
```

`sign_claim` 虽以 `present=False` 调用，但旧单 `must_collect_in_person=False`
（“无须本人到柜”）使条件成立，**暂签入口在没有到柜动作时自动交纸、写台账、清格**。
于是“提前打出来的签领条”被当成“确实出柜”，资助方会在纸尚未被取走时就承担纸款。
随后显式 `deliver(T-0001)` 只能得到 `AlreadyDelivered: T-0001 already delivered`。

`probe_early_slip.py --check` 在修复前以退出码 1 失败，三条核心断言全部违反。

## 修复内容（本分支，单独成提交后合回 `settlement`）

把**暂签**与**交货**彻底分成两个事件：

- `_sign` 只建 `ClaimSlip`、预占实纸与格位、写 `claim.signed` 审计，
  永远返回 `delivered=False`，不再调用 `_hand_over`；
- `sign_claim` 成为纯粹的暂签入口（无论 `in_person` 取值）；
- `prepare_release(..., present=True)` 保留“一次调用明确提交交货”的正常用法，
  内部签后显式调用 `deliver`；`prepare_release(..., present=False)` 只签不交；
- `deliver(ticket_id, present=...)` 仍是唯一的交货入口，交货时才
  `_hand_over` → 写台账、置 `delivered_at`、清空格子使其可重用；
- `in_person` 标志只在 `deliver`/`prepare_release` 处决定是否要求 `present`
  （书角旧单 `in_person=False` 时，当天任一柜员的收货确认即构成明确交货动作，
  该语义由后续资助台的 `CounterDesk.hand_over(..., teller_id=..., shift=...)` 落地）。

回归测试 `tests/test_provisional_sign.py` 锁定本契约；原 23 个测试全部保持通过
（合计 29 个测试 OK）。

## 修复后程序此刻的回答 —— 正确

同一动作序列、同一暂签入口、仍无到柜动作：

| 问题 | 程序回答 |
|------|----------|
| 是否实际交付？ | **否**。`sign_claim_outcome.delivered=false`；`who_received(...).delivered=false`、`delivered_at=null`；票 `valid=true, delivered=false` |
| 格子能否重用？ | **此刻不能**。试纸仍 `status=in_cell`、`cell_id=C1`；`C1.sheet_serial=TEST-SHEET-1` 且 `C1.signed_to=BOOKCORNER-A`；`free_cells()==[]`。第二次 `sign_claim` 被 `SameCellConflict` 拒绝，往 C1 放新纸被 `CellOccupied` 拦截。 |
| 台账条数？ | **0 条**（`ledger_entries()==[]`）。 |

随后执行**明确提交交货** `svc.deliver(T-0001, present=True)`：

- `delivered=True`，台账变为 **1 条**，`who_received` 为真并记录手交时间；
- C1 的 `sheet_serial/signed_to` 清空，`free_cells()==['C1']` → 格子**交货后**可重用；
- 重复 `deliver` 抛 `AlreadyDelivered`，台账仍为 1 条（同一张纸永不两次入账）。

结论（题眼）：**公益印件的纸款不是在签领条提前打出（暂签）时用掉，
而是在纸张确实出柜、柜员收货确认并经 `deliver` 写入台账的那一刻才用掉。**
暂签只预占格位；重复读票、作废未交的纸都不贡献份数。后续资助结算层
（`secureprint/funding.py`、`secureprint/counter.py`）只认交货票。
