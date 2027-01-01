# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""用可变显存和真实共享锁检验设备选择，不依赖测试机的 GPU。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, Mock

import cv2
import numpy as np
import pytest

from docrestore.models import Gap, MergedDocument
from docrestore.ocr import gpu_detect
from docrestore.ocr.engine_manager import EngineManager
from docrestore.ocr.gpu_detect import GPUInfo
from docrestore.pipeline import canvas_ocr
from docrestore.pipeline.config import (
    CanvasOCRConfig, OCRConfig, PIIConfig, PipelineConfig,
)
from docrestore.pipeline.leases import Ticket
from docrestore.pipeline.pipeline import Pipeline
from docrestore.supervisor.base import ProcessTerminationError
from tests.pipeline.test_canvas_ocr import _fake_preocr

_REAL_COMMAND = canvas_ocr._command
_REAL_PROBE = gpu_detect._probe_pynvml


class _Gate(asyncio.Lock):
    """确保断言确实发生在申请锁之后，不依赖线程调度速度。"""

    def __init__(self) -> None:
        super().__init__()
        self.queued = asyncio.Event()

    async def acquire(self) -> Literal[True]:
        if self.locked():
            self.queued.set()
        return await super().acquire()


class _Rig:
    def __init__(self, root: Path, patch: pytest.MonkeyPatch) -> None:
        self.lock = _Gate()
        self.cfg = OCRConfig(
            paddle_python=sys.executable, gpu_id="2",
            ocr_acceleration_profile="gpu_balanced",
            resolved_ocr_acceleration_profile="gpu_balanced",
        )
        self.manager = EngineManager(self.cfg, self.lock)
        self.card = GPUInfo(
            index="2", name="synthetic", memory_total_mb=12282,
            memory_free_mb=6349, compute_capability="8.9",
        )
        self.input = root / "in" / "one.png"
        self.input.parent.mkdir()
        self.output = root / "out"
        assert cv2.imwrite(str(self.input), np.full((80, 120, 3), 192, dtype=np.uint8))
        self.probes: list[bool] = []
        self.calls: list[tuple[str, bool]] = []
        self.reasons: list[str] = []
        self.device = CanvasOCRConfig()

        def probe() -> list[GPUInfo]:
            self.probes.append(self.lock.locked())
            return [self.card]

        async def command(
            args: list[str], log: Path, seconds: int, **kwargs: object,
        ) -> None:
            self.calls.append((args[args.index("--device") + 1], self.lock.locked()))
            if "--device-reason" in args:
                self.reasons.append(args[args.index("--device-reason") + 1])
            _fake_preocr(Path(args[2]), Path(args[3]))

        patch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
        patch.setattr(gpu_detect, "_probe_pynvml", probe)
        patch.setattr(gpu_detect, "_probe_nvidia_smi", probe)
        patch.setattr(canvas_ocr, "_command", command)

    async def submit(self) -> None:
        await canvas_ocr.prepare_canvas(
            [self.input], self.output, self.device,
            self.cfg, self.lock, self.manager,
        )


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Rig:
    return _Rig(tmp_path, monkeypatch)


async def test_current_memory_after_queue_does_not_mutate_recommendation(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = [rig.card.model_copy(update={"memory_free_mb": 10000})]
    monkeypatch.setattr(gpu_detect, "_cached", original)
    await rig.submit()
    async with rig.lock:
        queued = asyncio.create_task(rig.submit())
        await asyncio.wait_for(rig.lock.queued.wait(), 5)
        rig.card.memory_free_mb = 4095
    await queued
    rig.card.memory_free_mb = None
    await rig.submit()
    rig.card.memory_free_mb = 4096
    await rig.submit()
    assert rig.calls == [("gpu:2", True), ("cpu", False),
                         ("cpu", False), ("gpu:2", True)]
    assert rig.reasons == ["auto_gpu", "memory_low", "memory_unknown", "auto_gpu"]
    assert rig.probes == [True] * 4
    assert gpu_detect.list_gpus() is original


@pytest.mark.parametrize("profile", ["manual", "cpu", "cpu_structure", ""])
async def test_automatic_requires_authorized_profile(rig: _Rig, profile: str) -> None:
    rig.cfg.resolved_ocr_acceleration_profile = profile
    await rig.submit()
    assert rig.calls == [("cpu", False)]
    assert rig.reasons == ["profile_cpu"]
    assert not rig.probes


@pytest.mark.parametrize("device", ["cpu", "auto"])
async def test_rejected_while_probing_or_before_cpu_cannot_launch(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, device: str,
) -> None:
    rig.device.device = device

    def reject() -> list[GPUInfo]:
        monkeypatch.setattr(rig.manager, "_runtime_rejection_code", "TEST_RUNTIME")
        return [rig.card]

    if device == "cpu":
        await rig.manager.reject_runtime("TEST_RUNTIME")
    else:
        monkeypatch.setattr(gpu_detect, "_probe_pynvml", reject)
    with pytest.raises(RuntimeError, match="TEST_RUNTIME"):
        await rig.submit()
    assert not rig.calls


async def test_inventory_failure_never_authorizes_a_cached_card(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = Mock(nvmlDeviceGetCount=Mock(side_effect=OSError("unavailable")))
    monkeypatch.setitem(sys.modules, "pynvml", broken)
    monkeypatch.setattr(gpu_detect, "_probe_pynvml", _REAL_PROBE)
    monkeypatch.setattr(gpu_detect, "_probe_nvidia_smi", lambda: None)
    monkeypatch.setattr(gpu_detect, "_cached", [rig.card])
    await rig.submit()
    assert rig.calls == [("cpu", False)]
    assert rig.reasons == ["gpu_missing"]
    broken.nvmlShutdown.assert_called_once()


async def test_queued_gap_retry_cannot_swallow_failed_handover(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline = Pipeline(PipelineConfig(ocr=rig.cfg))
    engine = Mock(reocr_page=AsyncMock(return_value="source"))
    monkeypatch.setattr(rig.manager, "_engine", engine)
    pipeline.set_engine_manager(rig.manager)
    gap = Gap(after_image=rig.input.name, context_before="A", context_after="B")
    async with rig.lock:
        pending = asyncio.create_task(pipeline._fill_gaps(
            MergedDocument(markdown="A B"), [gap], {rig.input.name: rig.input},
            [rig.input.name], rig.lock, Mock(), lambda *a, **kw: None,
            pii_cfg=PIIConfig(enable=False),
            ocr_binding=pipeline._bind_ocr_engine(engine),
        ))
        await asyncio.wait_for(rig.lock.queued.wait(), 5)
        rig.manager._record_termination_failure(ProcessTerminationError(64))
    with pytest.raises(ProcessTerminationError):
        await pending
    engine.reocr_page.assert_not_awaited()


async def test_explicit_cpu_and_unavailable_gpu(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig.device.device = "cpu"
    await rig.submit()
    assert not rig.probes
    assert rig.reasons == ["explicit_cpu"]
    rig.device.device = "auto"
    rig.cfg.gpu_id = "1"
    await rig.submit()
    assert rig.reasons[-1] == "gpu_missing"
    rig.cfg.gpu_id = "2"
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1")
    await rig.submit()
    assert rig.reasons[-1] == "gpu_hidden"
    assert rig.calls == [("cpu", False)] * 3
    rig.device.device = "gpu:2"
    with pytest.raises(ValueError, match="GPU"):
        await rig.submit()
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES")
    rig.card.memory_free_mb = 50
    with pytest.raises(ValueError, match="显存"):
        await rig.submit()
    rig.card.memory_free_mb = 8000
    rig.cfg.gpu_id = "0"
    with pytest.raises(ValueError, match="GPU"):
        await rig.submit()
    assert len(rig.calls) == 3


async def test_unconfirmed_preprocessor_blocks_pending_inference(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """先排队单页和批量推理，再让前置清理失败，检查实际预测和后续接手。"""
    entered = asyncio.Event()
    release = asyncio.Event()
    rig.device.device = "gpu:2"

    async def fail(*args: object, **kwargs: object) -> None:
        assert rig.lock.locked()
        entered.set()
        await release.wait()
        raise ProcessTerminationError(42)

    monkeypatch.setattr(canvas_ocr, "_command", fail)
    engine = Mock(ocr=AsyncMock(), ocr_batch=AsyncMock(return_value=[Mock()]))
    monkeypatch.setattr(rig.manager, "_engine", engine)
    pipeline = Pipeline(PipelineConfig(ocr=rig.cfg))
    pipeline.set_engine_manager(rig.manager)
    first = asyncio.create_task(rig.submit())
    await asyncio.wait_for(entered.wait(), timeout=5)
    pending = [
        asyncio.create_task(pipeline._run_ocr_pages(
            pipeline._bind_ocr_engine(engine), [rig.input], rig.output, rig.lock,
            use_batch=batch,
        ))
        for batch in [True, False]
    ]
    await asyncio.sleep(0)
    assert all(not task.done() for task in pending)
    release.set()
    results = await asyncio.gather(first, *pending, return_exceptions=True)
    assert all(isinstance(r, ProcessTerminationError) for r in results)
    engine.ocr.assert_not_awaited()
    engine.ocr_batch.assert_not_awaited()
    assert not rig.lock.locked()
    assert not rig.manager.is_ready
    with pytest.raises(ProcessTerminationError):
        await rig.manager.ensure(rig.cfg)
    with pytest.raises(ProcessTerminationError):
        await rig.manager.release_for_inference()


@pytest.mark.parametrize("production", [False, True])
@pytest.mark.parametrize(("device", "logical", "mask"), [
    ("gpu:2", "gpu:0", "2"), ("cpu", "cpu", ""),
])
async def test_only_selected_card_is_passed_to_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    device: str, logical: str, mask: str, production: bool,
) -> None:
    if production:
        monkeypatch.setenv("DOCRESTORE_RUNTIME_PREFIX", str(tmp_path))
    else:
        monkeypatch.delenv("DOCRESTORE_RUNTIME_PREFIX", raising=False)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "2,1")
    log = tmp_path / "worker.log"
    command = [
        sys.executable, "-c",
        "import json, os, sys\n"
        "print(json.dumps([sys.argv[-1], os.environ['CUDA_VISIBLE_DEVICES'], "
        "os.environ['CUDA_DEVICE_ORDER']]))",
        "--device", device,
    ]
    await canvas_ocr._command(command, log, 10)
    assert json.loads(log.read_bytes()) == [logical, mask, "PCI_BUS_ID"]
    assert command[-1] == device


@pytest.mark.parametrize("confirmed", [True, False])
async def test_cancel_keeps_gpu_until_supervisor_returns(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, confirmed: bool,
) -> None:
    waiting = asyncio.Event()
    closing = asyncio.Event()
    stopped = asyncio.Event()

    async def wait() -> int:
        waiting.set()
        await asyncio.Future[None]()
        return 0

    async def terminate(*args: object, **kwargs: object) -> None:
        closing.set()
        await stopped.wait()
        if not confirmed:
            raise ProcessTerminationError(63)

    supervisor = Mock(
        spawn=AsyncMock(return_value=Mock(stdin=None, wait=wait)),
        terminate_tree=terminate,
    )
    monkeypatch.setattr(canvas_ocr, "default_supervisor", lambda: supervisor)
    monkeypatch.setattr(canvas_ocr, "_command", _REAL_COMMAND)
    first = asyncio.create_task(rig.submit())
    await asyncio.wait_for(waiting.wait(), 5)
    first.cancel()
    await asyncio.wait_for(closing.wait(), 5)
    first.cancel()
    engine = Mock(ocr=AsyncMock())
    monkeypatch.setattr(rig.manager, "_engine", engine)
    pipeline = Pipeline(PipelineConfig(ocr=rig.cfg))
    pipeline.set_engine_manager(rig.manager)
    blocked = asyncio.Event()
    ready = rig.manager.leases._ready

    def observe(ticket: Ticket) -> bool:
        result = ready(ticket)
        if not result:
            blocked.set()
        return result

    monkeypatch.setattr(rig.manager.leases, "_ready", observe)
    pending = asyncio.create_task(pipeline._run_ocr_pages(
        pipeline._bind_ocr_engine(engine), [rig.input], rig.output, None,
    ))
    # 新请求先排阶段许可，直到旧子树退出才能进入设备锁。
    await asyncio.wait_for(blocked.wait(), 5)
    assert rig.manager.leases.queued == 1
    assert not rig.lock.queued.is_set()
    assert not pending.done()
    assert not first.done()
    assert rig.lock.locked()
    stopped.set()
    if confirmed:
        with pytest.raises(asyncio.CancelledError):
            await first
        await pending
        engine.ocr.assert_awaited_once()
    else:
        for job in (first, pending):
            with pytest.raises(ProcessTerminationError):
                await job
        engine.ocr.assert_not_awaited()
    assert not rig.lock.locked()
    assert not rig.manager.leases.active
    assert not rig.manager.leases.queued
    supervisor.spawn.assert_awaited_once()


async def test_cancel_before_acquisition_does_not_probe_or_spawn(rig: _Rig) -> None:
    async with rig.lock:
        queued = asyncio.create_task(rig.submit())
        await asyncio.wait_for(rig.lock.queued.wait(), 5)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert rig.lock.locked()
    assert not rig.calls
    assert not rig.probes
    await rig.submit()
    assert rig.calls == [("gpu:2", True)]


async def test_unmanaged_or_wrong_lock_never_allows_unsupervised_gpu(rig: _Rig) -> None:
    async with canvas_ocr._canvas_device("auto", rig.cfg, None, None) as selected:
        assert selected == ("cpu", "unmanaged_cpu")
    with pytest.raises(ValueError, match="共享 GPU 锁"):
        async with canvas_ocr._canvas_device("gpu:2", rig.cfg, rig.lock, None):
            pytest.fail("无受管引擎时不能执行显式 GPU 前置")
    with pytest.raises(ValueError, match="共享 GPU 锁"):
        async with canvas_ocr._canvas_device(
            "auto", rig.cfg, asyncio.Lock(), rig.manager,
        ):
            pytest.fail("不能用另一把锁规避 GPU 互斥")
    assert not rig.probes
    async with canvas_ocr._canvas_device(
        "auto", rig.cfg, None, rig.manager,
    ) as selected:
        assert selected == ("gpu:2", "auto_gpu")
        assert rig.lock.locked()
    assert rig.probes == [True]


async def test_runtime_rejection_while_queued_blocks_admission(rig: _Rig) -> None:
    async with rig.lock:
        pending = asyncio.create_task(rig.submit())
        await asyncio.wait_for(rig.lock.queued.wait(), 5)
        reject = asyncio.create_task(rig.manager.reject_runtime("TEST_RUNTIME"))
        await asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="TEST_RUNTIME"):
        await pending
    await reject
    assert not rig.calls
    assert not rig.probes
