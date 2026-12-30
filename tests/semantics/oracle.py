# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""独立的前端语法树通过本地管道返回预期。异常、缺依赖和超时均阻断验收。"""

from __future__ import annotations

import json
import select
import shutil
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel, ConfigDict

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"


class Image(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    visible: bool
    path: str
    alt: str


class Expected(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str
    links: list[str]
    images: list[Image]
    cells: list[str]
    html: str
    ranges: list[tuple[int, int]]


Oracle = Callable[[str, str | None], Expected]


def node() -> str:
    path = shutil.which("node")
    if not path:
        raise FileNotFoundError("文档语义对照需要 Node 22 和前端锁定依赖")
    return path


@contextmanager
def independent_parser() -> Iterator[Oracle]:
    with subprocess.Popen(  # noqa: S603 — 只启动本仓固定测试入口
        [node(), "--experimental-strip-types", "tests/semantics/oracle.ts"],
        cwd=FRONTEND, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        text=True, encoding="utf-8",
    ) as process:
        writer, reader = process.stdin, process.stdout
        assert writer is not None
        assert reader is not None

        def inspect(source: str, fragment: str | None) -> Expected:
            request = {"source": source}
            if fragment is not None:
                assert source.startswith(fragment)
                request["fragment"] = fragment
            writer.write(json.dumps(request) + "\n")
            writer.flush()
            if not select.select([reader], [], [], 30)[0]:
                raise TimeoutError("独立语法解析超时")
            line = reader.readline()
            if not line:
                raise RuntimeError("独立语法解析异常退出")
            return Expected.model_validate_json(line)

        try:
            yield inspect
            writer.close()
            if process.wait(timeout=10):
                raise RuntimeError("独立语法对照失败")
        finally:
            if process.poll() is None:
                process.kill()
