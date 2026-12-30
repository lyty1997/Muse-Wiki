# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""常规 CI 运行固定预算。仅显式 --extended 增加生成次数。"""

import argparse
import subprocess
import sys

from .history import history
from .oracle import independent_parser
from .ordering import ordering
from .properties import properties
from .reader import reader


def main() -> None:
    if not __debug__:
        raise RuntimeError("文档语义门禁不能关闭断言")
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--extended", action="store_true")
    extended = parser.parse_args().extended
    budget = 512 if extended else 64
    with independent_parser() as oracle:
        history(oracle)
        properties(oracle, budget)
    ordering()
    reader()
    # 检测和传输替身只在独立进程生效，不影响语法树或临时库。失败必须传回 CI。
    subprocess.run(  # noqa: S603 — 同一检出的合成轨迹
        [sys.executable, "-m", "tests.semantics.private",
         "extended" if extended else "normal"],
        timeout=1200, check=True,
    )


if __name__ == "__main__":
    main()
