# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""合成三页输入，替换画布、审计与模型，核对最终介质、附件与删除重放。"""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
from httpx import AsyncClient
from PIL import Image
import pytest

from docrestore.api import routes
from docrestore.library.contracts import Principal, digest, new_id
from docrestore.library.delivery import TaskInput
from docrestore.library.restore import restore
from docrestore.library.store import Store
from docrestore.models import PageOCR, RefineContext, RefinedResult, Region
from docrestore.output.exporters.base import export_to_cache
from docrestore.output.exporters.pptx import PptxExporter
from docrestore.persistence.database import TaskDatabase
from docrestore.pipeline.task_manager import TaskManager, TaskStatus
from tests.pipeline.test_pdf_ingest import _build_pipeline
from tests.pipeline.test_pii_early_window import _RecordingRefiner, _as_refiner
from tests.support.pdf_fixtures import make_pdf

from .admit_support import Json, admit, read, url
from .conftest import make_app, make_desk
from .local_ocr_acceptance import SAMPLES, Sample, check_revision
from .mixed_support import (
    PASSAGES, Passage, check_append, check_mixed_preview, check_mixed_reading,
    check_refinement,
)
from .restore_support import lose_primary, medium
from .stage_support import assert_unadmitted, prepare
from .task_support import fixture_task
from .test_chunks import build, verify


_HIDDEN_IMAGE = "<span hidden>![图例][y]</span>"
_PAIR = "![图例][x] " + _HIDDEN_IMAGE
_RAW_IMAGE = '<img alt="图例" src="images/0.png">'
_NEXT_ITEM = "<li>可见😀尾"


class _BrokenRefiner(_RecordingRefiner):
    def __init__(self, passage: Passage | None) -> None:
        super().__init__()
        self.passage = passage

    async def refine(self, text: str, context: RefineContext) -> RefinedResult:
        reply = await super().refine(text, context)
        if self.passage:
            # 只改图注的转义或决定隐藏边界的标点，图片和目标均留在原位。
            reply.markdown = text.replace(*self.passage.change)
            return reply
        reply.markdown = reply.markdown.replace(
            _PAIR, "<span hidden>![图例][x]</span> ![图例][y]",
        ).replace(_NEXT_ITEM, _NEXT_ITEM.replace("<li>", "<li hidden>"))
        return reply


def _paragraphs(boundary: str) -> tuple[str, str, str]:
    visible = "可见😀<span hidden>隐藏备注</span>尾 ![图例][x]"
    definition = "[x]: images/0.png"
    final = f"{definition}\n\n末页"
    if boundary == "implicit":
        # 两页各自有同名文件。第二页的列表项结束上一页隐藏项，精修不能让两图都消失。
        return (
            f"<ul><li hidden>隐藏备注{_RAW_IMAGE}",
            f"{_NEXT_ITEM}{_RAW_IMAGE}</li></ul>\n\n示例 {definition}", final,
        )
    if boundary == "visibility" or boundary in PASSAGES:
        return (
            PASSAGES[boundary].markdown if boundary in PASSAGES
            else visible + " " + _HIDDEN_IMAGE,
            f"[y]: images/0.png\n\n次页\n\n示例 {definition}", final,
        )
    if boundary == "spacing":
        return visible, f"次页\n\n\n\n示例 {definition}", final
    button = "复制代码\n" if boundary == "button" else ""
    return visible + "\n\n~~~md", definition, f"~~~\n{button}\n{final}"


async def _check(
    desk: AsyncClient, store: Store, owner: Principal, saved: Json, crop: bytes,
    mixed: tuple[bytes, Passage] | None = None,
) -> None:
    manifest = build(store, owner, saved)
    await verify(desk, saved, manifest)
    body = "".join(chunk.text for chunk in manifest.chunks)
    assert "可见😀" in body
    assert "隐藏备注" not in body
    assert "[x]: images/0.png" in body  # 围栏或行中示例必须保留
    if mixed is not None:
        await check_mixed_reading(desk, saved, manifest, crop, *mixed)
        return
    image, = manifest.figures
    assert image.caption == "图例"
    attachment = await desk.get(
        f"{url(saved)}/assets/{image.attachment}", params={"role": "attachment"},
    )
    assert attachment.status_code == 200
    assert attachment.content == crop


@pytest.mark.usefixtures("stub_canvas_stages")
@pytest.mark.parametrize("pdf", [True, False])
@pytest.mark.parametrize("boundary", [
    "fence", "spacing", "button", "visibility", "implicit", *PASSAGES,
])
async def test_physical_page_to_revision(
    tmp_path: Path, desk: AsyncClient, store: Store, owner: Principal,
    library_app: FastAPI, pdf: bool, boundary: str,
) -> None:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    fx = fixture_task(tmp_path)
    root = tmp_path / "inputs"
    root.mkdir()
    output = fx.sample.result.parent.parent / "merged"
    names = ["a.png", "b.png", "c.png"]
    if pdf:
        make_pdf(root / "book.pdf", ["one", "two", "three"])
        names = [f"book_page_{i:04}.png" for i in range(1, 4)]
    crops = []
    for index, name in enumerate(names):
        color = (40 * index, 80 if pdf else 20, 180)
        with io.BytesIO() as pixels:
            Image.new("RGB", (16, 16), color).save(pixels, "PNG")
            crops.append(pixels.getvalue())
        if not pdf:
            Image.new("RGB", (64, 64), color).save(root / name)
    texts = _paragraphs(boundary)

    async def ocr(path: Path, work: Path) -> PageOCR:
        index = names.index(path.name)
        target = work / f"{path.stem}_OCR"
        crop = target / "images/0.png"
        crop.parent.mkdir(parents=True, exist_ok=True)
        crop.write_bytes(crops[index])
        return PageOCR(
            path, (64, 64), texts[index], output_dir=target,
            regions=[Region((0, 0, 16, 16), "image", crop)],
            ocr_input_sha256=digest(path.read_bytes()),
        )

    pipeline = _build_pipeline()
    engine = MagicMock()
    engine.ocr = AsyncMock(side_effect=ocr)
    pipeline.set_ocr_engine(engine)
    passage = PASSAGES.get(boundary)
    mutation = passage.change[0] if passage else {
        "implicit": _NEXT_ITEM, "visibility": _PAIR,
    }.get(boundary)
    refiner = _BrokenRefiner(passage) if mutation else _RecordingRefiner()
    pipeline.set_refiner(_as_refiner(refiner))
    db = TaskDatabase(str(tmp_path / "tasks.sqlite"))
    await db.initialize()
    manager = TaskManager(pipeline, db=db, storage=fx.manager.storage)
    library_app.state.task_manager = manager
    try:
        task = manager.create_task(str(root), str(output))
        await manager.run_task(task.task_id)
        assert task.status is TaskStatus.COMPLETED, task.error
        assert refiner.refine_inputs
        if mutation:
            assert any(mutation in text for text in refiner.refine_inputs)
            codes = {w.code for w in task.results[0].warnings}
            assert "pii_record_preservation_fallback" in codes
        md, slides = output / "document.md", output / "presentation.pptx"
        assert "复制代码" not in md.read_text("utf-8")
        if passage:
            check_refinement(md.read_text("utf-8"), passage)
        export_to_cache(PptxExporter(), md, output / "images", slides)
        embedded = [
            s.image.blob for p in Presentation(str(slides)).slides
            for s in p.shapes if s.shape_type == MSO_SHAPE_TYPE.PICTURE
        ]
        expected = [crops[1], crops[2]] if passage else {
            "visibility": [crops[2], crops[1]], "implicit": crops[:2],
        }.get(boundary, [crops[2]])
        visible = crops[1] if boundary == "implicit" else crops[2]
        assert embedded == expected
        request = TaskInput(kind="task_result", task_id=task.task_id, result_index=0)
        stage = await prepare(desk, request.model_dump())
        assert_unadmitted(store)
        original = (md.read_bytes(), passage) if passage else None
        await _check_preview(desk, stage, boundary, visible, original)
        first = await admit(desk, store, stage)
        await _check(desk, store, owner, first, visible, original)
        updated = md.read_text("utf-8") + "\n修订补记\n"
        assert await manager.update_result_markdown(task.task_id, 0, updated) is None
        edit = await prepare(desk, request.model_dump())
        revised = (updated.encode(), passage) if passage else None
        await _check_preview(desk, edit, boundary, visible, revised)
        second = await admit(desk, store, edit, first)
        await check_append(desk, first, second)
        assert "修订补记" not in str((await read(desk, first))["blocks"])
        assert "修订补记" in str((await read(desk, second))["blocks"])
        await _check(desk, store, owner, second, visible, revised)
        other = await admit(desk, store, await prepare(desk, request.model_dump()))
        assert other["source_id"] != second["source_id"]
        media = medium(store, owner, tmp_path)
        deleted = await desk.delete(
            "sources/" + second["source_id"],
            params={"expected_revision_id": second["revision_id"]},
            headers={"Idempotency-Key": new_id()},
        )
        assert deleted.status_code == 200
    finally:
        await db.close()
    lose_primary(store, tmp_path)
    restore(store.settings, media, publish=True)
    recovered = Store(store.settings)
    await recovered.start()
    try:
        async with make_desk(make_app(recovered, owner)) as client:
            for old in (first, second):
                assert (await client.get(url(old) + "/blocks")).status_code == 404
            await _check(client, recovered, owner, other, visible, revised)
    finally:
        recovered.close()


async def _check_preview(
    desk: AsyncClient, stage: Json, boundary: str, visible: bytes,
    mixed: tuple[bytes, Passage] | None,
) -> None:
    if mixed is not None:
        await check_mixed_preview(desk, stage, visible, *mixed)
        return
    unit, = stage["units"]
    raw = unit["text"].encode()
    node, = unit["image_alts"]
    use = raw[node["start"]:node["end"]].decode()
    if boundary == "implicit":
        assert use.startswith('<img alt="图例"')
        assert raw[:node["start"]].endswith(_NEXT_ITEM.encode())
    else:
        assert use == "![图例][x]"
    assert node["alt"] == "图例"
    hidden = [raw[r["start"]:r["end"]].decode() for r in unit["hidden_ranges"]]
    if boundary == "implicit":
        assert hidden[0] == unit["text"].split("<ul>")[1].split(_NEXT_ITEM)[0]
    else:
        assert hidden[0] == "<span hidden>隐藏备注</span>"
    if boundary == "visibility":
        assert len(hidden) == 4
        assert hidden[1] == _HIDDEN_IMAGE
        assert hidden[2].startswith("[y]: images/")
    else:
        assert len(hidden) == 2
    assert hidden[-1].startswith("[x]: images/")
    preview = await desk.get(
        f"staged-documents/{stage['stage_id']}/assets/{node['asset_id']}",
    )
    assert preview.status_code == 200
    assert preview.content == visible


@pytest.mark.usefixtures("stub_canvas_stages")
@pytest.mark.parametrize(("case", "passage"), [
    pytest.param(
        sample, PASSAGES[variant], id=key if variant == "mixed" else f"{key}-{variant}",
    )
    for key, sample in SAMPLES.items()
    for variant in ("mixed", "guarded" if sample.pdf else "encoded")
])
async def test_manual_crop_after_recognition(
    tmp_path: Path, desk: AsyncClient, store: Store, owner: Principal,
    library_app: FastAPI, case: Sample, passage: Passage,
) -> None:
    """普通门禁模拟表格识别，真实源页、裁图发布、读数及两版导出与模型专项共用。"""
    root = tmp_path / "inputs"
    crop = case.write(root)
    rows = "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in case.grid)
    body = (f"# {case.title} Sample Report\n\nReadings for batch {case.batch}"
            f"\n\n<table>{rows}</table>")

    async def ocr(path: Path, work: Path) -> PageOCR:
        return PageOCR(
            path, (1200, 900), body, output_dir=work / f"{path.stem}_OCR",
            ocr_input_sha256=digest(path.read_bytes()),
        )

    pipeline = _build_pipeline()
    engine = MagicMock()
    engine.ocr = AsyncMock(side_effect=ocr)
    pipeline.set_ocr_engine(engine)
    fx = fixture_task(tmp_path)
    manager = TaskManager(pipeline, storage=fx.manager.storage)
    library_app.state.task_manager = manager
    library_app.include_router(routes.router, prefix="/api/v1")
    try:
        output = fx.sample.result.parent.parent / "book"
        task = manager.create_task(str(root), str(output))
        await manager.run_task(task.task_id)
        assert_unadmitted(store)
        await check_revision(task, case, desk, store, owner, manager, crop, passage)
    finally:
        await manager.shutdown()
