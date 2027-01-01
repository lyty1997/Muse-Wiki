# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""四种任务共享真实调度器。测试只替代设备、神经网络、服务控制和传输。"""

from __future__ import annotations

import asyncio
import hashlib
import re
import sys
import time
from collections import Counter, defaultdict
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import cv2
import pytest

from docrestore.canvas import paddle_worker
from docrestore.llm.cache import LLMCache
from docrestore.models import PageOCR
from docrestore.ocr import engine_manager, hardware_profile
from docrestore.ocr.gpu_detect import GPUInfo
from docrestore.ocr.paddle_ocr import PaddleOCREngine
from docrestore.pipeline import canvas_ocr, llama_swap
from docrestore.pipeline.config import LLMConfig, OCRConfig
from docrestore.pipeline.objectives import Preferences
from docrestore.pipeline.scheduler import PipelineScheduler
from docrestore.pipeline.task_manager import Task
from docrestore.storage.base import StorageArea
from tests.pipeline.test_canvas_reuse import _Calls, _photo
from tests.pipeline.test_code_crop_geometry import _BasicLineEngine
from tests.support.llm_slot import bind_slot, bind_unit

from .reader import Reader


class Controlled:
    """用来源像素编码工作量，另从请求、轮换与工作进程观测，不按策略名推断。"""

    def __init__(
        self, root: Path, patch: pytest.MonkeyPatch, *, handoff: int = 0,
    ) -> None:
        self.root = root
        self.patch = patch
        self.job = ContextVar("fixture_job", default="unbound")
        self.inputs: dict[str, list[int]] = {}
        self.folders: dict[str, str] = {}
        self.service = root / "service"
        fixtures = root / "fixtures"
        fixtures.mkdir()
        self.photo = _Calls(fixtures, patch)
        self.pipe = self.photo.pipeline
        self.scheduler = PipelineScheduler()
        cfg = self.pipe.config
        cfg.profiling_enable = True
        cfg.ocr.gpu_id = "0"
        cfg.ocr.ocr_acceleration_profile = "gpu_balanced"
        cfg.ocr.resolved_ocr_acceleration_profile = "gpu_balanced"
        cfg.scheduling = Preferences(
            handoff_pages=handoff, rotation="batch", gap_pages=4,
        )
        cfg.llm = LLMConfig(enable_refine=True, enable_final_refine=True,
                            enable_prediction=True, enable_gap_fill=False)
        self.manager = engine_manager.EngineManager(cfg.ocr, self.scheduler.gpu_lock)
        self.pipe.set_engine_manager(self.manager)
        self.pipe.set_llm_semaphore(self.scheduler.llm_semaphore)
        self.swap = llama_swap.LlamaSwap(self.manager, "same-card")
        self.pipe.llama_swap = self.swap
        self.active = False
        self.loaded = False
        self.serving = False
        self.events: list[tuple[str, str]] = []
        self.requests: list[tuple[str, str, str]] = []
        self.hits: dict[str, Counter[str]] = defaultdict(Counter)
        self.selected: list[tuple[str, str, str]] = []
        self.steps: list[tuple[str, str]] = []
        self.generations: list[PaddleOCREngine] = []
        self.cli = asyncio.Lock()
        self.command = canvas_ocr._command
        self.block: tuple[str, str] | None = None
        self.block_ordinal = 1
        self.signals: dict[tuple[str, str], asyncio.Event] = defaultdict(asyncio.Event)
        self.crops: dict[str, dict[str, dict[str, int]]] = {}
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()
        self.gaps = False
        self.reocr: list[int] = []
        self.retry = False
        self.recovered = 0
        self.errors: list[str] = []
        patch.setenv("DOCRESTORE_LLM_TIMING_LOG", "")
        sdk = SimpleNamespace(acompletion=self.transport)
        patch.setitem(sys.modules, "litellm", sdk)
        patch.setitem(sys.modules, "paddle", SimpleNamespace(device=SimpleNamespace(
            is_compiled_with_cuda=lambda: True,
            cuda=SimpleNamespace(device_count=lambda: 1),
        )))
        patch.setattr(engine_manager, "_lookup_gpu_name", lambda *a, **kw: "synthetic")
        patch.setattr(engine_manager, "create_engine", self.create)
        patch.setattr(self.manager, "_start_ppocr_server", self.start)
        patch.setattr(self.manager, "_stop_ppocr_server", self.stop)
        patch.setattr(canvas_ocr, "_command", self.execute)
        # 本机替身只有物理 0 → 逻辑 0。真实子进程的重映射另由 test_canvas_device 验证。
        patch.setenv("CUDA_VISIBLE_DEVICES", "0")
        self.card = GPUInfo(
            index="0", name="synthetic", memory_total_mb=12282,
            memory_free_mb=6400, compute_capability="8.9",
        )
        patch.setattr(hardware_profile, "current_gpus", lambda: [self.card])

        def model(models: object, device: str, stack: object) -> object:
            self.photo.loads.append(device)
            runtime = SimpleNamespace(device=device)
            return SimpleNamespace(paddlex_pipeline=runtime, paddlex_predictor=runtime)

        patch.setattr(paddle_worker, "_structure_model", model)
        patch.setattr(paddle_worker, "_guard_model", model)
        patch.setattr(llama_swap, "_control", self.control)
        patch.setattr(llama_swap, "_ready", AsyncMock())
        bind_unit(patch)
        bind_slot(patch)
        self.watch_cache(patch, "segment")
        self.watch_cache(patch, "final")

    def watch_cache(self, patch: pytest.MonkeyPatch, kind: str) -> None:
        method = "get_" + kind
        get = getattr(LLMCache, method)

        def observed(cache: LLMCache, **kw: Any) -> Any:
            result = get(cache, **kw)
            if result is not None:
                self.hits[self.job.get()][kind] += 1
                self.mark("hit-" + kind)
            return result

        patch.setattr(LLMCache, method, observed)

    def mark(self, name: str) -> None:
        self.events.append((self.job.get(), name))

    def require(self, ok: bool, cause: str) -> None:
        # 管线允许精修失败后保留原文。测试断言不能被这条恢复路径吞掉。
        if not ok:
            self.errors.append(cause)
            raise AssertionError(cause)

    async def checkpoint(self, name: str) -> None:
        self.mark(name)
        key = self.job.get(), name
        self.signals[key].set()
        if self.block == key and self.events.count(key) == self.block_ordinal:
            self.waiting.set()
            await self.release.wait()

    async def start(self, config: OCRConfig, *a: Any, **kw: Any) -> None:
        self.require(not self.loaded and self.manager.gpu_lock.locked(), "服务切换越权")
        self.manager._ppocr_server_proc = SimpleNamespace(returncode=None)  # type: ignore[assignment]
        self.manager._ppocr_server_config = config
        self.mark("server+")

    async def stop(self) -> None:
        if self.manager._ppocr_server_proc is not None:
            self.manager._ppocr_server_proc = None
            self.manager._ppocr_server_config = None
            self.mark("server-")

    def create(self, model: str, cfg: OCRConfig, *a: Any, **kw: Any) -> PaddleOCREngine:
        self.require(not self.loaded and self.manager.gpu_lock.locked(), "未独占设备")
        engine = PaddleOCREngine(cfg)
        engine._geometry_runtime_fingerprint = "synthetic"
        self.generations.append(engine)

        async def init(**kwargs: object) -> None:
            self.mark("ocr+")
            engine._ready = True
            engine._worker_generation = object()
            engine._ocr_count = 0
            engine._process = SimpleNamespace(returncode=None)  # type: ignore[assignment]

        async def close(**kwargs: object) -> None:
            self.require(not self.active, "在途调用被卸载")
            self.mark("ocr-")
            engine._ready = False
            engine._process = None

        async def reply(command: dict[str, object]) -> dict[str, object]:
            self.require(self.manager.engine is engine, "调用已退役实例")
            self.require(not self.active and not self.loaded, "主识别与轮换冲突")
            self.require(self.manager.gpu_lock.locked(), "主识别未持有许可")
            self.active = True
            try:
                await self.checkpoint("vl")
                before = time.monotonic_ns()
                result = await self.photo._reply(
                    Path(str(command["image_path"])), Path(str(command["output_dir"])),
                )
                if command.get("execution_timing"):
                    result["execution"] = {
                        "start": before, "stop": time.monotonic_ns(),
                        "device": "gpu:0", "ordinal": 0,
                    }
                return result
            finally:
                self.active = False

        self.patch.setattr(engine, "initialize", init)
        self.patch.setattr(engine, "shutdown", close)
        self.patch.setattr(engine, "_send_command", reply)
        if cfg.paddle_pipeline == "basic":
            async def basic(image_path: Path, output_dir: Path) -> PageOCR:
                self.require(self.manager.engine is engine, "代码调用退役实例")
                self.require(self.manager.gpu_lock.locked() and not self.loaded,
                             "代码识别未独占设备")
                await self.checkpoint("basic")
                return await _BasicLineEngine().ocr(image_path, output_dir)

            self.patch.setattr(engine, "ocr", basic)
        if self.gaps:
            self.patch.setattr(engine, "reocr_page", self.reread, raising=False)
        return engine

    async def reread(self, path: Path, *, expected_sha256: str) -> str:
        self.require(hashlib.sha256(path.read_bytes()).hexdigest() == expected_sha256,
                     "复识来源错位")
        self.require(self.manager.gpu_lock.locked() and not self.loaded, "复识越权")
        await self.checkpoint("reread")
        pixels = cv2.imread(str(path))
        assert pixels is not None
        level = int(pixels[0, 0, 0])
        self.reocr.append(level)
        return f"Supplement {level} mg."

    async def execute(self, args: list[str], *a: Any, **kw: Any) -> None:
        if Path(args[1]).name == "preprocess.py":
            stage = args[args.index("--step") + 1] if "--step" in args else "infer"
        else:
            stage = "audit"
        self.steps.append((self.job.get(), stage))
        if stage == "infer":
            device = args[args.index("--device") + 1]
            reason = args[args.index("--device-reason") + 1]
            self.selected.append((self.job.get(), device, reason))
            if device != "cpu":
                self.require(not self.active and not self.loaded, "前置与同卡推理相撞")
                self.require(self.manager.gpu_lock.locked(), "前置无设备许可")
        await self.checkpoint(stage)
        # 仅同进程调用两个 CLI 的 sys.argv 需要串行化。观察点在临界区外。
        async with self.cli:
            await self.command(args, *a, **kw)

    async def control(self, action: str, *args: object) -> None:
        self.require(not self.active and self.manager.engine is None, "误停或抢占")
        self.require(not self.serving, "尚在精修时卸载")
        self.require(action in ("start", "stop"), "未知控制动作")
        self.require((action == "start") != self.loaded, "重复启停")
        self.loaded = action == "start"
        self.mark(action)

    async def transport(self, **kw: Any) -> SimpleNamespace:
        """仅 SDK 传输为替身，重试必须仍有额度，逐次进入最终消息检查。"""
        if self.job.get() == "A":
            self.require(not self.serving, "同卡单槽并发")
            self.serving = True
            try:
                return await self.send(**kw)
            finally:
                self.serving = False
        try:
            return await self.send(**kw)
        except ConnectionError:
            self.require(kw["num_retries"] >= 1, "请求未配置可恢复重试")
            self.mark("transport-retry")
            self.recovered += 1
            await asyncio.sleep(0)
            return await self.send(**kw)

    def check_destination(self, kw: dict[str, Any]) -> None:
        name = self.job.get()
        model = str(kw["model"])
        if name == "A":
            self.require(model == "openai/same-card" and self.loaded
                         and self.manager.engine is None and not self.active
                         and kw["base_url"] == llama_swap.BASE,
                         "同卡执行身份或互斥失败")
        elif name == "C":
            self.require(model == "cloud-test" and not kw.get("base_url"),
                         "云端配置串用")
        elif name == "D":
            self.require(model == "openai/independent"
                         and kw["base_url"] == "http://127.0.0.1:19101/v1",
                         "独立端点串用")
        else:
            self.require(False, "未授权精修")

    async def send(self, **kw: Any) -> SimpleNamespace:
        name = self.job.get()
        self.check_destination(kw)
        user = kw["messages"][-1]["content"]
        kind = "segment" if "---正文开始---" in user else "final"
        if "## 缺口信息" in user:
            kind = "gap"
            text = re.findall(r"Supplement \d+ mg\.", user)[0]
        else:
            label = "正文" if kind == "segment" else "文档"
            text = user.split("---" + label + "开始---\n", 1)[1].split(
                "\n---" + label + "结束---", 1,
            )[0]
            self.require(bool(text), "空精修")
            if "prediction" in kw:
                self.require(kw["prediction"]["content"] == text, "预测与正文不一致")
        self.requests.append((name, kind, text))
        await self.checkpoint(kind)
        if self.retry and name == "C" and not self.recovered:
            self.mark("transport-error")
            raise ConnectionError("受控的首次传输失败")
        if self.gaps and name == "A" and kind == "segment":
            for page in (1, 2, 3):
                marker = f"p{page:02d}.png"
                if marker in text:
                    text += (f'\n<!-- GAP: after_image={marker}, '
                             'context_before="left", context_after="right" -->')
        if kind == "final":
            text = text.replace("Measured reading", "**Measured** reading")
        message = SimpleNamespace(content=text)
        choice = SimpleNamespace(message=message, finish_reason="stop")
        return SimpleNamespace(choices=[choice])

    def source(self, name: str, levels: list[int]) -> None:
        folder = self.root / name
        folder.mkdir(exist_ok=True)
        self.inputs[name] = levels.copy()
        for index, level in enumerate(levels, 1):
            _photo(folder / f"p{index:02d}.png", level)

    def payload(self, name: str) -> dict[str, object]:
        llm: dict[str, object]
        if name == "A":
            llm = {"llama_swap": True, "provider": "local", "model": "same-card"}
        elif name == "C":
            llm = {"provider": "cloud", "model": "cloud-test"}
        elif name == "D":
            llm = {"provider": "local", "model": "openai/independent",
                   "api_base": "http://127.0.0.1:19101/v1"}
        else:
            llm = {"enable_refine": False}
        destination = self.service / StorageArea.OUTPUTS.value
        return {"image_dir": str(self.root / name), "llm": llm,
                "crop_boxes": self.crops.get(name),
                "output_dir": str(destination / self.folders.get(name, name))}

    async def submit(
        self, reader: Reader, name: str, **options: object,
    ) -> tuple[Task, float]:
        token = self.job.set(name)
        try:
            self.mark("post")
            return await reader.submit(self.payload(name) | options)
        finally:
            self.job.reset(token)

    def reset(self) -> None:
        assert not self.errors
        self.requests.clear()
        self.events.clear()
        self.signals.clear()
        self.waiting.clear()
        self.release.clear()
        self.steps.clear()
        self.selected.clear()
        self.hits.clear()
        for calls in (self.photo.pp, self.photo.guard, self.photo.vl):
            calls.clear()
        self.photo.loads.clear()

    async def close(self) -> None:
        self.release.set()
        await self.manager.shutdown()
        assert not self.errors
        assert not self.active
        assert not self.loaded
        assert not self.serving
        assert all(not engine.is_ready for engine in self.generations)
        assert not self.scheduler.leases.active
        assert not self.scheduler.leases.queued
        assert not self.scheduler.gpu_lock.locked()
