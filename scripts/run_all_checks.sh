#!/usr/bin/env bash
# 一键回归：兼容练习（原有保密发件 23 测试 + 阶段一暂签契约 6 测试）
#           与资助台联调（tests/test_funding.py，共 22 测试）
#           + 阶段一探针契约 + 可重放资助验证脚本（含题面全故事与不变量）。
#
# 用法：bash scripts/run_all_checks.sh
# 仅依赖 Python 标准库。
set -u
cd "$(dirname "$0")/.." || exit 2

echo "=================================================================="
echo "[1/4] 全部单元/集成测试 (python3 -m unittest discover -s tests)"
echo "=================================================================="
python3 -m unittest discover -s tests -v
TEST_RC=$?

echo
echo "=================================================================="
echo "[2/4] 阶段一探针：暂签≠交货 契约校验"
echo "=================================================================="
python3 scripts/probe_early_slip.py --check >/tmp/probe_contract.json
PROBE_RC=$?
echo "probe --check exit=$PROBE_RC (记录见 reports/stage_a_early_slip.md)"

echo
echo "=================================================================="
echo "[3/4] 资助台可重放验证（题面固定叙事 + 类别矩阵 + 不变量 --check）"
echo "=================================================================="
python3 scripts/verify_funding.py --story --check
VERIFY_RC=$?

echo
echo "=================================================================="
echo "[4/4] 参数化新输入冒烟：3 书角 × 2 件 × 资助额 10，两种结算方式"
echo "=================================================================="
TMP_MD="$(mktemp -d)/custom_result.md"
python3 scripts/verify_funding.py --corners 3 --pieces 2 --funding 10 \
    --mode both --check --out "$TMP_MD"
CUSTOM_RC=$?

echo
echo "=================================================================="
echo "汇总：unittest=$TEST_RC  probe=$PROBE_RC  verify_story=$VERIFY_RC  custom=$CUSTOM_RC"
echo "结果单：reports/settlement_result.md / reports/story_result.md"
echo "=================================================================="
if [ "$TEST_RC" -ne 0 ] || [ "$PROBE_RC" -ne 0 ] || [ "$VERIFY_RC" -ne 0 ] || [ "$CUSTOM_RC" -ne 0 ]; then
  exit 1
fi
echo "ALL CHECKS PASSED"
