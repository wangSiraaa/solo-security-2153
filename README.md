# 保密文印室发件服务（模拟）

> 保密文件只印出了正面，谁可以从取件格里拿走这一张纸？

**答案：谁都不行。** 只要有一面（例如背面）尚未回报，或回报后仍无法唯一
归到某一个人，这张纸就仍可能带他人的保密内容。它必须留在格子里（或放进
隔离袋），由柜员核实后安全清退，**不能签给当前取件人**。本服务把这条规则
落成代码：发件签认只认“按每张在途实纸还原出的当前状态”，绝不按工单上写的
归属来放行。

## 为什么这样设计

题目强调三件事是**不同事件**：

1. 设备接令（`submit_job`）；
2. 纸张经过正反两面（`report_face(FRONT/BACK)`）；
3. 纸张落入逐格独立上锁的取件箱（`report_receipt(CELL)`）。

所以所有权**不能**从工单推断，而必须对每张实纸用
**流水号 + 两面标记 + 传感器回执**重新还原。残留工单可能在换人后才传来
“背面完成”的回报，因此：
- 面标记与回执都是**追加式**，最新一条胜出；
- 面标记自带 `job_id`，可以来自旧工单（`OLD-JOB`），与当前作业无关；
- 任何一张在途纸变化，都会让**在此之前签好的领条失效**（`_sweep_stale_slips`）。

## 还原规则（`Sheet.face_reconstruction`）

每面按最新面标记给出三种状态：

| 状态 | 含义 | 可否放行 |
|------|------|----------|
| `unknown` | 该面尚无任何标记 | 否（可能带任何人内容） |
| `ambiguous` | 候选归属 ≥ 2（如 `{甲,乙}`） | 否 |
| `confirmed` | 候选归属唯一 | 仅当两面都唯一且同属收件人 |

判定顺序（`_check_sheet_for_release`）：
1. 任一面**只可能**属于别人 → `ForeignContent`；
2. 任一面未知、或可能是收件人也可能是别人 → `AmbiguousOwnership`（“仅背面
   可能带他人内容也不能交”的情形）；
3. 内容确认后，还要求最新回执是**已上锁的箱格**（`IN_CELL`），否则
   `UnsafeLocation`；
4. 该格若已被签给别人，`SameCellConflict`。

## 回执与事故

- `CELL`：落入上锁格 → `in_cell`，可参与签认。
- `JAM` / `TRAY`（卡纸、敞口废纸盘）：**不**登记为安全送达，而是
  `quarantined` 并写审计事件 `incident.quarantine`；可由柜员核实后
  `dispose_quarantined` 安全清退。
- 卡纸可 `clamp_clear_and_reprint`：旧纸作废，**重新生成一张新实纸**（新的
  流水号），并把已知面标记带过去。

## 齐套签认

- 收件人须先签**保管承诺**（`sign_commitment`）。
- `sign_claim` 只有在整份材料（作业全部页的活跃实纸）都还原为“确属本人且都在
  上锁格内”时才成功；否则 `NotComplete` / 各类拒绝。
- 领条（`ClaimSlip`）会**预占箱格**（`signed_to`），但**签领条 ≠ 交纸**。
  必须本人在场才 `deliver`（`present=True`）；否则 `RecipientAbsent`。
- 全局不变量：**同一张纸永远不能出现在两条送达记录里**；同一格不能同时被两条
  有效未交领条占用。纸交出去后格子清空、可再次使用；历史留在台账里。

## “仅剩一个空安全格、甲乙两人”的排印策略

见 `secureprint/planner.py`、`secureprint/scenarios.py`。

建模：
- **一个**空格（`FREE`），但纸一交出去格子就空出来 → 规划的是**先后顺序**；
  一次只放一张“已查明纸面的新纸”（`place_confirmed_sheet`）。
- 甲：两张都须本人收取，第一张已在甲自己的格（`JIA`），第二张未印；甲
  **收齐才同时领走**（`must_collect_all`）。
- 乙：一张密件，要求立即取，乙马上到（到达早、停留窗口短）。
- 设备可替**尚未到场**的人“先补印”（这正是“先补甲”的含义）；但**交纸**
  必须本人在场。

规划器从**同一初始状态**分别模拟两种顺序，并如实给出各自的下行情景：

| 顺序 | 结果 | 风险 |
|------|------|------|
| 先补甲 | 甲的成套单保住，甲到场后同时领走、腾出两格 | **若甲晚于乙的窗口，乙可能空手**，须等甲到场腾格后再补乙 |
| 先办乙 | 乙立刻取走一份请求，格子立刻空出 | **若乙临时改期，乙的单据占着最后一格，甲的附件仍不能交齐** |

两次“临时到场变化”会**翻转建议**（可在 `run_two_arrival_changes` 输出中看到）：

- **甲晚到、乙按期** → 建议 `乙→甲`（若先补甲，乙空手）。
- **乙改期、甲按期** → 建议 `甲→乙`（若先办乙，甲不能齐套）。

不论选哪种顺序，底层 `ReleaseService` 都保证**同一张纸、同一箱格不会签给
两个人**。

## 运行

```bash
python3 -m unittest discover -s tests -v   # 全部测试（兼容练习 29 + 资助台联调 22）
python3 -m secureprint.demo                # 两个场景的可读演示

# 阶段一探针：提前打出的暂签领条此刻怎么回答（三问 + 契约 --check）
python3 scripts/probe_early_slip.py --check

# 可重放资助验证：默认题面叙事（2 书角 × 1 份 × 池余 1 份，会计口统一结算）
python3 scripts/verify_funding.py --story --check
# 等价的根目录入口：python3 verify.py --story --check
# 录入新的书角、件数、资助额，观察实际结果
python3 scripts/verify_funding.py --corners 3 --pieces 2 --funding 10 --mode both
python3 scripts/verify_funding.py --corners 晨光书角,桥边书角,社区书屋 \
    --pieces 1,2,1 --funding 5 --mode central --check

bash scripts/run_all_checks.sh            # 一键：全部测试 + 探针 + 全故事 + 参数化冒烟
```

仅用标准库（`sqlite3` 持久化、`unittest` 测试）。验证脚本为确定性仿真时钟，
同一组输入多次运行结果一致；结果单写到 `reports/settlement_result.md`
（+ `.json`），类别矩阵与断网全故事写到 `reports/story_result.md`。

## 模块

| 文件 | 职责 |
|------|------|
| `secureprint/models.py` | 实纸、面标记、回执、箱格、工单、领条、台账、审计 |
| `secureprint/service.py` | 还原、签认、**暂签/交货分离**、失效、隔离、持久化 |
| `secureprint/planner.py` | 一个空格下的先后顺序模拟与建议 |
| `secureprint/scenarios.py` | 构造题述初始状态；两次到场变化 |
| `secureprint/store.py` | sqlite 原子快照（重启后按件号可查） |
| `secureprint/demo.py` | 可读演示 |
| `secureprint/clock.py` | 可推进的 `ScriptedClock`（验证脚本可重放） |
| `secureprint/funding.py` | 资助约定/申请、收货票、入账与欠结、会计窗口、幂等与防重复用款、隐私查询 |
| `secureprint/counter.py` | `CounterDesk`：柜台封装发件服务，暂签→柜员确认交货→封收货票/回单册 |
| `secureprint/funding_scenarios.py` | 类别矩阵三情形 + 断网两柜联调（central/prealloc）编排与自检 |
| `scripts/probe_early_slip.py` | 阶段一三问探针（修复前后行为对照，`--check` 契约） |
| `scripts/verify_funding.py` | 可重放验证脚本（录入书角/件数/资助额，出结果单） |
| `scripts/run_all_checks.sh` | 一键回归 |
| `tests/test_release.py` | 兼容练习端到端测试（原 23 个） |
| `tests/test_provisional_sign.py` | 阶段一暂签≠交货契约回归（6 个） |
| `tests/test_funding.py` | 资助台联调（22 个） |

## 重启后按件号查“谁实际收到了什么”

`who_received(ticket_id)` 从**台账**（持久化）读取：只有真正交出去的领条才会
出现在台账里，返回收件人、实纸流水号、箱格号与时间。被隔离/未交付的领条
`delivered=False`，不会被伪记成送达。

```python
svc = ReleaseService.reopen(CustodyStore("custody.db"))
svc.who_received("T-0001")
# {'ticket_id': 'T-0001', 'recipient': '甲', 'sheets': [...], 'delivered': True, ...}
```

---

# 公益印件资助结算（阶段一 → 阶段三）

社区制作室把自愿领取的练习纸交给合作图书角。公益印件允许图书角派**当天任一
柜员**提货，资助方只负担**确实出柜**的纸张。上面的保密发件服务提供了底层
“一张实纸只能交一次、格子交货后才重用、台账只记真交付”的不变量；本章在其上
加一层资助结算。

## 阶段一：签领条提前打出，纸款什么时候才算用掉？

**答案：暂签那一刻不用，只有明确交货（柜员收货确认 → `deliver` 写台账）才用。**

题面构造：一张标为“无须本人到柜”的旧单（`in_person=False`）+ 一张两面已确定、
仍在格内的试纸，调用现有暂签入口 `sign_claim` 且无到柜动作。对**原提交**
`e4f9c8a` 在临时工作树 `/tmp/sp-stage-a`（分支 `stage-a/early-sign-fix`）运行
`scripts/probe_early_slip.py`，记录到原代码的错误回答：

| 三问 | 原代码（修复前） | 修复后 |
|------|------------------|--------|
| 是否实际交付 | `delivered=True`（暂签竟自动 `_hand_over`） | **否**，`who_received.delivered=False` |
| 格子能否重用 | 立即清空、`free_cells()` 含该格（错误） | **不能**：纸仍在格、活暂签租约在身，二次暂签 `SameCellConflict` |
| 台账条数 | 1（错误） | **0** |

根因是 `_sign` 里 `if not rec.must_collect_in_person or present: self._hand_over(...)`
让 `in_person=False` 旧单的暂签自动交货。修复（提交 `43d8cdc`，已 `--no-ff`
合回本仓交收分支 `settlement`，合并 `2059afe`）把两个事件彻底分开：

- `sign_claim` 永远只暂签（预占实纸/格位，`delivered=False`）；
- 交货只经 `deliver(ticket_id, present=..., received_by=..., shift=...)`
  或 `prepare_release(..., present=True)`；
- `in_person` 只决定交货时是否要求本人在场；书角旧单下，当天任一柜员的
  收货确认就是明确交货动作。修复记录见 `reports/stage_a_early_slip.md`
  与 `reports/stage_a_probe_{original,fixed}.json`。

## 制版柜收货票（`secureprint/counter.py` + `funding.py`）

`CounterDesk` 为每个柜台/书角持有一个真实 `ReleaseService`：

```
open_order(in_person=False) → 放两面确定的试纸入格
  → sign_provisional()                 # 暂签：提前打条，不封收货票、不写台账
  → confirm_handover(teller_id, shift) # 柜员收货确认 = 真出柜
       → svc.deliver(..., received_by, shift)
       → HandoverReceipt（封：实交流水号、各自资助类别、件数、手交班次/时间）
       → 可选 JSONL 回单册（断网持久化）
```

计数铁律（均有测试）：

- **暂签**不产生 `HandoverReceipt`，会计窗口看不到、份数为 0；
- **重复阅读同一张票**只增加 `read_count`；重复 `settle_receipt` 返回
  `duplicate=True` 的同一结果，不新增入账/欠结、不扣余额；
- **作废前没交出的纸**（卡纸/隔离/处置）使暂签失效、交货被拒，不产生票、不贡献份数；
- 每张实纸的序列号在会计窗口的 `_charged_serials` 中至多被一笔实付占用；
  已实付的票不能收回给另一笔用（跨票复用同序列号抛 `PaidSerialReuse`）。

## 会计窗口（`secureprint/funding.py`）

`AccountingWindow` 持有自己的：

- **活动约定** `FundingAgreement`：资助方、覆盖的资助类别（可 `withdraw_category`
  撤类 / `deactivate` 停用）、**尚可支用余额** `balance` 与资助额 `budget`、
  **可入账时段** `bookable_from/to`；
- **资助申请** `FundingApplication`：多行 `ApplicationLine(order_id, category, pieces)`，
  一笔申请可含不同类别、各自成单；申请本身不扣额度；
- 结算产物：`BookingRecord`（真实入账/实付）与 `ArrearRecord`（欠结/待结，
  带原因：余额不足 / 类别撤掉 / 约定停用 / 不在时段 / 无约定 / 预拨用尽）。

结算按 `(handed_at, seq)` 排序、**先交先结**，逐行匹配申请行→约定类别→时段→余额。
入账即扣余额；之后另一件申请通过 `agreement_usage` / `application_usage`
看得见已用额度（矩阵情形一：两单入账后新申请看到已用 2 份、余额 8）。

**资助查询隐私**：`HandoverReceipt.funding_view()` 与
`AccountingWindow.funder_query()` 只给类别/件数/金额/状态/时间，
**不含正文、不含实纸流水号、不含提货柜员**（柜员号只留在交收侧收货票与
台账 `received_by/shift` 中；测试扫描查询 JSON 断言不泄漏）。

## 类别矩阵（`run_category_matrix`，报告 `reports/story_result.md`）

一笔申请 `APP-CAT-MATRIX` 标明 `CAT-A`（ORD-A）与 `CAT-B`（ORD-B）两张不同类别、
各自成单的试纸：

| 情形 | 实际交付 | 可入账 | 欠结 | 关键变化 |
|------|---------|--------|------|----------|
| 一：两单都实交 | 2 | **2**（A、B 均 `booked`） | 0 | 新申请可见已用 2 份、余额 8 |
| 二：申请不变，只做 A 一次出柜（B 仅暂签） | 1 | **1** | 0 | 按真正交出数目结算；B 的提前暂签不计数 |
| 三：用原两单收货票复现，约定撤掉 CAT-B | 2 | **1**（仅 A） | 1（B=`category_withdrawn`） | 交付数不变，可入账份数 2→1 |

## 断网半班联调（`run_offline_replay`，结果单 `reports/settlement_result.md`）

联通时纸款池只余 **1 份**（约定预算 1 元、单价 1 元/份）。08:30 断网半班，
两处柜台（晨光书角 C01、桥边书角 C02）各有一笔合资助条件的实交：

| 柜台 | 手交时间 | 回单 | 恢复联通后续办（10:00:10） | 付款状态 |
|------|----------|------|----------------------------|----------|
| 晨光书角 C01 | 09:05 | RCP-C01-0001 | 先交先结，用掉池内最后 1 份 | ✅ 已实付/已入账（BK-00001） |
| 桥边书角 C02 | 09:20 | RCP-C02-0001 | 余额 0 | ⛔ 待结/欠结（AR，`insufficient_balance`） |

合计：实际出柜 2 份；**用款合计 1 份 / 1.00 元**；待结 1 份；池余额 0。
断网期间两柜都能接单/交货/开回单，会计窗口在重连前记录数为 0；重连后凭回单续办。
重复续办全部 `duplicate`、余额不变；伪造复用已付序列号被 `PaidSerialReuse` 拦截；
资助查询无柜员/正文泄漏（报告 `checks` 全绿）。

两种断网结算模式都实现并可参数化：

- `--mode central`（会计口统一结算）：柜台只开离线回单，重连后会计口统一竞争余额；
- `--mode prealloc`（柜面预拨额度）：联通时会计口按柜预拨并从约定余额预留
  （`CounterQuota`），断网时柜台在预拨额内本地承诺（`prealloc_committed`），
  重连后 `reconcile_batch` 只登记入账、不再二次扣款。资助额 2、两柜各 1 份时
  两柜断网均可承诺、恢复后均实付；资助额 1 时按柜台顺序仅 C01 拿到预拨，
  C02 回单回落共享池仍为欠结。

## Git 工作树与可重放验证

- 原提交 `e4f9c8a` 放入临时工作树 `/tmp/sp-stage-a`（分支
  `stage-a/early-sign-fix`）完成诊断与修复；
- 修复**单独** `--no-ff` 合回本机交收分支 `settlement`；资助结算在该分支上接续；
- 最终拿交收版本另起干净工作树 `/tmp/sp-settlement-clean`（detached 于
  `settlement`  tip）跑兼容练习与资助台联调，日志在 `reports/verification_clean_*.log`；
- 库内保留 `scripts/verify_funding.py`：可录入**新的书角数量/名称、每角件数、
  资助额、单价、结算模式**，输出结果单与 JSON，并以 `--check` 校验全部不变量。

```bash
# 任意新参数观察实际结果（示例：3 个新书角、每角 2 份、资助 10 元、两种模式）
python3 scripts/verify_funding.py --corners 3 --pieces 2 --funding 10 --mode both --check
```
