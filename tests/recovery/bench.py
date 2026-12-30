# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""真实函数的固定回复对照。观测运行与计时运行分开。"""

from __future__ import annotations

import inspect
import json
import math
import statistics
import time
import tracemalloc
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from typing import ParamSpec, TypedDict, TypeVar
from unittest.mock import AsyncMock, patch

from markdown_it import MarkdownIt

from docrestore.llm.cache import LLMCache
from docrestore.models import MergedDocument, RefinedResult
from docrestore.output.exporters.json_exporter import build_document_json
from docrestore.pipeline.config import LLMConfig, PipelineConfig
from docrestore.pipeline.pipeline import Pipeline
from docrestore.processing import code_file_grouping as grouping

from .samples import changes, columns, digest, images, manuscript

_P = ParamSpec("_P")
_T = TypeVar("_T")


@contextmanager
def counts() -> Iterator[dict[str, int]]:
    calls = {"parse": 0, "inline": 0, "distance": 0}

    def counted(fn: Callable[_P, _T], name: str) -> Callable[_P, _T]:
        def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _T:
            calls[name] += 1
            return fn(*args, **kwargs)
        return wrapper

    with (
        patch.object(MarkdownIt, "parse", counted(MarkdownIt.parse, "parse")),
        patch.object(
            MarkdownIt, "parseInline", counted(MarkdownIt.parseInline, "inline"),
        ),
        patch.object(grouping, "_edit_distance_within",
                     counted(grouping._edit_distance_within, "distance")),
    ):
        yield calls


def summary(values: list[float]) -> dict[str, object]:
    ordered = sorted(values)
    median = statistics.median(ordered)
    tail = ordered[math.ceil(len(ordered) * 0.95) - 1]
    return {
        "samples_ms": values, "p50_ms": median, "p95_ms": tail,
        "noisy": tail > median * 1.5,
    }


async def measure(
    name: str, action: Callable[[], Awaitable[_T]], check: Callable[[_T], str],
    repeats: int,
) -> dict[str, object]:
    identity = check(await action())
    samples = []
    for _ in range(repeats):
        before = time.perf_counter_ns()
        output = await action()
        samples.append(round((time.perf_counter_ns() - before) / 1e6, 3))
        assert check(output) == identity
    with counts() as calls:
        observed = await action()
    assert check(observed) == identity
    # 归组的二次循环在逐分配跟踪下过慢，仅导出与精修另采 Python 分配峰值。
    peak = None
    if not name.startswith("group"):
        tracemalloc.start()
        try:
            measured = await action()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert check(measured) == identity
    return {
        "name": name, **summary(samples), **calls,
        "peak_bytes": peak, "digest": identity,
    }


class _Options(TypedDict, total=False):
    page_names: list[str] | None


class Refinement:
    def __init__(self, folder: Path) -> None:
        self.config = LLMConfig(
            model="fixture", enable_final_refine=True, final_refine_chunks=1,
        )
        self.pipeline = Pipeline(PipelineConfig(llm=self.config, debug=False))
        self.root = folder
        self.cache = LLMCache(folder / "cache", enabled=False)
        self.model = AsyncMock()
        self.model.final_refine = AsyncMock()
        sig = inspect.signature(self.pipeline._final_refine)
        self.names = "page_names" in sig.parameters

    async def apply(
        self, source: str, reply: str, names: list[str] | None = None,
    ) -> str:
        self.model.final_refine.return_value = RefinedResult(markdown=reply)
        self.model.final_refine.reset_mock()
        doc = MergedDocument(markdown=source, images=[], gaps=[])
        options: _Options = {"page_names": names} if self.names else {}
        result, truncated = await self.pipeline._final_refine(
            self.model, doc, self.root, lambda *a, **kw: None, self.cache, self.config,
            **options,
        )
        self.model.final_refine.assert_awaited_once()
        assert not truncated
        assert self.model.final_refine.await_args.args[0] == source
        return result.markdown


async def compare(directory: Path) -> dict[str, str]:
    run = Refinement(directory)
    try:
        return {
            case.name: case.classify(await run.apply(case.source, case.reply))
            for case in changes()
        }
    finally:
        await run.pipeline.shutdown()


async def refine(directory: Path, repeats: int) -> dict[str, object]:
    run = Refinement(directory)
    source = manuscript()
    names = [f"frame-{i:03}.jpg" for i in range(1, 81)]
    reply = source.replace("保留约", "**保留约**")

    async def call() -> str:
        return await run.apply(source, reply, names)

    def check(actual: str) -> str:
        assert reply != source
        assert actual == reply, "合法精修未交付"
        return digest(actual)

    try:
        return await measure("refine", call, check, repeats)
    finally:
        await run.pipeline.shutdown()


async def export(directory: Path, repeats: int) -> dict[str, object]:
    preview = manuscript()
    (directory / ".document.anchored.md").write_text(preview, encoding="utf-8")
    # 对照稿从生成器已知的独立页标构成，不调用被测的去页标逻辑。
    source = "\n".join(
        s for s in preview.splitlines() if not s.startswith("<!-- page:")
    ).strip("\n") + "\n"
    path = directory / "document.md"
    path.write_text(source, encoding="utf-8")
    folder = images(directory, 80)

    async def call() -> dict[str, object]:
        return build_document_json(path, folder)

    def check(payload: dict[str, object]) -> str:
        document = payload["document"]
        assert isinstance(document, dict)
        assert document["markdown"] == source
        blocks = document["blocks"]
        assert len(blocks) == 80 * 3
        for i in range(80):
            section = blocks[3 * i:3 * i + 3]
            assert [b["type"] for b in section] == ["heading", "paragraph", "image"]
            assert section[0]["text"] == f"第 {i + 1} 节"
            page = f"frame-{i + 1:03}.jpg"
            assert all(b["geometry"]["page"] == page for b in section)
            assert section[2]["images"] == [
                {"path": f"images/item-{i + 1}.png", "alt": f"示意图 {i + 1}"},
            ]
        files = payload["assets"]
        assert isinstance(files, list)
        names = [f"images/item-{i}.png" for i in range(1, 81)]
        assert [f["path"] for f in files] == names
        assert all(f["exists"] for f in files)
        return digest(json.dumps(payload, ensure_ascii=False, sort_keys=True))

    return await measure("json", call, check, repeats)


async def group(count: int, repeats: int) -> dict[str, object]:
    pages = columns(count)
    expected = {c.meta.path: (c.page_stem, c.column.code_text) for c in pages}

    async def call() -> list[grouping.SourceFile]:
        return grouping.group_into_files(pages)

    def check(files: list[grouping.SourceFile]) -> str:
        assert len(files) == len(expected) == count
        assert all(len(f.pages) == 1 for f in files)
        found = {f.path: (f.pages[0].page_stem, f.merged_text) for f in files}
        assert found == expected
        return digest(json.dumps([(f.path, f.flags, f.merged_text) for f in files]))

    return await measure(f"group-{count}", call, check, repeats)


def environment() -> dict[str, object]:
    packages = ("pydantic", "markdown-it-py", "pillow")
    return {
        "libraries": {name: version(name) for name in packages},
        "input": digest(manuscript()),
    }
