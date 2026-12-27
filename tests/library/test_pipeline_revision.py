# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: Apache-2.0

"""合成三页输入，替换画布、审计与模型，核对最终介质、附件与删除重放。"""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
from httpx import AsyncClient
from PIL import Image
import pytest

from docrestore.library.contracts import Principal, digest, new_id
from docrestore.library.delivery import TaskInput
from docrestore.library.restore import restore
from docrestore.library.store import Store
from docrestore.models import PageOCR, Region
from docrestore.output.exporters.base import export_to_cache
from docrestore.output.exporters.pptx import PptxExporter
from docrestore.persistence.database import TaskDatabase
from docrestore.pipeline.task_manager import TaskManager, TaskStatus
from tests.pipeline.test_pdf_ingest import _build_pipeline
from tests.pipeline.test_pii_early_window import _RecordingRefiner, _as_refiner
from tests.support.pdf_fixtures import make_pdf

from .admit_support import Json, admit, read, url
from .conftest import make_app, make_desk
from .restore_support import lose_primary, medium
from .stage_support import assert_unadmitted, prepare
from .task_support import fixture_task
from .test_chunks import build, verify


async def _check(
    desk: AsyncClient, store: Store, owner: Principal, saved: Json, crop: bytes,
) -> None:
    manifest = build(store, owner, saved)
    await verify(desk, saved, manifest)
    body = "".join(chunk.text for chunk in manifest.chunks)
    assert "可见😀" in body
    assert "隐藏备注" not in body
    assert "[x]: images/0.png" in body  # 围栏或行中示例必须保留
    image, = manifest.figures
    assert image.caption == "图例"
    attachment = await desk.get(
        f"{url(saved)}/assets/{image.attachment}", params={"role": "attachment"},
    )
    assert attachment.status_code == 200
    assert attachment.content == crop


@pytest.mark.usefixtures("stub_canvas_stages")
@pytest.mark.parametrize("pdf", [True, False])
@pytest.mark.parametrize("boundary", ["fence", "spacing", "button"])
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
    visible = "可见😀<span hidden>隐藏备注</span>尾 ![图例][x]"
    definition = "[x]: images/0.png"
    final = f"{definition}\n\n末页"
    if boundary == "spacing":
        texts = (visible, f"次页\n\n\n\n示例 {definition}", final)
    else:
        button = "复制代码\n" if boundary == "button" else ""
        texts = (visible + "\n\n~~~md", definition, f"~~~\n{button}\n{final}")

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
    refiner = _RecordingRefiner()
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
        md, slides = output / "document.md", output / "presentation.pptx"
        assert "复制代码" not in md.read_text("utf-8")
        export_to_cache(PptxExporter(), md, output / "images", slides)
        embedded = [
            s.image.blob for p in Presentation(str(slides)).slides
            for s in p.shapes if s.shape_type == MSO_SHAPE_TYPE.PICTURE
        ]
        assert embedded == crops[2:]
        request = TaskInput(kind="task_result", task_id=task.task_id, result_index=0)
        stage = await prepare(desk, request.model_dump())
        assert_unadmitted(store)
        unit, = stage["units"]
        raw = unit["text"].encode()
        node, = unit["image_alts"]
        assert raw[node["start"]:node["end"]].decode() == "![图例][x]"
        assert node["alt"] == "图例"
        hidden, definition = unit["hidden_ranges"]
        assert raw[hidden["start"]:hidden["end"]].decode() == (
            "<span hidden>隐藏备注</span>"
        )
        assert raw[definition["start"]:definition["end"]].startswith(b"[x]: images/")
        preview = await desk.get(
            f"staged-documents/{stage['stage_id']}/assets/{node['asset_id']}",
        )
        assert preview.status_code == 200
        assert preview.content == crops[2]
        first = await admit(desk, store, stage)
        await _check(desk, store, owner, first, crops[2])
        updated = md.read_text("utf-8") + "\n修订补记\n"
        assert await manager.update_result_markdown(task.task_id, 0, updated) is None
        edit = await prepare(desk, request.model_dump())
        second = await admit(desk, store, edit, first)
        assert first["revision_id"] != second["revision_id"]
        assert "修订补记" not in str((await read(desk, first))["blocks"])
        assert "修订补记" in str((await read(desk, second))["blocks"])
        await _check(desk, store, owner, second, crops[2])
        other = await admit(desk, store, await prepare(desk, request.model_dump()))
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
            await _check(client, recovered, owner, other, crops[2])
    finally:
        recovered.close()
