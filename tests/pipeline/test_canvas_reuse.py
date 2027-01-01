# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""按调用次序核对画布前置、VL 缓存、交付和下一轮读取，不启动推理服务。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import cv2
import numpy as np
import pytest
from numpy.typing import NDArray

from docrestore.canvas import audit, layout_cache, paddle_worker, preprocess
from docrestore.ocr.base import private_ocr_write_scope
from docrestore.ocr.paddle_ocr import PaddleOCREngine
from docrestore.pipeline import canvas_ocr, llama_swap
from docrestore.pipeline.config import LLMConfig, OCRConfig, PipelineConfig
from docrestore.pipeline.pipeline import ImageOverrides, Pipeline
from docrestore.supervisor.base import ProcessTerminationError


def _photo(path: Path, level: int) -> None:
    assert cv2.imwrite(str(path), np.full((80, 100, 3), level, dtype=np.uint8))


def _body(level: int) -> str:
    return f"Measured reading {level} mL. Preserve the original value."


class _Calls:
    """只替换神经网络，保留两个 CLI、模型摘要、真实缓存和成稿核验。"""

    def __init__(self, folder: Path, patch: pytest.MonkeyPatch) -> None:
        self.source = folder / "book"
        self.output = folder / "out"
        self.source.mkdir()
        _photo(self.source / "one.png", 71)
        _photo(self.source / "two.png", 86)
        root = folder / "models"
        for name in (*paddle_worker._STRUCTURE_MODELS, paddle_worker._GUARD_MODEL):
            (root / name).mkdir(parents=True)
            for item in paddle_worker._MODEL_FILES:
                (root / name / item).write_bytes(name.encode())
        self.config = PipelineConfig(
            ocr=OCRConfig(paddle_python=sys.executable),
            llm=LLMConfig(model="", enable_refine=False, enable_final_refine=False,
                          enable_gap_fill=False),
        )
        self.config.canvas_ocr.model_root = str(root)
        self.pipeline = Pipeline(self.config)
        self.pp: list[int] = []
        self.guard: list[int] = []
        self.vl: list[int] = []
        self.loads: list[str] = []
        self.layouts: list[Path] = []
        self.reports: list[Path] = []
        self.boxes: dict[Path, tuple[int, int, int, int]] = {}
        self.engine = PaddleOCREngine(self.config.ocr)
        self.engine._geometry_runtime_fingerprint = "synthetic"
        patch.setattr(self.engine, "_send_ocr_cmd", self._reply)
        self.pipeline.set_ocr_engine(self.engine)
        patch.setattr(paddle_worker, "_structure_model", self._model)
        patch.setattr(paddle_worker, "_guard_model", self._model)
        patch.setattr(paddle_worker, "_structure_evidence", self._structure)
        patch.setattr(paddle_worker, "_guard_evidence", self._guard)

        def worker(cmd: list[str], env: dict[str, str], *, managed_group: bool) -> None:
            with patch.context() as child:
                child.setattr(sys, "argv", cmd[1:])
                paddle_worker.main()

        async def command(
            args: list[str], log: Path, seconds: int, **kwargs: object,
        ) -> None:
            with patch.context() as child:
                child.setattr(sys, "argv", args[1:])
                if Path(args[1]).name == "preprocess.py":
                    preprocess.main()
                    watch = kwargs.get("progress")
                    if isinstance(watch, canvas_ocr._ProgressWatch) and watch.timing:
                        await watch.timing.poll(final=watch.final)
                    self.layouts.append(Path(args[3]))
                else:
                    audit.main()
                    self.reports.append(Path(args[5]) / "核验报告.json")

        patch.setattr(preprocess, "_run_worker", worker)
        patch.setattr(canvas_ocr, "_command", command)
        patch.setattr(paddle_worker, "_bind_parent", lambda pid: None)

    def _model(self, models: object, device: str, stack: object) -> object:
        self.loads.append(device)
        return object()

    def _structure(
        self, model: object, image: NDArray[np.uint8],
    ) -> tuple[list[object], list[object]]:
        level = int(image[0, 0, 0])
        self.pp.append(level)
        return [], [{"bbox": [1, 1, 20, 16], "score": .99, "text": _body(level)}]

    def _guard(self, model: object, image: NDArray[np.uint8]) -> list[object]:
        self.guard.append(int(image[0, 0, 0]))
        return []

    async def _reply(
        self, path: Path, output: Path, **kwargs: object,
    ) -> dict[str, object]:
        pixels = cv2.imread(str(path))
        assert pixels is not None
        level = int(pixels[0, 0, 0])
        self.vl.append(level)
        text = _body(level)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        dims = list(pixels.shape[:2][::-1])
        region = {"bbox": [1, 1, 20, 16], "label": "text", "text": text}
        target = output / (path.stem + "_OCR")
        target.mkdir(exist_ok=True)
        (target / "result.mmd").write_text(text)
        (target / "coordinates.json").write_text(json.dumps({
            "schema_version": 6, "coordinate_space": "input", "image_size": dims,
            "input_sha256": digest,
            "result_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "fingerprint": "synthetic", "coordinates": [region],
        }))
        return {"ok": True, "input_sha256": digest, "raw_text": text,
                "image_size": dims}

    async def run(self, expected: list[int], vl: list[int]) -> str:
        self.pp.clear()
        self.guard.clear()
        self.vl.clear()
        self.loads.clear()
        result = await self.pipeline.process_many(
            self.source, self.output, overrides=ImageOverrides(frozenset(), self.boxes),
        )
        assert not result.error
        assert self.pp == self.guard == expected
        assert self.vl == vl
        assert len(self.loads) == (2 if expected else 0)
        assert len(self.layouts) == len(set(self.layouts))
        info = json.loads(self.reports[-1].read_bytes())
        assert [p["page"] for p in info["pages"]] == ["one.png", "two.png"]
        delivered = result.output_path.read_bytes()
        assert info["final_sha256"] == hashlib.sha256(delivered).hexdigest()
        return delivered.decode()

    @property
    def marker(self) -> Path:
        return self.output / ".ppvl_runs/.layout-ready.json"

    def reasons(self) -> list[str]:
        raw = (self.layouts[-1] / "manifest.json").read_bytes()
        ready = json.loads(self.marker.read_bytes())
        assert ready == {"run": self.layouts[-1].parent.name,
                         "digest": hashlib.sha256(raw).hexdigest()}
        return [p["layout_cache"] for p in json.loads(raw)["pages"]]


@pytest.fixture
def book(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Calls:
    return _Calls(tmp_path, monkeypatch)


async def test_full_partial_and_swapped_photos(book: _Calls) -> None:
    original = await book.run([71, 86], [71, 86])
    assert book.reasons() == ["cold"] * 2
    assert await book.run([], []) == original
    assert book.reasons() == ["hit"] * 2
    _photo(book.source / "two.png", 92)
    updated = await book.run([92], [92])
    assert book.reasons() == ["hit", "page_changed"]
    assert "92 mL" in updated
    assert "86 mL" not in updated
    assert await book.run([], []) == updated
    _photo(book.source / "one.png", 92)
    _photo(book.source / "two.png", 71)
    switched = await book.run([92, 71], [92, 71])
    assert switched.index("92 mL") < switched.index("71 mL")


async def test_manual_crop_scope_and_runtime(
    book: _Calls, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await book.run([71, 86], [71, 86])
    page = book.source / "one.png"
    book.boxes[page] = (0, 0, 100, 80)
    await book.run([71], [])
    assert book.reasons() == ["page_changed", "hit"]
    book.boxes[page] = (1, 1, 78, 65)
    await book.run([71], [71])
    cropped = cv2.imread(str(book.layouts[-1] / "one.png"))
    assert cropped is not None
    assert cropped.shape[:2] == (64, 77)
    await book.run([], [])
    book.config.ocr.enable_content_crop = False
    await book.run([71, 86], [])
    assert book.reasons() == ["page_changed"] * 2
    book.config.canvas_ocr.auto_correct = False
    await book.run([71, 86], [])
    assert book.reasons() == ["scope_changed"] * 2
    root = Path(book.config.canvas_ocr.model_root)
    weights = root / paddle_worker._GUARD_MODEL / "inference.pdiparams"
    before = weights.stat()
    weights.write_bytes(b"x" * before.st_size)
    os.utime(weights, ns=(before.st_atime_ns, before.st_mtime_ns))
    await book.run([71, 86], [])
    assert book.reasons() == ["runtime_changed"] * 2
    await book.run([], [])
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "7")
    await book.run([71, 86], [])
    assert book.reasons() == ["runtime_changed"] * 2


@pytest.mark.parametrize("damage", [
    "source", "candidate", "canvas", "evidence", "link", "manifest", "ready",
    "deleted", "removed",
])
async def test_unverifiable_workspace_recomputes(book: _Calls, damage: str) -> None:
    original = await book.run([71, 86], [71, 86])
    old = book.layouts[-1]
    paths = {
        "source": old.parent / "source/one.png", "candidate": old / "one.png",
        "canvas": old / ".canvas_input/one.png",
        "manifest": old / "manifest.json", "ready": book.marker,
    }
    evidence = old / ".layout_evidence/one.json"
    if damage == "deleted":
        shutil.rmtree(old.parent)
    elif damage == "removed":
        shutil.rmtree(book.marker.parent)
    elif damage == "link":
        backup = evidence.rename(evidence.with_suffix(".old"))
        evidence.symlink_to(backup)
    elif damage == "evidence":
        evidence.write_bytes(evidence.read_bytes().replace(b"71 mL", b"17 mL"))
    else:
        paths[damage].write_bytes(b"broken")
    whole = damage in ("deleted", "removed", "manifest", "ready")
    assert await book.run([71, 86] if whole else [71], []) == original
    if whole:
        reason = "cold" if damage == "removed" else "invalid_manifest"
        assert book.reasons() == [reason] * 2
    else:
        assert book.reasons() == ["invalid_evidence", "hit"]


async def test_same_names_and_bytes_cannot_cross_workspace_or_privacy(
    book: _Calls,
) -> None:
    await book.run([71, 86], [71, 86])
    original = book.source
    book.source = shutil.copytree(original, original.with_name("other"))
    await book.run([71, 86], [])
    assert book.reasons() == ["scope_changed"] * 2
    book.output = shutil.copytree(book.output, original.with_name("copy"))
    await book.run([71, 86], [])
    assert book.reasons() == ["scope_changed"] * 2
    before = book.marker.read_bytes()
    book.pp.clear()
    with private_ocr_write_scope(True):
        private = await canvas_ocr.prepare_canvas(
            sorted(book.source.iterdir()), book.output, book.config.canvas_ocr,
            book.config.ocr, None, None,
        )
    assert book.pp == [71, 86]
    private.commit_layout()
    assert book.marker.read_bytes() == before
    manifest = json.loads((private.preocr / "manifest.json").read_bytes())
    assert "layout_scope" not in manifest
    await book.run([], [])


async def test_cancel_before_audit_never_advances_ready(
    book: _Calls, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await book.run([71, 86], [71, 86])
    before = book.marker.read_bytes()
    _photo(book.source / "two.png", 99)
    entered = asyncio.Event()

    async def pause(*args: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        patch.setattr(canvas_ocr, "audit_canvas", pause)
        task = asyncio.create_task(book.pipeline.process_many(book.source, book.output))
        await asyncio.wait_for(entered.wait(), timeout=10)
    # A 已经落下本轮候选，但没有通过核验。让同名另一册 B 先完成。
    other = shutil.copytree(book.source, book.source.with_name("other"))
    dest = book.output.with_name("another-output")
    _photo(other / "one.png", 65)
    try:
        result = await asyncio.wait_for(book.pipeline.process_many(other, dest), 10)
        assert not result.error
        assert "65 mL" in result.output_path.read_text()
        assert "71 mL" not in result.output_path.read_text()
        assert book.reports[-1].is_relative_to(dest)
        ready = dest / ".ppvl_runs/.layout-ready.json"
        accepted = ready.read_bytes()
        assert json.loads(accepted)["run"] == book.layouts[-1].parent.name
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert book.marker.read_bytes() == before
    assert ready.read_bytes() == accepted
    await book.run([99], [])
    assert book.reasons() == ["hit", "page_changed"]


async def test_failed_handover_cannot_publish_reusable_evidence(
    book: _Calls, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def check() -> None:
        if book.reports:
            raise ProcessTerminationError(42)

    manager = Mock()
    manager.raise_if_termination_failed.side_effect = check
    book.pipeline.llama_swap = llama_swap.LlamaSwap(manager, "local")
    monkeypatch.setattr(llama_swap, "_control", AsyncMock())
    with pytest.raises(ProcessTerminationError):
        await book.pipeline.process_many(book.source, book.output)
    assert len(book.reports) == 1
    assert not book.marker.exists()


def test_atomic_publication_under_contention(tmp_path: Path) -> None:
    runs = [tmp_path / f"{index:032x}" / "preocr" for index in range(32)]
    digests = {p.parent.name: layout_cache.digest(p.parent.name) for p in runs}
    for path in runs:
        path.mkdir(parents=True)
    (runs[0].parent / ".layout-pending").write_bytes(b"interrupted")

    def write(path: Path) -> None:
        layout_cache.publish(path, digests[path.parent.name])
        marker = json.loads((tmp_path / ".layout-ready.json").read_bytes())
        assert marker["digest"] == digests[marker["run"]]
        assert marker["run"] != runs[0].parent.name

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, runs[1:]))


async def test_wrong_execution_device_cannot_publish_a_cache_hit(
    book: _Calls, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await book.run([71, 86], [71, 86])
    before = book.marker.read_bytes()
    worker = preprocess._run_worker

    def changed(cmd: list[str], env: dict[str, str], *, managed_group: bool) -> None:
        worker(cmd, env, managed_group=managed_group)
        meta = Path(cmd[3]) / "runtime/metadata.json"
        data = json.loads(meta.read_bytes())
        data["device"] = "gpu:0"
        meta.write_text(json.dumps(data))

    monkeypatch.setattr(preprocess, "_run_worker", changed)
    with pytest.raises(ValueError, match="运行设备"):
        await book.pipeline.process_many(book.source, book.output)
    assert book.marker.read_bytes() == before


@pytest.mark.parametrize("warm", [True, False])
@pytest.mark.parametrize("pages", [None, 1])
async def test_after_worker_transfer_checks_final_evidence_bytes(
    book: _Calls, monkeypatch: pytest.MonkeyPatch, pages: int | None, *, warm: bool,
) -> None:
    """改变可解析的文字、不改画布指纹，不能把它重新签入下一轮。"""
    if warm:
        await book.run([71, 86], [71, 86])
    book.config.canvas_ocr.handoff_pages = pages
    before = book.marker.read_bytes() if warm else None
    book.vl.clear()
    worker = preprocess._run_worker

    def changed(cmd: list[str], env: dict[str, str], *, managed_group: bool) -> None:
        worker(cmd, env, managed_group=managed_group)
        output = Path(cmd[3])
        delivered = output / "one.json"
        if not delivered.exists():
            delivered = output / "reuse/one.json"
        if not delivered.exists():
            return
        raw = delivered.read_bytes()
        assert b"71 mL" in raw
        delivered.write_bytes(raw.replace(b"71 mL", b"17 mL"))

    monkeypatch.setattr(preprocess, "_run_worker", changed)
    with pytest.raises(ValueError, match="复用证据" if warm else "推理证据"):
        await book.pipeline.process_many(book.source, book.output)
    assert not book.vl
    if warm:
        assert book.marker.read_bytes() == before
    else:
        assert not book.marker.exists()


@pytest.mark.parametrize("switch", ["evidence", "plan", "weights"])
async def test_change_during_handoff_is_rejected(
    book: _Calls, monkeypatch: pytest.MonkeyPatch, switch: str,
) -> None:
    """在两次核验之间只改变一个输入。未核验的临时文件不得被用作当轮输出。"""
    original = await book.run([71, 86], [71, 86])
    old = book.marker.read_bytes()
    previous = paddle_worker._reusable

    def intervene(
        output: Path, images: list[Path], before: dict[str, object], plan: str,
    ) -> set[str]:
        if switch == "evidence":
            assert not (output / "one.json").exists()
            (output / "reuse/one.json").write_bytes(b"interrupted")
        if switch == "plan":
            (output / ".layout-plan").write_bytes(b"{}")
        accepted = previous(output, images, before, plan)
        if switch == "weights":
            base = Path(book.config.canvas_ocr.model_root)
            (base / paddle_worker._GUARD_MODEL / "inference.json").write_bytes(b"new")
        return accepted

    monkeypatch.setattr(paddle_worker, "_reusable", intervene)
    if switch == "evidence":
        assert await book.run([71], []) == original
    else:
        with pytest.raises((ValueError, RuntimeError), match="计划|模型文件"):
            await book.pipeline.process_many(book.source, book.output)
        assert book.marker.read_bytes() == old
