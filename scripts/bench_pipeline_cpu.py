# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""用合成页回放文档处理，不加载模型、不访问外部服务。用 python -m scripts.bench_pipeline_cpu 运行。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import statistics
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from docrestore.models import PageOCR
from docrestore.ocr.base import OCR_RESULT_FILENAME
from docrestore.output.renderer import ANCHORED_DOCUMENT_FILENAME, PageReferences
from docrestore.pipeline.config import DedupConfig, PipelineConfig
from docrestore.pipeline.pipeline import Pipeline
from docrestore.processing.dedup import IncrementalMerger
from tests.support.ocr_engine import FixtureOCREngine


def _text(first: int, length: int) -> str:
    return "\n".join(
        f"第 {i:06} 条观测记录，在规定环境中测量并保留原值 {i % 97} mm。"
        for i in range(first, first + length)
    )


def merge_only(count: int, lines: int, overlap: int) -> tuple[float, str]:
    """隔离归并开销，逐页检查确认的重叠行数和来源顺序。"""
    pages = [
        PageOCR(Path(f"page-{i:06}.jpg"), (32, 32), _text(i * (lines - overlap), lines))
        for i in range(count)
    ]
    start = time.perf_counter()
    merger = IncrementalMerger(DedupConfig())
    for page in pages:
        merger.add_page(page)
    preview = merger.get_markdown()
    elapsed = time.perf_counter() - start
    content = [line for line in preview.splitlines() if line and not line.startswith("<!--")]
    if (content != _text(0, count * (lines - overlap) + overlap).splitlines()
            or any(p.source_overlap_before != overlap for p in pages[1:])):
        raise RuntimeError("页间重叠或正文与合成来源不一致")
    return elapsed, hashlib.sha256(preview.encode()).hexdigest()


def private_ranges(count: int, lines: int, case: str) -> tuple[float, str]:
    """回放私密请求的逐页范围登记，只累计核对范围的用时，不发起模型请求。"""
    refs = PageReferences(private=True)
    merger = IncrementalMerger(DedupConfig())
    elapsed = 0.0
    proof = hashlib.sha256()
    for i in range(count):
        path = Path(f"input-{i:06}.jpg")
        name = refs.page_key(path.name)
        body = _text(i * lines, lines)
        if case == "comments":
            body = "\n".join(f"<!-- {line} -->" for line in body.splitlines())
        elif case == "duplicate":
            body += f"\n<!--page:\t{name}-->"
        elif case == "mention":
            body += f"\n示例中提及下一页的名称 page-{i + 2:06}.img。"
        page = PageOCR(path, (32, 32), body)
        _, directory = refs.register(page)
        start = len(merger.get_markdown())
        merger.add_page(page, page_name=name, ocr_dirname=directory)
        text = merger.get_markdown()
        before = time.perf_counter()
        ranges = refs.request_ranges(text, start)
        elapsed += time.perf_counter() - before
        marker = f"<!-- page: {name} -->"
        pos = text.index(marker, start)
        expected = () if case == "duplicate" else ((pos, pos + len(marker)),)
        if ranges != expected:
            raise RuntimeError("页标核对结果与已登记的合成页不符")
        proof.update(json.dumps(ranges).encode())
    proof.update(merger.get_markdown().encode())
    return elapsed, proof.hexdigest()


async def run_once(
    count: int, lines: int, overlap: int, cpu: list[float], sync: list[float],
) -> tuple[float, str]:
    """输入准备、模型初始化及结果审计都在计时之外。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        source, output = root / "input", root / "output"
        source.mkdir()
        for index in range(count):
            stem = f"page-{index:06}"
            Image.new("RGB", (32, 32), "white").save(source / f"{stem}.jpg")
            folder = output / f"{stem}_OCR"
            folder.mkdir(parents=True)
            text = _text(index * (lines - overlap), lines)
            (folder / OCR_RESULT_FILENAME).write_text(text, encoding="utf-8")
        config = PipelineConfig()
        config.ocr.enable_content_crop = False
        pipeline = Pipeline(config)
        pipeline.set_ocr_engine(FixtureOCREngine())
        real_sync = os.fsync
        sync_times: list[float] = []

        def fsync(fd: int) -> None:
            before = time.perf_counter()
            real_sync(fd)
            sync_times.append(time.perf_counter() - before)

        try:
            await pipeline.initialize()
            with (
                patch("docrestore.pipeline.canvas_ocr.prepare_canvas", return_value=None),
                patch.object(os, "fsync", fsync),
            ):
                started_cpu = time.process_time()
                start = time.perf_counter()
                result = await pipeline.process_many(source, output)
                elapsed = time.perf_counter() - start
                cpu.append(round((time.process_time() - started_cpu) * 1000, 2))
                sync.append(round(sum(sync_times) * 1000, 2))
        finally:
            await pipeline.shutdown()
        actual = result.output_path.read_text(encoding="utf-8")
        expected = _text(0, count * (lines - overlap) + overlap)
        preview = (output / ANCHORED_DOCUMENT_FILENAME).read_text(encoding="utf-8")
        markers = [line for line in preview.splitlines() if line.startswith("<!-- page:")]
        if (result.error or result.markdown != preview
                or markers != [f"<!-- page: page-{i:06}.jpg -->" for i in range(count)]
                or [line for line in actual.splitlines() if line] != expected.splitlines()):
            raise RuntimeError("成稿与合成来源不一致")
        return elapsed, hashlib.sha256((actual + "\0" + preview).encode()).hexdigest()


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pages", type=int, nargs="+", default=[40, 80])
    parser.add_argument("--lines", type=int, default=32)
    parser.add_argument("--overlap", type=int, default=0)
    parser.add_argument("--repeat", type=int, default=3)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--merge-only", action="store_true")
    group.add_argument(
        "--private-ranges", choices=["plain", "comments", "duplicate", "mention"],
    )
    args = parser.parse_args()
    if (min(args.pages) < 1 or args.repeat < 1 or not 0 <= args.overlap < args.lines
            or args.overlap == 1):
        parser.error("页数、行数和重复数须为正，重叠行数为零或至少二且小于每页行数")
    if args.private_ranges and args.overlap:
        parser.error("逐页范围对照使用无重叠的合成来源")
    for count in args.pages:
        cpu: list[float] = []
        sync: list[float] = []
        samples = []
        for _ in range(args.repeat):
            if args.merge_only:
                sample = merge_only(count, args.lines, args.overlap)
            elif args.private_ranges:
                sample = private_ranges(count, args.lines, args.private_ranges)
            else:
                sample = await run_once(count, args.lines, args.overlap, cpu, sync)
            samples.append(sample)
        times = [round(seconds * 1000, 2) for seconds, _ in samples]
        if len({digest for _, digest in samples}) != 1:
            raise RuntimeError("相同输入多轮成稿不一致")
        print(json.dumps({
            "pages": count, "lines": args.lines, "overlap": args.overlap,
            "merge_only": args.merge_only,
            "private_ranges": args.private_ranges,
            "cpu_ms": cpu, "fsync_ms": sync,
            "ms": times, "median_ms": statistics.median(times), "sha256": samples[0][1],
        }), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
