# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""单册照片按已固定的页序和资源上限交接。只在前一批被接走后再预取一批。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from docrestore.canvas import layout_cache
from docrestore.ocr.engine_manager import EngineManager
from docrestore.pipeline import canvas_ocr as canvas
from docrestore.pipeline import canvas_timing, photo_timing, resources
from docrestore.pipeline.config import OCRConfig
from docrestore.pipeline.page_cache import canvas_candidate_name
from docrestore.pipeline.resources import Stage
from docrestore.processing.ppvl_evidence import PageEvidence
from docrestore.supervisor.base import ProcessTerminationError
from docrestore.utils.async_lifecycle import finish_before_cancel

_MIB = 1 << 20


@dataclass(frozen=True, slots=True)
class Batch:
    offset: int
    images: list[Path]
    pixels: int
    encoded: int

    @property
    def scratch(self) -> int:
        # 画布、裁图、插图等中间文件按批留余量，已完成的产物由磁盘实余量扣除。
        return self.pixels * 12 + self.encoded + 32 * _MIB

    def check(self, root: Path) -> None:
        _, memory = resources._host_capacity()
        if memory is None or memory < 2048:
            raise ValueError("分批画布无法确认足够的可用内存")
        if self.scratch + 512 * _MIB > shutil.disk_usage(root).free:
            raise ValueError("分批画布临时空间不足")


def batches(source: Path, images: list[Path], limit: int) -> list[Batch]:
    """按原始尺寸收费。CPU 同时只解码一页，单批至多四张 48 MP。"""
    if type(limit) is not int or not 1 <= limit <= 4:
        raise ValueError("画布交接页数越界")
    result: list[Batch] = []
    ceiling = shutil.disk_usage(source).free - 512 * _MIB
    for i, image in enumerate(images):
        path = source / image.name
        size = path.stat().st_size
        with Image.open(path) as photo:
            pixels = photo.width * photo.height
        current = Batch(i, [image], pixels, size)
        if pixels > 50_000_000 or size > 64 * _MIB or current.scratch > ceiling:
            raise ValueError("单页超出分批画布资源预算，请核对输入或使用整册路径")
        if result and len(result[-1].images) < limit:
            last = result[-1]
            joined = Batch(last.offset, [*last.images, image], last.pixels + pixels,
                           last.encoded + size)
            if (joined.pixels <= 192_000_000 and joined.encoded <= 192 * _MIB
                    and joined.scratch <= ceiling):
                result[-1] = joined
                continue
        result.append(current)
    return result


@dataclass(frozen=True)
class _Part:
    root: Path
    digest: str
    ready_ns: int


def _move_files(part: Path, preocr: Path) -> None:
    """同一文件系统内移交本批落盘产物。历史页、符号链接和覆盖均不允许。"""
    for path in sorted(part.rglob("*")):
        relative = path.relative_to(part)
        if relative.parts[0] in {".prepared", ".worker", "manifest.json"}:
            continue
        dest = preocr / relative
        if path.is_symlink() or dest.is_symlink():
            raise ValueError("画布批次路径异常")
        if path.is_dir():
            dest.mkdir(mode=0o700, exist_ok=True)
        elif path.is_file() and not dest.exists():
            path.rename(dest)
        else:
            raise ValueError("画布批次文件冲突")


class Handoff:
    """唯一消费者驱动。运行中的前置任务不等待主识别从队列取走结果。"""

    def __init__(
        self, hashes: dict[Path, str], source: Path, preocr: Path,
        isolated: set[str], command: list[str], limit: int, timeout: int,
        requested: str, ocr: OCRConfig, gpu_lock: asyncio.Lock | None,
        manager: EngineManager | None, report: Callable[[int, int], None] | None,
        reuse: bool,
    ) -> None:
        self.source, self.preocr, self.hashes = source, preocr, hashes
        self.inputs = {
            p: preocr / canvas_candidate_name(p, isolated=p.name in isolated)
            for p in hashes
        }
        if len({p.name.casefold() for p in self.inputs.values()}) != len(hashes):
            raise ValueError("画布交接身份冲突")
        self.plan = batches(source, list(hashes), limit)
        self.command, self.timeout = command, timeout
        self.requested, self.ocr = requested, ocr
        self.manager, self.gpu_lock, self.report = manager, gpu_lock, report
        self.version = layout_cache.version(preocr.parent.parent) if reuse else None
        self.header: dict[str, Any] | None = None
        self.pages: list[dict[str, Any]] = []
        self.device: str | None = None
        self.pending: asyncio.Task[_Part] | None = None
        self.digest: str | None = None
        self.next_batch = 0
        self.sealed = False
        preocr.mkdir(mode=0o700)

    def groups(
        self, output: Path, size: int,
    ) -> Iterator[tuple[Path, list[tuple[int, Path]]]]:
        """不让一个主识别请求跨过尚未核实的交接边界。"""
        for batch in self.plan:
            numbered = list(enumerate(batch.images, batch.offset))
            for i in range(0, len(numbered), size):
                yield output, numbered[i:i + size]

    def committed(self) -> str | None:
        if not self.sealed or not self.digest or self.pending is not None:
            raise ValueError("分批画布未完成，不能提交")
        if canvas._sha(self.preocr / "manifest.json") != self.digest:
            raise ValueError("交接后画布清单发生变化")
        return self.digest if self.version is not None else None

    async def close(self) -> None:
        """无论上游还是主识别先失败，都要等唯一预取者及其进程组退出。"""
        if self.pending is None:
            return
        task, self.pending = self.pending, None
        if not task.done():
            task.cancel()

        async def drain() -> None:
            try:
                await task
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise

        primary = sys.exception()
        try:
            await finish_before_cancel(drain(), propagate=(ProcessTerminationError,))
        except ProcessTerminationError:
            raise
        except (Exception, asyncio.CancelledError):
            # 调用者在 finally 收尾，主识别进程尚未确认退出时必须保留其终止信号。
            if not isinstance(primary, ProcessTerminationError):
                raise

    def _check_device(self, selected: tuple[str, str]) -> None:
        device, reason = selected
        if self.device is not None and self.device != device:
            raise ValueError("画布批间设备准入发生变化")
        self.device = device
        if book := photo_timing.current():
            book.selection(device, reason)

    async def _prepare(
        self, batch: Batch, target: Path, command: list[str],
    ) -> bool:
        async with canvas.canvas_host(self.manager, Stage.LAYOUT):
            await asyncio.to_thread(batch.check, self.source)
            selection = target.with_suffix(".json")
            selection.write_text(json.dumps({
                "names": [p.name for p in batch.images], "version": self.version,
            }), encoding="utf-8")
            command.extend(("--batch", str(selection)))
            photo_timing.status("prepare")
            await canvas._command(
                [*command, "--step", "prepare"], target.with_suffix(".prepare.log"),
                self.timeout,
            )
            receipt = await asyncio.to_thread((target / ".prepared").read_bytes)
            command.extend(("--receipt", hashlib.sha256(receipt).hexdigest()))
            plan = json.loads(receipt)["plan"]
            return plan is not None and len(plan["expected"]) == len(batch.images)

    async def _layout(
        self, command: list[str], target: Path, batch: Batch,
        reader: canvas_timing.Reader | None, possible_hit: bool,
    ) -> list[str]:
        def progress(n: int, _total: int) -> None:
            if self.report:
                self.report(batch.offset + n, len(self.hashes))

        path = target.with_suffix(".progress.json")
        watch = canvas._ProgressWatch(
            path, len(batch.images), progress, reader, batch.offset, final=False,
        )

        async def execute(step: str, selection: tuple[str, str]) -> list[str]:
            device, reason = selection
            selected = [*command, "--device", device, "--device-reason", reason]
            await canvas._command(
                [*selected, "--step", step, "--progress-file", str(path)],
                target.with_suffix(f".{step}.log"), self.timeout, progress=watch,
            )
            if step != "verify" or not (target / ".worker/.miss").exists():
                reply = await asyncio.to_thread(
                    canvas._sha, target / ".worker/.received",
                )
                selected.extend(("--reply", reply))
            return selected

        if possible_hit:
            # 先确定与权重绑定的设备，释放计算许可后只允许运行无推理的核对进程。
            async with canvas._canvas_device(
                self.requested, self.ocr, self.gpu_lock, self.manager,
            ) as selection:
                self._check_device(selection)
            async with canvas.canvas_host(self.manager, Stage.LAYOUT):
                command_hit = await execute("verify", selection)
                if not (target / ".worker/.miss").exists():
                    return command_hit
        async with canvas._canvas_device(
            self.requested, self.ocr, self.gpu_lock, self.manager,
        ) as selection:
            self._check_device(selection)
            return await execute("infer", selection)

    async def _produce(self, batch: Batch, lock: asyncio.Lock) -> _Part:
        target = self.preocr.parent / f"part-{batch.offset}"
        command = self.command.copy()
        command[3] = str(target)
        async with (
            nullcontext() if self.manager is not None
            else photo_timing.lock(lock, "canvas")
        ):
            with canvas_timing.observe(
                command, target.with_suffix(".activity"), batch.images,
                offset=batch.offset,
            ) as reader, photo_timing.span(
                "preprocess", first=batch.offset + 1, pages=len(batch.images),
                pixels=batch.pixels, encoded=batch.encoded, scratch=batch.scratch,
            ):
                maybe = await self._prepare(batch, target, command)
                selected = await self._layout(command, target, batch, reader, maybe)
                async with canvas.canvas_host(self.manager, Stage.LAYOUT):
                    photo_timing.status("crop")
                    await canvas._command(
                        [*selected, "--step", "crop"], target.with_suffix(".crop.log"),
                        self.timeout,
                    )
                    if reader:
                        await reader.poll(final=True)
                    digest = await asyncio.to_thread(
                        canvas._sha, target / "manifest.json",
                    )
        return _Part(target, digest, time.monotonic_ns())

    def _take(self, part: _Part, batch: Batch) -> None:
        """只移交同时匹配来源、底图、模型和候选的整批。整册清单由消费者单写。"""
        raw = (part.root / "manifest.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != part.digest:
            raise ValueError("批次清单在移交期间发生变化")
        manifest = canvas._Manifest.model_validate_json(raw)
        header = json.loads(raw)
        entries = header.pop("pages")
        if (not header.get("worker") or not header.get("guard_layout_v3")
                or bool(manifest.layout_scope) != (self.version is not None)
                or (self.header is not None and self.header != header)):
            raise ValueError("画布批间设备、模型或配置不一致")
        prepared = canvas._inputs(batch.images, self.hashes, part.root, manifest)
        if len(self.pages) != batch.offset:
            raise ValueError("画布页序异常")
        for original, page in zip(batch.images, manifest.pages, strict=True):
            evidence = canvas._candidate(part.root, page.layout_evidence).read_bytes()
            if (page.source != str(self.source / original.name)
                    or canvas._sha(original) != self.hashes[original]
                    or canvas._sha(self.source / original.name) != self.hashes[original]
                    or prepared[original] != part.root / self.inputs[original].name
                    or canvas._sha(canvas._candidate(part.root, page.preprocess_image))
                    != page.preprocess_image_sha256
                    or hashlib.sha256(evidence).hexdigest()
                    != page.layout_evidence_sha256
                    or PageEvidence.model_validate_json(evidence).input_sha256
                    != page.preprocess_image_sha256):
                raise ValueError("画布交接来源、顺序或证据不一致")
        final = self.preocr / "manifest.json"
        if self.digest and canvas._sha(final) != self.digest:
            raise ValueError("既有画布清单发生变化")
        _move_files(part.root, self.preocr)
        self.pages.extend(entries)
        self.header = header
        data = json.dumps(
            {**header, "pages": self.pages}, ensure_ascii=False, indent=2,
        ).encode()
        pending = self.preocr / ".pending"
        with pending.open("xb") as stream:
            stream.write(data)
        pending.replace(final)
        self.digest = hashlib.sha256(data).hexdigest()
        shutil.rmtree(part.root)

    async def ready(self, index: int, lock: asyncio.Lock) -> None:
        if index < len(self.pages):
            return
        if index != len(self.pages) or self.next_batch >= len(self.plan):
            raise ValueError("画布交接页序不连续")
        batch = self.plan[self.next_batch]
        with photo_timing.span("handoff_wait", first=index + 1):
            if self.pending is None:
                part = await self._produce(batch, lock)
            else:
                task, self.pending = self.pending, None
                part = await task
        photo_timing.record(
            "backpressure", part.ready_ns, time.monotonic_ns(), "ok", first=index + 1,
        )
        photo_timing.status("handoff")
        async with canvas.canvas_host(self.manager, Stage.LAYOUT):
            with photo_timing.span("handoff", first=index + 1, pages=len(batch.images)):
                await finish_before_cancel(asyncio.to_thread(self._take, part, batch))
        self.next_batch += 1
        if self.next_batch < len(self.plan):
            self.pending = asyncio.create_task(
                self._produce(self.plan[self.next_batch], lock), name="canvas-prefetch",
            )
        elif self.version is not None:
            canvas_timing.check_cache([page.get("layout_cache") for page in self.pages])

    def seal(self) -> None:
        """主识别消费完所有页后才允许下游收尾。"""
        if (len(self.pages) != len(self.hashes) or self.next_batch != len(self.plan)
                or self.pending is not None or not self.digest):
            raise ValueError("分批画布不完整")
        if (canvas._sha(self.preocr / "manifest.json") != self.digest
                or canvas._inputs(list(self.hashes), self.hashes, self.preocr)
                != self.inputs or any(
                    canvas._sha(p) != sha or canvas._sha(self.source / p.name) != sha
                    for p, sha in self.hashes.items()
                )):
            raise ValueError("分批画布收尾时来源或候选发生变化")
        self.sealed = True
