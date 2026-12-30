# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""列出冻结样本与预算，或回读并复算一格实测；不在命令中启动任何服务。"""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from pydantic import ValidationError

from .inputs import expected_digest, sources
from .protocol import VERSION, Report, matrix, protocol_digest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--case", choices=list(matrix()))
    args = parser.parse_args()
    if args.report is None:
        data = {
            key: dict(
                asdict(cell), sources=sources(key), inputs=expected_digest(key),
                order=[cell.order(n) for n in range(1, 7)],
            )
            for key, cell in matrix().items()
            if args.case is None or key == args.case
        }
        print(json.dumps({"version": VERSION, "digest": protocol_digest(),
                          "matrix": data}, ensure_ascii=False, indent=2))
        return 0
    try:
        report = Report.model_validate_json(args.report.read_bytes())
        if args.case and report.case != args.case:
            raise ValueError("格号不符")
        verdict, reasons = report.judge()
    except (OSError, ValueError, ValidationError):
        # 不打印输入校验异常，避免回显不应进入报告的内容。
        print("FAIL 表格不可读或契约无效")
        return 1
    print(json.dumps({"case": report.case, "verdict": verdict, "reasons": reasons},
                     ensure_ascii=False))
    return {"PASS": 0, "FAIL": 1, "PENDING": 2}[verdict]


if __name__ == "__main__":
    raise SystemExit(main())
