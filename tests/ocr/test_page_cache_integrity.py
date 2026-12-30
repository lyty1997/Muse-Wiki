# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""以真实 OCR 缓存、裁图及交付路径核验换版，仅替换模型推理。"""

import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from docrestore.models import PageOCR
from docrestore.ocr.deepseek_ocr2 import DeepSeekOCR2Engine
from docrestore.ocr.column_filter import ColumnFilter
from docrestore.output.renderer import PageReferences
from docrestore.pipeline.config import OCRConfig
from docrestore.processing.cleaner import OCRCleaner
from scripts.deepseek_ocr_worker import Worker


def _worker(*results: tuple[str, str | None]) -> Worker:
    pending = iter(results)

    async def generate(*args: object) -> AsyncIterator[SimpleNamespace]:
        text, reason = next(pending)
        yield SimpleNamespace(outputs=[SimpleNamespace(text="", finish_reason=None)])
        completion = SimpleNamespace(text=text, finish_reason=reason)
        yield SimpleNamespace(outputs=[completion])

    worker = Worker()
    worker._preprocessor = MagicMock()
    worker._preprocessor.load_image.side_effect = lambda source: (
        Image.open(source).convert("RGB")
    )
    worker._engine = SimpleNamespace(generate=generate)
    return worker


async def _infer(path: Path, output: Path, text: str) -> dict[str, object]:
    return await _worker((text, "stop")).handle_ocr(str(path), str(output))


_IMAGE = "<|ref|>image<|/ref|><|det|>[[0,0,620,620]]<|/det|>"


@pytest.mark.parametrize("batch", [1, 2])
async def test_worker_reading_another_version_cannot_sign_restored_input(
    tmp_path: Path, batch: int,
) -> None:
    source = tmp_path / "page.png"
    Image.new("RGB", (30, 30), "red").save(source)
    original = source.read_bytes()
    engine = DeepSeekOCR2Engine(OCRConfig(ocr_batch_size=batch))

    async def send(cmd: dict[str, object]) -> dict[str, object]:
        Image.new("RGB", (30, 30), "blue").save(source)
        try:
            item = await _infer(source, tmp_path, "blue")
            return item if batch == 1 else {"ok": True, "results": [item]}
        finally:
            source.write_bytes(original)

    with (
        patch.object(engine, "_send_command", side_effect=send),
        pytest.raises(RuntimeError, match="输入"),
    ):
        await engine.ocr_batch([source], tmp_path)
    assert not (tmp_path / "page_OCR/.deepseek-cache.json").exists()


def _alter_reply(items: list[dict[str, object]], change: str) -> None:
    if change == "reverse":
        items.reverse()
    elif change == "extra":
        items.append(items[0])
    elif change == "directory":
        items[1]["ocr_dir"] = items[0]["ocr_dir"]
    elif change == "unproven":
        items[0].pop("input_sha256", None)
    elif change == "wrong_digest":
        items[1]["input_sha256"] = "f" * 64
    elif change == "incomplete":
        items[1]["finish_reason"] = "length"
    elif change == "legacy":
        items[1].pop("finish_reason", None)


@pytest.mark.parametrize("change", [
    "reverse", "directory", "extra", "unproven", "wrong_digest", "changed",
    "incomplete", "legacy", "ok",
])
async def test_batch_response_checks_each_page_before_cache_commit(
    tmp_path: Path, change: str,
) -> None:
    paths = [tmp_path / name for name in ("a.png", "b.png")]
    for path in paths:
        Image.new("RGB", (20, 30)).save(path)
    items = [await _infer(path, tmp_path, path.name) for path in paths]
    _alter_reply(items, change)
    engine = DeepSeekOCR2Engine(OCRConfig(ocr_batch_size=2))
    reply = {"ok": True, "results": items}

    async def send(cmd: dict[str, object]) -> dict[str, object]:
        if change == "changed":
            paths[1].write_bytes(b"other")
        return reply

    with patch.object(engine, "_send_command", side_effect=send):
        if change == "ok":
            pages = await engine.ocr_batch(paths, tmp_path)
            assert [p.raw_text for p in pages] == ["a.png", "b.png"]
            assert pages[0].ocr_input_sha256 == hashlib.sha256(
                paths[0].read_bytes(),
            ).hexdigest()
        else:
            with pytest.raises(RuntimeError, match="输入|页数不一致|结束"):
                await engine.ocr_batch(paths, tmp_path)
            assert not list(tmp_path.rglob(".deepseek-cache.json"))


def _publish(page: PageOCR, output: Path) -> tuple[str, bytes]:
    references = PageReferences(private=False)
    _, key = references.register(page)
    (output / "images").mkdir(exist_ok=True)
    name = references.copy_image(key, "images/0.jpg", output)
    return name, (output / name).read_bytes() if name else b""


@pytest.mark.parametrize("batch", [1, 2])
@pytest.mark.parametrize("change", ["none", "edited", "missing", "post_lookup"])
async def test_deepseek_cache_replays_only_current_crops(
    tmp_path: Path, batch: int, change: str,
) -> None:
    source = tmp_path / "source.png"
    Image.new("RGB", (30, 30), "red").save(source)
    engine = DeepSeekOCR2Engine(OCRConfig(ocr_batch_size=batch))

    async def run() -> PageOCR:
        if batch == 1:
            return await engine.ocr(source, tmp_path)
        page, = await engine.ocr_batch([source], tmp_path)
        return page

    async def worker(cmd: dict[str, object]) -> dict[str, object]:
        response = await _infer(source, tmp_path, "body\n" + _IMAGE)
        return response if batch == 1 else {"ok": True, "results": [response]}

    with patch.object(engine, "_send_command", side_effect=worker) as send:
        first = await run()
        crop = tmp_path / "source_OCR/images/0.jpg"
        expected = crop.read_bytes()
        if change == "edited":
            Image.new("RGB", (18, 18), "blue").save(crop)
        elif change == "missing":
            crop.unlink()
        replay = await run()
        assert send.call_count == (2 if change in {"edited", "missing"} else 1)
        if change == "post_lookup":
            crop.write_bytes(b"later replacement")
            assert not _publish(replay, tmp_path)[0]
        else:
            assert _publish(replay, tmp_path)[1] == expected
            assert replay.regions == first.regions
            assert replay.regions


@pytest.mark.parametrize("body", ["", "verified body"])
async def test_cleaning_uses_verified_engine_body(tmp_path: Path, body: str) -> None:
    source = tmp_path / "source.png"
    Image.new("RGB", (30, 30), "red").save(source)
    engine = DeepSeekOCR2Engine(OCRConfig())
    response = await _infer(source, tmp_path, body)
    with patch.object(engine, "_send_command", return_value=response):
        page = await engine.ocr(source, tmp_path)
    (tmp_path / "source_OCR/result.mmd").write_text("different version")
    await OCRCleaner().clean(page)
    assert page.text.strip() == body


async def test_deepseek_failed_crop_cannot_publish_previous_file(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.png"
    Image.new("RGB", (30, 30), "red").save(source)
    crop = tmp_path / "source_OCR/images/0.jpg"
    crop.parent.mkdir(parents=True)
    crop.write_bytes(b"previous crop")
    engine = DeepSeekOCR2Engine(OCRConfig())
    body = "body\n" + _IMAGE.replace("620,620", "0,0") + "\n" + _IMAGE
    response = await _infer(source, tmp_path, body)
    with patch.object(engine, "_send_command", return_value=response):
        page = await engine.ocr(source, tmp_path)
    assert not _publish(page, tmp_path)[0]
    assert page.regions[0].cropped_path is None
    assert page.regions[1].cropped_path == crop.with_name("1.jpg")


async def test_deepseek_one_tag_with_two_crops_keeps_both(tmp_path: Path) -> None:
    source = tmp_path / "source.png"
    Image.new("RGB", (30, 30), "red").save(source)
    response = await _infer(
        source, tmp_path, _IMAGE.replace("]]", "],[620,620,999,999]]"),
    )
    assert str(response["raw_text"]).split() == [
        "![](images/0.jpg)", "![](images/1.jpg)",
    ]


def _sidebar() -> str:
    return "".join(
        f"<|ref|>text<|/ref|><|det|>[[10,{y},200,{y+20}]]<|/det|>\nnav\n"
        for y in range(120, 720, 100)
    )


@pytest.mark.parametrize("copies", [1, 2])
async def test_sidebar_multiple_boxes_preserve_each_occurrence(
    tmp_path: Path, copies: int,
) -> None:
    source = tmp_path / "page.png"
    Image.new("RGB", (100, 100), "blue").save(source)
    text = "value 12.5 mg"
    tag = "<|ref|>text<|/ref|><|det|>[[250,240,450,500],[450,500,750,750]]<|/det|>"
    prediction = _sidebar() + f"{tag}\n{text}\n" * copies
    worker = _worker((prediction, "stop"), (prediction, "stop"))
    response = await worker.handle_ocr(str(source), str(tmp_path), True)
    raw_text, regions = response["raw_text"], response["regions"]
    assert isinstance(raw_text, str)
    assert raw_text.count(text) == copies
    assert isinstance(regions, list)
    assert len(regions) == copies * 2
    repeat = await worker.handle_reocr_page(str(source), True)
    assert repeat["raw_text"] == response["raw_text"]


@pytest.mark.parametrize("value", [None, {}, ["正文"], 0, ""])
async def test_reocr_worker_requires_text_before_caching(
    tmp_path: Path, value: object,
) -> None:
    engine = DeepSeekOCR2Engine(OCRConfig())
    response = {"ok": True, "finish_reason": "stop", "raw_text": value}
    with patch.object(engine, "_send_command", return_value=response):
        if isinstance(value, str):
            assert await engine.reocr_page(tmp_path / "page.jpg") == ""
        else:
            with pytest.raises(TypeError, match="重识别结果必须为文本"):
                await engine.reocr_page(tmp_path / "page.jpg")


@pytest.mark.parametrize("route", ["first", "gap", "sidebar", "gap_sidebar"])
@pytest.mark.parametrize("reason", ["length", "stop", "abort", None])
async def test_completion_evidence_reaches_engine_and_cache(
    tmp_path: Path, route: str, reason: str | None,
) -> None:
    source = tmp_path / "page.png"
    Image.new("RGB", (50, 50)).save(source)
    sidebar = "sidebar" in route
    gap = "gap" in route
    text = source.name + ("..." if reason == "stop" else "")
    prefix = [(_sidebar(), "stop")] if sidebar else []
    worker = _worker(*prefix, (text, reason))
    engine = DeepSeekOCR2Engine(OCRConfig(enable_column_filter=sidebar))
    marker = tmp_path / "page_OCR/.deepseek-cache.json"

    async def send(cmd: dict[str, object]) -> dict[str, object]:
        if gap:
            return await worker.handle_reocr_page(str(source), sidebar)
        return await worker.handle_ocr(str(source), str(tmp_path), sidebar)

    async def run() -> str:
        if gap:
            return await engine.reocr_page(source)
        page = await engine.ocr(source, tmp_path)
        assert page.has_eos
        return page.raw_text

    with (
        patch.object(engine, "_send_command", side_effect=send) as sent,
        patch.object(ColumnFilter, "needs_reocr", return_value=True),
    ):
        if reason == "stop":
            assert await run() == text
            if not gap:
                assert await run() == text
                assert sent.call_count == 1
                assert marker.is_file()
                record = json.loads(marker.read_text())
                record["has_eos"] = False
                marker.write_text(json.dumps(record))
                sent.side_effect = RuntimeError("miss")
                with pytest.raises(RuntimeError, match="miss"):
                    await run()
                return
        else:
            with pytest.raises(RuntimeError, match="结束"):
                await run()
        assert not marker.exists()
        assert not (tmp_path / "page_OCR/result.mmd").exists()


@pytest.mark.parametrize("sidebar", [False, True])
@pytest.mark.parametrize(("first", "has_first"), [
    ("[250,120,450,450]", True), ("[1,2]", False), ("None", False),
    ("[0,0,0,0]", False), ("[0,1,invalid,2]", False),
])
async def test_grounding_slot_matches_gap_crop_and_delivery(
    tmp_path: Path, sidebar: bool, first: str, has_first: bool,
) -> None:
    source = tmp_path / "page.png"
    image = Image.new("RGB", (100, 100), "red")
    image.paste("green", (50, 0, 100, 50))
    image.paste("blue", (0, 50, 100, 100))
    image.save(source)
    body = (
        (_sidebar() if sidebar else "")
        + f"<|ref|>image<|/ref|><|det|>[{first},[550,120,750,450]]<|/det|>\n"
        + source.name + "\n<|ref|>image<|/ref|><|det|>[[250,600,750,950]]<|/det|>"
    )
    worker = _worker((body, "stop"), (body, "stop"))
    engine = DeepSeekOCR2Engine(OCRConfig(enable_column_filter=sidebar))
    response = await worker.handle_ocr(str(source), str(tmp_path), sidebar)
    with patch.object(engine, "_send_command", return_value=response):
        page = await engine.ocr(source, tmp_path)
    reocr = await worker.handle_reocr_page(str(source), sidebar)
    assert reocr["raw_text"] == page.raw_text
    assert page.raw_text.split() == [
        "![](images/0.jpg)", "![](images/1.jpg)", source.name, "![](images/2.jpg)",
    ]
    references = PageReferences(private=False)
    _, key = references.register(page)
    (tmp_path / "images").mkdir()
    assert (tmp_path / "page_OCR/.deepseek-cache.json").exists() == has_first
    for i in range(3):
        name = f"images/{i}.jpg"
        delivered = references.copy_image(key, name, tmp_path)
        if i == 0 and not has_first:
            assert not delivered
            continue
        assert delivered
        result = tmp_path / delivered
        assert result.read_bytes() == (tmp_path / "page_OCR" / name).read_bytes()
        with Image.open(result) as cropped:
            pixel = cropped.convert("RGB").getpixel((0, 0))
            assert isinstance(pixel, tuple)
            assert pixel.index(max(pixel)) == i


async def test_sidebar_rebuild_only_keeps_selected_boxes(tmp_path: Path) -> None:
    source = tmp_path / "page.png"
    Image.new("RGB", (100, 100)).save(source)
    mixed = (
        "<|ref|>image<|/ref|><|det|>[[10,130,100,150],[300,300,650,750]]<|/det|>"
        "\n" + source.name
    )
    body = _sidebar() + mixed + "\n" + mixed
    worker = _worker((body, "stop"))
    result = await worker.handle_ocr(str(source), str(tmp_path), True)
    assert str(result["raw_text"]).split() == [
        "![](images/0.jpg)", source.name, "![](images/1.jpg)", source.name,
    ]
    regions = result["regions"]
    assert isinstance(regions, list)
    assert [region["bbox"] for region in regions] == [[30, 30, 65, 75]] * 2


@pytest.mark.parametrize("count", [0, 2])
async def test_no_unique_final_generation(tmp_path: Path, count: int) -> None:
    path = tmp_path / "page.png"
    Image.new("RGB", (20, 20)).save(path)
    worker = _worker()

    async def generate(*args: object) -> AsyncIterator[SimpleNamespace]:
        previous = SimpleNamespace(text=path.name, finish_reason=None)
        final = SimpleNamespace(text=path.name, finish_reason="stop")
        yield SimpleNamespace(outputs=[previous])
        yield SimpleNamespace(outputs=[final] * count)

    worker._engine = SimpleNamespace(generate=generate)
    result = await worker.handle_ocr(str(path), str(tmp_path))
    assert result["ok"] is False
    assert not (tmp_path / "page_OCR/result.mmd").exists()
