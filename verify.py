#!/usr/bin/env python3
"""Root entry point for the replayable funding verification.

Delegates all arguments to ``scripts/verify_funding.py``; see that module's
docstring for the full CLI (new book corners / piece counts / funding amounts,
settlement modes, ``--story`` and ``--check``).

Examples::

    python3 verify.py                 # 题面默认断网两柜联调，写 reports/settlement_result.*
    python3 verify.py --story --check # 类别矩阵 + 断网全故事 + 不变量校验
    python3 verify.py --corners 3 --pieces 2 --funding 10 --mode both
"""

import os
import runpy
import sys

if __name__ == "__main__":
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "scripts", "verify_funding.py")
    sys.argv[0] = script
    runpy.run_path(script, run_name="__main__")
