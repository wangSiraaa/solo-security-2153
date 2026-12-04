# 干净 Git 工作树联调验证记录（交收版本 settlement）

## Git 工作树拓扑（按题面 choreography 留痕）

```
/workspace                 主工作树   分支 settlement        HEAD=84d9e97（交收版本）
/tmp/sp-stage-a            临时工作树  分支 stage-a/early-sign-fix  HEAD=43d8cdc（阶段一修复）
/tmp/sp-settlement-clean   干净工作树  detached @ settlement(84d9e97)（最终联调）
```

- 原提交 `e4f9c8a Initial task materials 2153` 先放入临时工作树 `/tmp/sp-stage-a`；
- 阶段一诊断与修复在该树单独成提交 `43d8cdc`，再以 `--no-ff` 合并回本机交收分支
  `settlement`（合并提交 `2059afe`）；
- 资助结算在 `settlement` 上接续：`4ed0ae3`（交货封存柜员/班次）、
  `84d9e97`（资助结算层 + 可重放脚本 + 51 测试 + 结果单）；
- 最后 `git worktree add --detach /tmp/sp-settlement-clean settlement` 另起干净树，
  在其中跑兼容练习与资助台联调。

## 在干净工作树中执行的命令与结果

| 步骤 | 命令（cwd=/tmp/sp-settlement-clean） | 结果 | 日志 |
|------|--------------------------------------|------|------|
| 兼容练习 + 资助台联调 | `python3 -m unittest discover -s tests -v` | **Ran 51 tests … OK**（原 23 + 阶段一契约 6 + 资助 22），退出 0 | `verification_clean_unittest.log` |
| 阶段一探针契约 | `python3 scripts/probe_early_slip.py --check` | `contract OK`，退出 0 | `verification_clean_probe.log` |
| 题面全故事可重放验证 | `python3 scripts/verify_funding.py --story --check` | `[verify] all invariant checks passed`，退出 0 | `verification_clean_replay.log` |
| 新输入参数化冒烟 | `python3 scripts/verify_funding.py --corners 4 --pieces 3 --funding 12 --mode both --check --out /tmp/clean_custom.md --json-out /tmp/clean_custom.json` | 4 角 × 3 份 = 12 份全入账，两模式 checks 全 True，退出 0 | `verification_clean_custom.log` |

确定性（可重放）校验：干净树新生成的 `settlement_result.md/.json`、
`story_result.md/.json` 与 `/workspace` 中已提交版本 **逐字节相同**
（`diff -q` 全部 IDENTICAL）；干净树 `git status` 为空。

## 结果单核心：断网半班 · 池余一份 · 两处柜台

来源：`reports/settlement_result.md`（由 `scripts/verify_funding.py` 生成，
仿真时钟固定）。

| 柜台 | 订单/回单 | 手交时间 | 手交班次 | 恢复联通后续办时间 | 两处付款状态 |
|------|-----------|----------|----------|--------------------|--------------|
| 晨光书角 C01 | ORD-C01 / RCP-C01-0001 | 2026-12-04 **09:05:00+00:00** | 断网半班 | 2026-12-04 10:00:10+00:00 | ✅ **已实付/已入账** BK-00001（先交先结，用掉池内最后 1 份） |
| 桥边书角 C02 | ORD-C02 / RCP-C02-0001 | 2026-12-04 **09:20:00+00:00** | 断网半班 | 2026-12-04 10:00:10+00:00 | ⛔ **待结/欠结** AR-00001（`insufficient_balance`） |

**合计消耗**：实际出柜 2 份；已入账/实付 **1 份（1.00 元）**；待结/欠结 1 份
（1.00 元）；资助约定结算后尚可支用余额 0.00 元。

不变量自检（结果单 `checks` 全 ✅）：断网期间会计记录 0 条；重复续办幂等无新记录；
重复读票只增读计数；已入账序列号唯一；已实付票被回收复用遭 `PaidSerialReuse` 拦截；
资助查询不含柜员身份与实纸流水号/正文。

## 类别矩阵在干净树的复跑值

- 情形一（两单两类全交）：交付 2 / 入账 **2** / 欠结 0；新申请可见已用 2 份、余额 8；
- 情形二（申请不变、只交 A）：交付 1 / 入账 **1**（B 仅有提前暂签，台账 0）；
- 情形三（原两票复现、约定撤 CAT-B）：交付 2 / 入账 **1**（CAT-A）/ 欠结 **1**（CAT-B
  `category_withdrawn`）——可入账份数随撤类由 2 变 1。

## 复放方式（库内脚本，可录入新的书角、件数、资助额）

```bash
python3 scripts/verify_funding.py                 # 题面默认叙事，出 reports/settlement_result.*
python3 scripts/verify_funding.py --story --check # 加类别矩阵与预拨模式全故事
python3 scripts/verify_funding.py --corners <书角数或逗号名单> \
    --pieces <每角件数或逗号列表> --funding <资助额> \
    --price <每份单价> --mode {central,prealloc,both} --check
bash scripts/run_all_checks.sh                    # 全量一键回归
```
