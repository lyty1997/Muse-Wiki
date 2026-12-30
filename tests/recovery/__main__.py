# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""执行 #285 合成对照。仅历史对照可使用 --observe 留下原始失败。"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path

from .bench import compare, environment, export, group, refine


async def main() -> None:
    if not __debug__:
        raise RuntimeError("基准要求开启断言以核验输出")
    parser = argparse.ArgumentParser(description=__doc__)
    available = ["changes", "refine", "json", "group"]
    parser.add_argument("cases", nargs="*", default=available)
    parser.add_argument("--repeats", type=int, default=9)
    parser.add_argument("--observe", action="store_true")
    args = parser.parse_args()
    if args.repeats < 1 or set(args.cases) - set(available):
        parser.error("需要正数轮次及已登记场景 changes、refine、json 或 group")
    print(json.dumps(environment()))
    failed = False
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        if "changes" in args.cases:
            results = await compare(root)
            print(json.dumps(results), flush=True)
            failed = any(v != "correct" for v in results.values())
        for name, fn in (("refine", refine), ("json", export)):
            if name in args.cases:
                print(json.dumps(await fn(root, args.repeats)), flush=True)
        if "group" in args.cases:
            for count in (40, 80, 160):
                print(json.dumps(await group(count, args.repeats)), flush=True)
    if failed and not args.observe:
        raise SystemExit("精修对照不符")


if __name__ == "__main__":
    asyncio.run(main())
