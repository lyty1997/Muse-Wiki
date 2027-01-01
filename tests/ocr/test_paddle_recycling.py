# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""按真正的识别调用核对同代工作进程、缓存、失败与强制回收。"""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from docrestore.ocr.base import OCRWorkerRecoveredTimeout
from docrestore.ocr.engine_manager import EngineManager
from docrestore.ocr.paddle_ocr import PaddleOCREngine
from docrestore.pipeline import resources
from docrestore.pipeline.config import OCRConfig
from docrestore.supervisor.base import ProcessTerminationError
from tests.ocr.test_engine_manager import (
    _install_ready_ppocr_server_state, _make_mock_engine,
)

_PCI = "00000000:0a:00.0"
_CARD = resources.Card(0, _PCI, 12288, 5120, margin_mib=1024)
_OK = {"ok": True, "raw_text": "本页", "image_size": [20, 20]}


def _vl() -> OCRConfig:
    return OCRConfig(
        gpu_id="0", paddle_pipeline="vl",
        resolved_ocr_acceleration_profile="gpu_balanced",
        paddle_python="client", paddle_server_python="server",
        paddle_server_url="http://localhost:8119/v1",
    )


def _engine(config: OCRConfig) -> PaddleOCREngine:
    engine = PaddleOCREngine(config)
    engine._process = MagicMock(pid=123, returncode=None)
    engine._worker_generation = object()
    engine._ready = True
    return engine


@pytest.mark.parametrize("gpu_id", ["0", None])
async def test_cpu_reuse_compares_the_effective_device(gpu_id: str | None) -> None:
    cpu = OCRConfig(
        gpu_id=gpu_id, resolved_ocr_acceleration_profile="cpu", paddle_pipeline="basic",
    )
    client = _make_mock_engine()
    manager = EngineManager(cpu, asyncio.Lock())
    with patch("docrestore.ocr.engine_manager.create_engine", return_value=client):
        await manager.ensure()
        await manager.ensure(cpu.model_copy())
    assert manager.current_gpu == "cpu"
    client.shutdown.assert_not_awaited()
    client.initialize.assert_awaited_once()


async def test_change_interval_replaces_client_and_keeps_ready_server() -> None:
    first = _vl()
    second = first.model_copy(update={"paddle_restart_interval": 1})
    a, b = _make_mock_engine(), _make_mock_engine()
    manager = EngineManager(first, asyncio.Lock())
    with (
        patch.object(manager, "_start_ppocr_server", AsyncMock()) as start,
        patch.object(manager, "_stop_ppocr_server", AsyncMock()) as stop,
        patch("docrestore.ocr.engine_manager.create_engine", side_effect=[a, b]),
    ):
        assert await manager.ensure(first) is a
        server = _install_ready_ppocr_server_state(manager, first)
        start.reset_mock()
        stop.reset_mock()
        assert await manager.ensure(second) is b
        assert await manager.ensure(second) is b
    a.shutdown.assert_awaited_once()
    assert manager.current_config.paddle_restart_interval == 1
    assert manager._ppocr_server_proc is server
    start.assert_not_awaited()
    stop.assert_not_awaited()


async def test_recrop_respects_same_fixed_limit_as_the_first_request(
    tmp_path: Path,
) -> None:
    engine = _engine(OCRConfig(
        paddle_pipeline="basic", enable_column_filter=True, paddle_restart_interval=1,
    ))
    original = tmp_path / "first.png"
    Image.new("RGB", (20, 20), "white").save(original)
    events: list[str] = []

    async def restart() -> None:
        events.append("restart")
        engine._ocr_count = 0
        engine._worker_generation = object()

    async def send(
        path: Path, output: Path, *, use_doc_unwarping: bool,
    ) -> dict[str, object]:
        events.append(path.stem)
        assert not use_doc_unwarping
        assert output == tmp_path
        return {
            **_OK, "input_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "coordinates": [{"bbox": [0, 0, 10, 20], "label": "text", "text": "本页"}],
        }

    with (
        patch.object(engine, "_send_ocr_cmd", side_effect=send),
        patch.object(engine, "_restart_worker", side_effect=restart),
        patch.object(engine, "_detect_sidebar", return_value=(True, (0, 0, 500, 1000))),
        patch.object(engine, "_dump_coordinates"),
        patch.object(engine, "_sample_layout_colors", AsyncMock(return_value=[])),
    ):
        page = await engine.ocr(original, tmp_path)
    assert page.raw_text == "本页"
    assert events == ["first", "restart", "first_cropped"]
    assert engine._ocr_count == 1


async def test_full_hit_at_the_hard_limit_does_not_probe_recycle_or_spend_a_call(
    tmp_path: Path,
) -> None:
    from tests.ocr.test_paddle_ocr import (
        _TEST_GEOMETRY_FINGERPRINT, _write_basic_manifest,
    )

    image = tmp_path / "page.png"
    Image.new("RGB", (10, 10), "white").save(image)
    directory = tmp_path / "page_OCR"
    directory.mkdir()
    (directory / "result.mmd").write_text("已核对")
    (directory / "text_lines.jsonl").write_text("")
    _write_basic_manifest(ocr_dir=directory, input_path=image, image_size=(10, 10))
    engine = _engine(OCRConfig(paddle_pipeline="basic"))
    engine._geometry_runtime_fingerprint = _TEST_GEOMETRY_FINGERPRINT
    engine._ocr_count = 20
    with (
        patch.object(engine, "_restart_worker", AsyncMock()) as restart,
        patch.object(engine, "_send_ocr_cmd", AsyncMock()) as send,
    ):
        assert (await engine.ocr(image, tmp_path)).raw_text == "已核对"
    restart.assert_not_awaited()
    send.assert_not_awaited()
    assert engine._ocr_count == 20


@pytest.mark.parametrize("outcome", ["rejected", "cancelled", "timeout"])
async def test_uncertain_attempt_is_charged_only_to_its_writer(
    tmp_path: Path, outcome: str,
) -> None:
    engine = _engine(OCRConfig(paddle_pipeline="basic", paddle_restart_interval=1))
    events: list[str] = []

    async def restart() -> None:
        events.append("restart")
        engine._ocr_count = 0
        engine._worker_generation = object()

    async def respond(*args: object, **kwargs: object) -> dict[str, object]:
        events.append("send")
        if len(events) == 1:
            if outcome == "timeout":
                await restart()
                raise OCRWorkerRecoveredTimeout("已恢复")
            if outcome == "cancelled":
                raise asyncio.CancelledError
            return {"ok": False}
        return _OK

    with (
        patch.object(engine, "_restart_worker", side_effect=restart),
        patch.object(engine, "_send_ocr_cmd", side_effect=respond),
        patch.object(engine, "_sample_layout_colors", AsyncMock(return_value=[])),
    ):
        if outcome != "timeout":
            error = asyncio.CancelledError if outcome == "cancelled" else RuntimeError
            with pytest.raises(error):
                await engine.ocr(tmp_path / "a.png", tmp_path)
        await engine.ocr(tmp_path / "b.png", tmp_path)
    assert events == ["send", "restart", "send"]
    assert engine._ocr_count == 1


def _snapshot() -> resources.Snapshot:
    return resources.Snapshot(1, time.monotonic_ns(), 8, 16384, (_CARD,), (0,))


@pytest.mark.parametrize(("start", "change", "expected"), [
    (19, "ok", [20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 1]),
    (20, "pressure", [21, 1]),
    (20, "lost", [21, 1]),
    (20, "fixed", [1, 2]),
    (30, "off", [31, 32]),
])
async def test_document_boundary_is_not_worker_boundary(
    tmp_path: Path, start: int, change: str, expected: list[int],
) -> None:
    config = _vl()
    if change == "fixed":
        config.paddle_restart_interval = 20
    if change == "off":
        config.paddle_restart_interval = 0
    engine = _engine(config)
    engine._ocr_count = start
    calls: list[int] = []

    async def restart() -> None:
        engine._ocr_count = 0
        engine._worker_generation = object()

    with (
        patch.object(sys, "platform", "linux"),
        patch.object(resources, "snapshot", side_effect=lambda *a, **k: _snapshot()),
        patch.object(Path, "read_text", return_value="VmHWM:\t3145728 kB\n"),
        patch.object(
            subprocess, "check_output", return_value=f"123, {_PCI.upper()}, 1024\n",
        ) as smi,
        patch.object(engine, "_restart_worker", side_effect=restart),
        patch.object(engine, "_send_ocr_cmd", AsyncMock(return_value=_OK)),
        patch.object(engine, "_uses_geometry_cache", return_value=False),
        patch.object(engine, "_sample_layout_colors", AsyncMock(return_value=[])),
    ):
        for i in range(len(expected)):
            if i == 1 and change == "pressure":
                smi.return_value = f"123, {_PCI}, 1025\n"
            if i == 1 and change == "lost":
                smi.side_effect = subprocess.TimeoutExpired("query", 1)
            await engine.ocr(tmp_path / f"{i}.png", tmp_path / ("A" if i % 2 else "B"))
            calls.append(engine._ocr_count)
    assert calls == expected
    assert smi.call_count == {"ok": 10, "pressure": 2, "lost": 2}.get(change, 0)


@pytest.mark.parametrize("edge", [
    "masked", "two_cards", "low", "memory", "bad_vram", "bad_rss", "switched",
    "unrelated", "ambiguous", "reclaimed", "stale", "absent", "zero", "bad_unit",
    "same_unknown_pci",
])
def test_only_own_live_process_and_fresh_capacity_can_extend_a_generation(
    edge: str,
) -> None:
    from docrestore.ocr.paddle_recycling import Policy, check_client

    host = _snapshot()
    rule = Policy(30, 0, 1024)
    if edge == "masked":
        host = replace(host, allowed=None)
    if edge == "two_cards":
        host = replace(host, cards=(_CARD, replace(_CARD, index=1)))
    if edge == "same_unknown_pci":
        host = replace(host, cards=(replace(_CARD, pci="n/a"),))
    if edge == "low":
        host = replace(host, cards=(replace(_CARD, free_mib=5119),))
    if edge == "memory":
        host = replace(host, ram_mib=16383)
    if edge == "stale":
        host = replace(host, measured_ns=host.measured_ns - 3_000_000_000)
    high = {
        "bad_rss": "3145729 kB", "bad_unit": "1 GiB", "reclaimed": "0 kB",
    }.get(edge, "3145728 kB")
    row = f"123, {_PCI}, 815\n"
    info = {
        "unrelated": row.replace("123,", "1234,"),
        "switched": row.replace(":0a:", ":0b:"),
        "ambiguous": row + row, "zero": row.replace("815", "0"),
        "same_unknown_pci": row.replace(_PCI, "N/A"),
        "bad_vram": row.replace("815", "N/A"), "absent": "",
    }.get(edge, row)
    with (
        patch.object(resources, "snapshot", return_value=host),
        patch.object(Path, "read_text", return_value=f"VmHWM:\t{high}\n"),
        patch.object(subprocess, "check_output", return_value=info),
    ):
        assert check_client(rule, 123) != "defer"


@pytest.mark.parametrize("change", [
    {"production_runtime": True}, {"paddle_worker_script": "other"},
    {"paddle_pipeline": "basic"}, {"paddle_pipeline": "structure"},
    {"resolved_ocr_acceleration_profile": "cpu"}, {"paddle_use_doc_unwarping": True},
    {"paddle_server_url": ""}, {"paddle_server_url": "http://remote:8119/v1"},
    {"paddle_pipeline_version": "v1"}, {"paddle_server_model_name": "other"},
])
async def test_other_clients_recycle_at_twenty_and_never_send_after_failed_exit(
    tmp_path: Path, change: dict[str, object],
) -> None:
    engine = _engine(_vl().model_copy(update=change))
    engine._ocr_count = 20
    with (
        patch.object(resources, "snapshot") as read,
        patch.object(engine, "_send_ocr_cmd", AsyncMock()) as send,
        patch.object(engine, "_restart_worker", side_effect=ProcessTerminationError(1)),
        pytest.raises(ProcessTerminationError),
    ):
        await engine.ocr(tmp_path / "b.png", tmp_path)
    read.assert_not_called()
    send.assert_not_awaited()
    assert engine._ocr_count == 20


async def test_monitor_never_confuses_another_process_and_waits_on_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from docrestore.ocr import paddle_recycling

    monkeypatch.setattr(sys, "platform", "linux")
    engine = _engine(_vl())
    engine._ocr_count = 24
    loop = asyncio.get_running_loop()
    started, release, left = asyncio.Event(), threading.Event(), threading.Event()

    def sample(rule: object, pid: int) -> str:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        left.set()
        return "defer"

    monkeypatch.setattr(paddle_recycling, "check_client", sample)
    with patch.object(engine, "_send_ocr_cmd", AsyncMock()) as send:
        task = asyncio.create_task(engine.ocr(tmp_path / "a.png", tmp_path))
        try:
            await asyncio.wait_for(started.wait(), 3)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert left.is_set()
        assert engine._ocr_count == 24

        def rotate(rule: object, pid: int) -> str:
            engine._worker_generation = object()
            return "defer"

        monkeypatch.setattr(paddle_recycling, "check_client", rotate)
        with pytest.raises(RuntimeError, match="工作进程发生变化"):
            await engine.ocr(tmp_path / "b.png", tmp_path)
    send.assert_not_awaited()
