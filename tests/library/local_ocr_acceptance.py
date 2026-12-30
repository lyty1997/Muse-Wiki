# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""显式执行本地模型验收。只用合成像素，缺权重、引擎或依赖时直接失败。"""

from __future__ import annotations

import asyncio
import os
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from PIL import Image, ImageDraw, ImageFont

from docrestore.api import routes
from docrestore.library.contracts import Principal, digest
from docrestore.library.delivery import TaskInput
from docrestore.library.store import Store
from docrestore.models import PageOCR
from docrestore.ocr.paddle_ocr import PaddleOCREngine
from docrestore.output.exporters.base import export_to_cache
from docrestore.output.exporters.html_table import parse_tables
from docrestore.output.exporters.pptx import PptxExporter
from docrestore.output.exporters.xlsx import XlsxExporter
from docrestore.output.renderer import published_images
from docrestore.pipeline.config import LLMConfig, OCRConfig, PIIConfig, PipelineConfig
from docrestore.pipeline.pipeline import Pipeline, _preserves_document
from docrestore.pipeline.scheduler import PipelineScheduler
from docrestore.pipeline.task_manager import Task, TaskManager, TaskStatus
from docrestore.storage.base import StorageArea
from docrestore.storage.local import LocalFileSystemStorage

from .admit_support import admit, read
from .mixed_support import (
    CELL, PASSAGES, Passage, check_append, check_mixed_preview, check_mixed_reading,
    check_refinement,
)
from .stage_support import assert_unadmitted, prepare
from .test_chunks import build, verify


@dataclass(frozen=True)
class Sample:
    title: str
    batch: int
    copper: float
    iron: float
    pdf: bool

    @property
    def grid(self) -> list[tuple[str, str]]:
        return [
            ("Item", "Value"), ("Copper", str(self.copper)), ("Iron", str(self.iron)),
        ]

    def write(self, folder: Path) -> bytes:
        import cv2
        import numpy as np
        import pypdfium2 as pdfium

        folder.mkdir()
        Image.init()
        # PDF 只有一个位图，无可提取的文本层。
        with Image.new("RGB", (1200, 900), "white") as page:
            draw = ImageDraw.Draw(page)
            font = ImageFont.truetype("DejaVuSans.ttf", 44)
            draw.text((80, 80), self.title + " Sample Report", font=font, fill="black")
            draw.text((80, 220), f"Readings for batch {self.batch}",
                      font=font, fill="black")
            for y in (370, 490, 610, 730):
                draw.line((90, y, 1100, y), fill="black", width=3)
            for x in (90, 570, 1100):
                draw.line((x, 370, x, 730), fill="black", width=3)
            for j, row in enumerate(self.grid):
                for i, value in enumerate(row):
                    draw.text((136 + 480 * i, 400 + 120 * j), value,
                              font=font, fill="black")
            if self.pdf:
                # 灰度字形最多 256 色。使用无损索引色，避免 JPEG 改写数值笔画。
                with page.convert("P", palette=Image.Palette.ADAPTIVE) as indexed:
                    indexed.save(folder / "page.pdf", resolution=200)
                with closing(pdfium.PdfDocument(str(folder / "page.pdf"))) as pdf:
                    assert len(pdf) == 1
                    with closing(pdf[0]) as p, closing(p.get_textpage()) as text:
                        assert text.count_chars() == 0
            else:
                page.save(folder / "page.png")
            # 从原画布单独截取第一行数据作为字节对照，交付文件必须经任务接口裁图。
            with page.crop((90, 490, 1100, 610)) as crop:
                ok, data = cv2.imencode(".jpg", np.asarray(crop)[:, :, ::-1])
                assert ok
                return data.tobytes()


SAMPLES = {"A": Sample("Alpha", 3571, 112.8, 94.6, False),
           "B": Sample("Bravo", 6892, 365.2, 82.5, True)}


class _ObservedOCR(PaddleOCREngine):
    """记录真实 worker 回执。调度器必须串行使用同一引擎。"""

    def __init__(self, config: OCRConfig) -> None:
        super().__init__(config)
        self.results: list[PageOCR] = []
        self.busy = False

    async def ocr(self, image_path: Path, output_dir: Path) -> PageOCR:
        assert not self.busy
        self.busy = True
        try:
            result = await super().ocr(image_path, output_dir)
            assert result.ocr_input_sha256 == digest(image_path.read_bytes())
            self.results.append(result)
            return result
        finally:
            self.busy = False


def _artifacts(folder: Path, sample: Sample, crop: bytes = b"") -> None:
    import openpyxl
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    md = folder / "document.md"
    slides, book = folder / "slides.pptx", folder / "table.xlsx"
    export_to_cache(PptxExporter(), md, folder / "images", slides)
    export_to_cache(XlsxExporter(), md, folder / "images", book)
    shapes = [shape for slide in Presentation(str(slides)).slides
              for shape in slide.shapes]
    table, = [shape.table for shape in shapes if shape.has_table]
    embedded = [shape.image.blob for shape in shapes
                if shape.shape_type == MSO_SHAPE_TYPE.PICTURE]
    assert embedded == ([crop, crop] if crop else [])
    grid = sample.grid
    if crop:
        grid[1] = ("隐藏", f"读数😀 `</td>` {sample.copper}")
    assert [tuple(c.text for c in r.cells) for r in table.rows] == grid
    wb = openpyxl.load_workbook(book, data_only=True)
    try:
        assert list(wb["Table 1"].values) == [
            grid[0], grid[1] if crop else ("Copper", sample.copper),
            ("Iron", sample.iron),
        ]
    finally:
        wb.close()


async def _manual(
    task: Task, desk: AsyncClient, manager: TaskManager, expected: bytes,
) -> str:
    """沿工作台手动裁图路径核对真实页、交付归属和清单登记。"""
    result, = task.results
    folder = result.output_path.parent
    before = published_images(folder, folder)
    assert before is not None
    base = f"tasks/{task.task_id}"
    with patch.object(routes, "_get_manager", return_value=manager):
        sources = await desk.get(f"{base}/source-images")
        assert sources.status_code == 200
        name, = sources.json()["images"]
        response = await desk.post(f"{base}/crop-figure", json={
            "source_filename": name, "doc_dir": result.doc_dir,
            "box": {"x0": 90, "y0": 490, "x1": 1100, "y1": 610},
        })
    assert response.status_code == 200
    asset: str = response.json()["asset_path"]
    assert asset not in before
    assert published_images(folder, folder) == before | {asset}
    assert (folder / asset).read_bytes() == expected
    return asset


async def check_revision(
    task: Task, case: Sample, desk: AsyncClient, store: Store, owner: Principal,
    manager: TaskManager, crop: bytes, passage: Passage,
) -> str:
    assert task.status is TaskStatus.COMPLETED, task.error
    result, = task.results
    assert result.output_path
    _artifacts(result.output_path.parent, case)
    req = TaskInput(kind="task_result", task_id=task.task_id, result_index=0)
    preview = await prepare(desk, req.model_dump())
    unit, = preview["units"]
    body = unit["text"]
    assert body.encode() == result.output_path.read_bytes()
    assert passage.markdown not in body
    saved = await admit(desk, store, preview)
    page = await read(desk, saved)
    manifest = build(store, owner, saved)
    await verify(desk, saved, manifest)
    fixed = "\n".join(b["text"] for b in page["blocks"])
    indexed = "\n".join(c.text for c in manifest.chunks)
    for text in (body, fixed, indexed):
        assert str(case.batch) in text
        assert case.title in text
        assert all(str(v.batch) not in text for v in SAMPLES.values() if v != case)
        assert [x for row in case.grid for x in row if x not in text] == []
    # 仅对已识别稿的副本构造错误精修，原件与实际交付不变。
    changed = body.replace(str(case.copper), str(case.iron))
    assert not _preserves_document(body, changed, None, protected=False)
    # 显式修订真实识别稿。保留上一轮的格值与显隐换位反例。
    table, = parse_tables(body)
    value = table[1][1][0]
    cell = f"<td>读数😀\n\n`</td>` {value}\n\n"
    row = CELL + cell
    parts = body.split("<tr>")
    assert len(parts) == 4
    parts[2] = row + "</tr>"
    asset = await _manual(task, desk, manager, crop)
    edited = "<tr>".join(parts) + (
        f"\n\n{passage.markdown}\n\n[y]: {asset}\n\n[x]: {asset}"
    )
    check_refinement(edited, passage)
    wrong = edited.replace(row, cell + CELL)
    for protected in (True, False):
        assert not _preserves_document(edited, wrong, None, protected=protected)
    assert await manager.update_result_markdown(task.task_id, 0, edited) is None
    _artifacts(result.output_path.parent, case, crop)
    new = await prepare(desk, req.model_dump())
    await check_mixed_preview(desk, new, crop, edited.encode(), passage)
    second = await admit(desk, store, new, saved)
    await check_append(desk, saved, second)
    revised = build(store, owner, second)
    await verify(desk, second, revised)
    await check_mixed_reading(desk, second, revised, crop, edited.encode(), passage)
    text = "\n".join(c.text for c in revised.chunks)
    assert "隐藏" not in text
    assert "读数😀" in text
    assert text.count(str(case.copper)) == 1
    assert str(case.iron) in text
    assert (await read(desk, saved))["blocks"] == page["blocks"]
    print("原稿与修订", case.title, digest(indexed.encode()), digest(text.encode()),
          "附图", digest(crop))
    return digest((indexed + "\0" + text).encode())


@pytest.mark.parametrize("order", ["A", "B", "A-B", "B-A", "A-B-A", "A+B", "B+A"])
async def test_local_ocr(
    order: str, tmp_path: Path, library_app: FastAPI, desk: AsyncClient,
    owner: Principal, store: Store,
) -> None:
    config = OCRConfig(
        paddle_python=os.environ["DR_LOCAL_PADDLE"], paddle_pipeline="vl",
        paddle_ocr_timeout=int(os.environ.get("DR_LOCAL_OCR_TIMEOUT", "300")),
        gpu_id="0", enable_column_filter=False,
        enable_content_crop=False,
    )
    pipeline = Pipeline(PipelineConfig(
        ocr=config, llm=LLMConfig(model="", enable_refine=False),
        pii=PIIConfig(enable=False),
    ))
    engine = _ObservedOCR(config)
    pipeline.set_ocr_engine(engine)
    storage = LocalFileSystemStorage({
        StorageArea.OUTPUTS: tmp_path / "outputs",
        StorageArea.UPLOADS: tmp_path / "uploads",
    })
    manager = TaskManager(pipeline, PipelineScheduler(), storage=storage)
    library_app.state.task_manager = manager
    library_app.include_router(routes.router, prefix="/api/v1")
    keys = order.replace("+", "").replace("-", "")
    tasks = []
    crops = []
    try:
        await pipeline.initialize()
        for i, key in enumerate(keys):
            folder = tmp_path / f"input{i}"
            crops.append(SAMPLES[key].write(folder))
            out = tmp_path / "outputs" / str(i)
            tasks.append(manager.create_task(str(folder), str(out)))
        if "+" in order:
            active = 0
            peak = 0

            async def run(item: Task) -> None:
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                try:
                    await manager.run_task(item.task_id)
                finally:
                    active -= 1

            async with asyncio.TaskGroup() as group:
                for task in tasks:
                    group.create_task(run(task))
            assert peak == 2
        else:
            for task in tasks:
                await manager.run_task(task.task_id)
        assert_unadmitted(store)
        for task in tasks:
            assert task.status is TaskStatus.COMPLETED, task.error
        assert len(engine.results) == len(keys)
        versions = engine.runtime_versions
        packages = ("paddleocr", "paddlex", "paddlepaddle")
        print("OCR", order, *(versions[k] for k in packages))
        for key in set(keys):
            batch = str(SAMPLES[key].batch)
            assert sum(batch in o.raw_text for o in engine.results) == keys.count(key)
        seen: dict[str, str] = {}
        for task, key, crop in reversed(list(zip(tasks, keys, crops, strict=True))):
            sample = SAMPLES[key]
            h = await check_revision(
                task, sample, desk, store, owner, manager, crop,
                PASSAGES["guarded" if sample.pdf else "encoded"],
            )
            assert seen.setdefault(key, h) == h
            print("C1", order, key, h)
    finally:
        await manager.shutdown()
        proc = engine._process  # noqa: SLF001
        await pipeline.shutdown()
    assert proc is not None
    assert proc.returncode == 0
    assert engine.managed_process_id is None
    print("EXIT", order, proc.returncode)
