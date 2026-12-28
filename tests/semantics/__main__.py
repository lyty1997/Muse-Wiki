# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: Apache-2.0

"""常规 CI 运行固定预算。仅显式 --extended 增加生成次数。"""

import argparse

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
    budget = 512 if parser.parse_args().extended else 64
    with independent_parser() as oracle:
        history(oracle)
        properties(oracle, budget)
    ordering()
    reader()


if __name__ == "__main__":
    main()
