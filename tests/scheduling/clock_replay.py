# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""自选实等，复用同一个双册夹具，保留原时钟和 60 秒超时。"""

import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from tests.pipeline.test_scheduler_baseline import TwoBooks


async def replay() -> None:
    if not __debug__:
        raise RuntimeError("需要启用独立断言")
    with pytest.MonkeyPatch.context() as patch, tempfile.TemporaryDirectory() as folder:
        books = TwoBooks(patch, Path(folder))
        for mode in ("cold", "warm"):
            start = asyncio.get_running_loop().time()
            log = await asyncio.wait_for(books.run(), 75)
            print(json.dumps({
                "mode": mode, "counts": log.counts,
                "times": {k: round(t - start, 4) for k, t in log.times.items()},
            }), flush=True)
            assert log.counts["ocrA"] == log.counts["ocrB"] == 2
            assert log.counts["sampleA"] == log.counts["requestA"]
            assert log.counts["sampleA"] == int(mode == "cold")
            assert log.counts["hitA"] == log.counts["hitB"] == int(mode == "warm")


if __name__ == "__main__":
    asyncio.run(replay())
