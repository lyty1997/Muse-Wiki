# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""固定同一合成输入，核对交接时机、独立证据、归并、写者和复用资格。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import cv2
import pytest

from docrestore.canvas import paddle_worker
from docrestore.ocr.base import private_ocr_write_scope
from docrestore.ocr.engine_manager import EngineManager, gpu_operation
from docrestore.ocr.paddle_ocr import PaddleOCREngine
from docrestore.output import geometry_reference
from docrestore.pipeline import canvas_ocr, photo_handoff, resources
from docrestore.pipeline.config import CanvasOCRConfig
from docrestore.pipeline.pipeline import ImageOverrides
from docrestore.pipeline.quality_report import document_delivery_ready
from docrestore.supervisor.base import ProcessTerminationError
from tests.pipeline.test_canvas_reuse import _Calls, _photo

_LEVELS = [71, 86, 98, 112, 123]


@pytest.fixture
def volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Calls:
    monkeypatch.setattr(resources, "_host_capacity", lambda: (8, 8192))
    book = _Calls(tmp_path, monkeypatch)
    for name, value in zip(("u", "v", "z"), _LEVELS[2:], strict=True):
        _photo(book.source / f"{name}.png", value)
    book.boxes[book.source / "v.png"] = (9, 5, 90, 70)
    return book


async def _run(
    book: _Calls, *, count: int | None, calls: list[int],
) -> tuple[bytes, Any]:
    book.config.canvas_ocr.handoff_pages = count
    book.pp.clear()
    book.guard.clear()
    book.vl.clear()
    result = await book.pipeline.process_many(
        book.source, book.output, overrides=ImageOverrides(frozenset(), book.boxes),
    )
    assert not result.error
    assert book.pp == book.guard == book.vl == calls
    final = result.output_path.read_bytes()
    ready = json.loads(book.marker.read_bytes())
    preocr = book.marker.parent / ready["run"] / "preocr"
    manifest = (preocr / "manifest.json").read_bytes()
    assert hashlib.sha256(manifest).hexdigest() == ready["digest"]
    info = json.loads(book.reports[-1].read_bytes())
    assert info["final_sha256"] == hashlib.sha256(final).hexdigest()
    names = sorted(p.name for p in book.source.iterdir())
    assert [p["page"] for p in info["pages"]] == names
    return final, (
        info["summary"],
        [{k: v for k, v in p.items() if k != "references"} for p in info["pages"]],
        [{k: v for k, v in p.items() if k not in {"source", "layout_cache"}}
         for p in json.loads(manifest)["pages"]],
    )


@pytest.mark.parametrize("limit", [1, 2, 3, 4])
async def test_cold_warm_changed_and_whole_are_equivalent(
    volume: _Calls, limit: int,
) -> None:
    first = await _run(volume, count=limit, calls=_LEVELS)
    assert await _run(volume, count=None, calls=[]) == first
    assert await _run(volume, count=limit, calls=[]) == first
    _photo(volume.source / "u.png", 99)
    changed = await _run(volume, count=limit, calls=[99])
    assert changed[0] != first[0]
    assert await _run(volume, count=None, calls=[]) == changed


@pytest.mark.parametrize("limit", [None, 4, 1])
async def test_start_before_last_cpu_only_on_incremental_paths(
    volume: _Calls, limit: int | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, release, primary = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real = canvas_ocr._command

    async def command(args: list[str], *a: Any, **kw: Any) -> None:
        if Path(args[1]).name == "preprocess.py" and (
            limit is None or ("prepare" in args and Path(args[3]).name == "part-4")
        ):
            entered.set()
            await release.wait()
        await real(args, *a, **kw)

    async def reply(*a: Any, **kw: Any) -> object:
        primary.set()
        return await volume._reply(*a, **kw)

    monkeypatch.setattr(canvas_ocr, "_command", command)
    monkeypatch.setattr(volume.engine, "_send_ocr_cmd", reply)
    task = asyncio.create_task(_run(volume, count=limit, calls=_LEVELS))
    try:
        await asyncio.wait_for(entered.wait(), 4)
        if limit is None:
            assert not primary.is_set()
        else:
            await asyncio.wait_for(primary.wait(), 3)
        assert not volume.marker.exists()
        assert not (volume.output / "document.md").exists()
    finally:
        release.set()
        await task


def _alter_last(target: Path, damage: str) -> None:
    if damage == "order":
        manifest = target / "manifest.json"
        data = json.loads(manifest.read_bytes())
        data["pages"].reverse()
        manifest.write_text(json.dumps(data))
    if damage == "evidence":
        (target / ".layout_evidence/z.json").write_bytes(b"{}")


@pytest.mark.parametrize("damage", ["source", "model", "evidence", "order", "abort"])
async def test_last_batch_failure_cannot_finalize_a_prefix(
    volume: _Calls, damage: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = canvas_ocr._command
    started = asyncio.Event()

    async def reply(*a: Any, **kw: Any) -> object:
        response = await volume._reply(*a, **kw)
        started.set()
        return response

    async def command(args: list[str], *a: Any, **kw: Any) -> None:
        target = Path(args[3])
        if target.name != "part-3":
            await real(args, *a, **kw)
            return
        if "prepare" in args:
            await asyncio.wait_for(started.wait(), 3)
            if damage == "abort":
                raise ValueError("末页输入损坏")
            if damage == "source":
                _photo(volume.source / "one.png", 220)
            if damage == "model":
                model = Path(volume.config.canvas_ocr.model_root)
                model /= paddle_worker._GUARD_MODEL
                weight = model / paddle_worker._MODEL_FILES[0]
                weight.write_bytes(b"second-generation")
        await real(args, *a, **kw)
        if "crop" in args:
            _alter_last(target, damage)

    monkeypatch.setattr(canvas_ocr, "_command", command)
    monkeypatch.setattr(volume.engine, "_send_ocr_cmd", reply)
    volume.config.canvas_ocr.handoff_pages = 3
    with pytest.raises(ValueError, match="来源|末页|设备|证据|收尾"):
        await volume.pipeline.process_many(volume.source, volume.output)
    assert started.is_set()
    assert volume.vl
    assert not volume.marker.exists()
    assert not volume.reports
    assert not (volume.output / "document.md").exists()


@pytest.mark.parametrize("unknown", [False, True])
async def test_cancel_joins_next_batch_prioritizing_unconfirmed_exit(
    volume: _Calls, unknown: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = asyncio.Event()
    working = asyncio.Event()
    leaving = asyncio.Event()
    exited = asyncio.Event()
    real = canvas_ocr._command

    async def command(args: list[str], *a: Any, **kw: Any) -> None:
        if Path(args[3]).name == "part-1" and "prepare" in args:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                leaving.set()
                await exited.wait()
                if unknown:
                    raise ProcessTerminationError(42)
        await real(args, *a, **kw)

    async def blocked(*_a: Any, **_kw: Any) -> object:
        working.set()
        await asyncio.Event().wait()
        raise AssertionError

    volume.config.canvas_ocr.handoff_pages = 1
    with monkeypatch.context() as patch:
        patch.setattr(canvas_ocr, "_command", command)
        patch.setattr(volume.engine, "_send_ocr_cmd", blocked)
        task = asyncio.create_task(
            volume.pipeline.process_many(volume.source, volume.output),
        )
        try:
            await asyncio.wait_for(entered.wait(), 4)
            await asyncio.wait_for(working.wait(), 4)
            task.cancel()
            await asyncio.wait_for(leaving.wait(), 3)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            exited.set()
            error = ProcessTerminationError if unknown else asyncio.CancelledError
            with pytest.raises(error):
                await task
    assert not volume.marker.exists()
    assert not volume.pipeline._canvas_lock.locked()
    assert not volume.reports
    if not unknown:
        await _run(volume, count=2, calls=_LEVELS)


async def test_slow_consumer_bounds_live_batches(
    volume: _Calls, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready, release = asyncio.Event(), asyncio.Event()
    produced: list[int] = []
    original = photo_handoff.Handoff._produce

    async def produce(
        self: photo_handoff.Handoff, batch: photo_handoff.Batch, lock: asyncio.Lock,
    ) -> photo_handoff._Part:
        produced.append(batch.offset)
        part = await original(self, batch, lock)
        if batch.offset == 1:
            ready.set()
        return part

    async def reply(*a: Any, **kw: Any) -> object:
        await release.wait()
        return await volume._reply(*a, **kw)

    monkeypatch.setattr(photo_handoff.Handoff, "_produce", produce)
    monkeypatch.setattr(volume.engine, "_send_ocr_cmd", reply)
    task = asyncio.create_task(_run(volume, count=1, calls=_LEVELS))
    try:
        await asyncio.wait_for(ready.wait(), 4)
        await asyncio.sleep(0)
        assert produced == [0, 1]
        assert not volume.pipeline._canvas_lock.locked()
        assert not volume.marker.exists()
    finally:
        release.set()
        await task
    assert produced == list(range(5))


async def test_one_holder_blocks_inference_but_not_cpu_preparation(
    volume: _Calls, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = volume.config.canvas_ocr
    cfg.handoff_pages = 4
    cfg.device = "gpu:2"
    lock = asyncio.Lock()
    mgr = EngineManager(volume.config.ocr, lock)
    phases: list[str] = []
    command = canvas_ocr._command

    def select(_requested: str, _ocr: object) -> tuple[str, str]:
        assert lock.locked()
        return "gpu:2", "explicit_gpu"

    async def probe(args: list[str], *a: Any, **kw: Any) -> None:
        step = args[args.index("--step") + 1]
        phases.append(step)
        if step == "infer":
            assert lock.locked()
        # 控制设备选择和执行区间，实际推理仍用合成 CPU 替身。
        cmd = args.copy()
        if "--device" in cmd:
            cmd[cmd.index("--device") + 1] = "cpu"
        await command(cmd, *a, **kw)

    monkeypatch.setattr(canvas_ocr, "_command", probe)
    monkeypatch.setattr(canvas_ocr, "canvas_device", select)
    run = await canvas_ocr.prepare_canvas(
        sorted(volume.source.iterdir()), volume.output, cfg,
        volume.config.ocr, lock, mgr,
    )
    handoff = run.handoff
    assert handoff is not None
    try:
        async with gpu_operation(mgr, lock):
            waiting = asyncio.create_task(
                handoff.ready(0, volume.pipeline._canvas_lock),
            )
            await asyncio.wait_for(mgr.leases.wait_queued(), 3)
            assert phases == ["prepare"]
            assert not waiting.done()
            assert not volume.pp
        await waiting
        assert phases[:3] == ["prepare", "infer", "crop"]
        assert volume.pp[:4] == _LEVELS[:4]
        with pytest.raises(ValueError, match="未完成"):
            run.commit_layout()
    finally:
        await handoff.close()
    assert not lock.locked()
    assert not volume.marker.exists()


async def test_private_batches_never_reuse_or_publish(
    volume: _Calls,
) -> None:
    await _run(volume, count=None, calls=_LEVELS)
    before = volume.marker.read_bytes()
    volume.config.canvas_ocr.handoff_pages = 3
    volume.pp.clear()
    with private_ocr_write_scope(True):
        run = await canvas_ocr.prepare_canvas(
            sorted(volume.source.iterdir()), volume.output,
            volume.config.canvas_ocr, volume.config.ocr, None, None,
        )
        assert run.handoff is not None
        for i in (0, 3):
            await run.handoff.ready(i, volume.pipeline._canvas_lock)
        run.handoff.seal()
    run.commit_layout()
    assert before == volume.marker.read_bytes()
    assert volume.pp == _LEVELS
    assert "layout_scope" not in json.loads((run.preocr / "manifest.json").read_bytes())


def test_unknown_memory_disk_and_excessive_page_refuse_instead_of_resize(
    volume: _Calls, monkeypatch: pytest.MonkeyPatch,
) -> None:
    images = sorted(volume.source.iterdir())
    batch = photo_handoff.batches(volume.source, images, 4)[0]
    assert len(batch.images) == 4
    with monkeypatch.context() as patch:
        patch.setattr(resources, "_host_capacity", lambda: (8, None))
        with pytest.raises(ValueError, match="内存"):
            batch.check(volume.source)
    used = shutil.disk_usage(volume.source)
    low = used._replace(free=512 * 2**20 + batch.scratch - 1)
    monkeypatch.setattr(shutil, "disk_usage", lambda _root: low)
    with pytest.raises(ValueError, match="空间"):
        batch.check(volume.source)
    parts = photo_handoff.batches(volume.source, images, 4)
    assert [len(b.images) for b in parts] == [3, 2]
    monkeypatch.setattr(shutil, "disk_usage", lambda _root: low._replace(
        free=512 * 2**20,
    ))
    with pytest.raises(ValueError, match="超出"):
        photo_handoff.batches(volume.source, images, 4)


@pytest.mark.parametrize("rotate", [False, True])
async def test_primary_hits_verified_outside_lease_and_rechecked_at_use(
    volume: _Calls, monkeypatch: pytest.MonkeyPatch, rotate: bool,
) -> None:
    await _run(volume, count=2, calls=_LEVELS)
    marker = json.loads(volume.marker.read_bytes())
    preocr = volume.marker.parent / marker["run"] / "preocr"
    inputs = [preocr / p for p in ("one.png", "two.png", "u.png")]
    _photo(inputs[1], 164)
    volume.vl.clear()
    lock = asyncio.Lock()
    engine = volume.engine
    monkeypatch.setattr(engine, "_ready", True)
    monkeypatch.setattr(engine, "_process", Mock(returncode=None))
    binding = volume.pipeline._bind_ocr_engine(engine)
    observed: list[bool] = []
    load = engine._load_reusable_cache

    async def inspect(*a: Any, **kw: Any) -> Any:
        hit = await load(*a, **kw)
        if hit is not None:
            observed.append(lock.locked())
            if rotate:
                monkeypatch.setattr(engine, "_process", Mock(returncode=None))
                monkeypatch.setattr(engine, "_geometry_runtime_fingerprint", "next")
        return hit

    async def reply(*a: Any, **kw: Any) -> Any:
        assert lock.locked()
        return await volume._reply(*a, **kw)

    monkeypatch.setattr(engine, "_send_ocr_cmd", reply)
    monkeypatch.setattr(engine, "_load_reusable_cache", inspect)
    pages = await volume.pipeline._run_ocr_pages(
        binding, inputs, volume.output, lock, use_batch=True, canvas_pages=True,
    )
    assert observed == ([False] if rotate else [False, False])
    assert volume.vl == ([71, 164, 98] if rotate else [164])
    assert [p.image_path for p in pages] == inputs
    assert [p.ocr_input_sha256 for p in pages] == [
        hashlib.sha256(p.read_bytes()).hexdigest() for p in inputs
    ]
    with private_ocr_write_scope(True):
        assert not await engine.check_canvas_cache(inputs, volume.output)
    monkeypatch.setattr(engine, "_pending_resync", True)
    assert not await engine.check_canvas_cache(inputs, volume.output)


@pytest.mark.parametrize("invalid", [0, 5, -1, True, "4"])
def test_handoff_limit_is_a_strict_choice(invalid: Any) -> None:
    with pytest.raises(ValueError, match="handoff_pages"):
        CanvasOCRConfig(handoff_pages=invalid)


async def test_failed_cpu_check_must_reenter_layout_with_lease(
    volume: _Calls, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _run(volume, count=3, calls=_LEVELS)
    before = volume.marker.read_bytes()
    volume.pp.clear()
    volume.guard.clear()
    stages: list[str] = []
    command = canvas_ocr._command

    async def observe(args: list[str], *a: Any, **kw: Any) -> None:
        if "--step" in args:
            step = args[args.index("--step") + 1]
            stages.append(step)
            if step == "verify" and Path(args[3]).name == "part-0":
                Path(args[3], ".worker/reuse/one.json").write_bytes(b"unavailable")
        await command(args, *a, **kw)
        if "--step" in args and "verify" in args and Path(args[3]).name == "part-0":
            assert not volume.pp
            assert not volume.guard
            assert (Path(args[3]) / ".worker/.miss").exists()
        assert volume.marker.read_bytes() == before

    monkeypatch.setattr(canvas_ocr, "_command", observe)
    await volume.pipeline.process_many(
        volume.source, volume.output,
        overrides=ImageOverrides(frozenset(), volume.boxes),
    )
    assert stages == ["prepare", "verify", "infer", "crop", "prepare", "verify", "crop"]
    assert volume.pp == volume.guard == [71]
    assert volume.marker.read_bytes() != before


@pytest.mark.parametrize("count", [None, 3])
async def test_late_primary_failure_does_not_render_a_partial_book(
    volume: _Calls, count: int | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def lose(path: Path, output: Path, **kw: Any) -> dict[str, object]:
        if path.name == "z.png":
            raise ValueError("末页响应失败")
        return await volume._reply(path, output, **kw)

    volume.config.canvas_ocr.handoff_pages = count
    monkeypatch.setattr(volume.engine, "_send_ocr_cmd", lose)
    with pytest.raises(ValueError, match="末页响应"):
        await volume.pipeline.process_many(volume.source, volume.output)
    assert volume.vl == _LEVELS[:4]
    assert not volume.marker.exists()
    assert not (volume.output / "document.md").exists()


@pytest.mark.parametrize("count", [None, 2])
async def test_source_replaced_during_audit_cannot_commit(
    volume: _Calls, count: int | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = canvas_ocr._command

    async def change(args: list[str], *a: Any, **kw: Any) -> None:
        await run(args, *a, **kw)
        if Path(args[1]).name == "audit.py":
            _photo(volume.source / "z.png", 187)

    monkeypatch.setattr(canvas_ocr, "_command", change)
    volume.config.canvas_ocr.handoff_pages = count
    with pytest.raises(ValueError, match="来源"):
        await volume.pipeline.process_many(volume.source, volume.output)
    assert not volume.marker.exists()
    assert not document_delivery_ready(volume.output, private=False, registered=True)


async def test_substituted_candidate_cannot_be_resigned_by_inference(
    volume: _Calls, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = canvas_ocr._command

    async def change(args: list[str], *a: Any, **kw: Any) -> None:
        await run(args, *a, **kw)
        if "prepare" in args and Path(args[3]).name == "part-4":
            _photo(Path(args[3]) / "z.png", 206)

    monkeypatch.setattr(canvas_ocr, "_command", change)
    volume.config.canvas_ocr.handoff_pages = 4
    with pytest.raises(ValueError, match="画布|底图"):
        await volume.pipeline.process_many(volume.source, volume.output)
    assert 206 not in volume.pp
    assert 206 not in volume.vl
    assert not volume.marker.exists()


async def test_primary_termination_failure_outranks_prefetch_failure(
    volume: _Calls, monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed = asyncio.Event()
    produce = photo_handoff.Handoff._produce

    async def reject(
        self: photo_handoff.Handoff, batch: photo_handoff.Batch, lock: asyncio.Lock,
    ) -> photo_handoff._Part:
        if batch.offset:
            failed.set()
            raise ValueError("下一批失败")
        return await produce(self, batch, lock)

    async def terminate(*_a: Any, **_kw: Any) -> Any:
        await asyncio.wait_for(failed.wait(), 3)
        raise ProcessTerminationError(53)

    monkeypatch.setattr(photo_handoff.Handoff, "_produce", reject)
    monkeypatch.setattr(volume.engine, "_send_ocr_cmd", terminate)
    volume.config.canvas_ocr.handoff_pages = 1
    with pytest.raises(ProcessTerminationError) as caught:
        await volume.pipeline.process_many(volume.source, volume.output)
    assert caught.value.process_id == 53
    assert not volume.marker.exists()


async def test_current_cache_pointer_is_pinned_for_each_book(
    volume: _Calls, monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = await _run(volume, count=3, calls=_LEVELS)
    command = canvas_ocr._command

    async def switch(args: list[str], *a: Any, **kw: Any) -> None:
        await command(args, *a, **kw)
        if Path(args[3]).name == "part-0" and "crop" in args:
            volume.marker.write_bytes(b"invalid successor")

    monkeypatch.setattr(canvas_ocr, "_command", switch)
    assert await _run(volume, count=2, calls=[]) == expected


async def test_book_order_collisions_and_parallel_claims_are_isolated(
    volume: _Calls, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def invoke(command: dict[str, object]) -> dict[str, object]:
        before = time.monotonic_ns()
        result = await volume._reply(
            Path(str(command["image_path"])), Path(str(command["output_dir"])),
        )
        if command.get("execution_timing"):
            result["execution"] = {
                "start": before, "stop": time.monotonic_ns(),
                "device": "cpu", "ordinal": None,
            }
        return result

    monkeypatch.setattr(volume.engine, "_send_command", invoke)
    monkeypatch.setattr(
        volume.engine, "_send_ocr_cmd",
        PaddleOCREngine._send_ocr_cmd.__get__(volume.engine),
    )
    volume.config.canvas_ocr.handoff_pages = 2
    volume.config.profiling_enable = True
    docs: dict[str, tuple[Path, Path]] = {}
    for name, base in [("A", 40), ("B", 90)]:
        inputs = tmp_path / f"doc-{name}"
        inputs.mkdir()
        for i, filename in enumerate(("a.png", "b.png", "a.jpg", "a_cropped.png")):
            _photo(inputs / filename, base + i)
        docs[name] = inputs, tmp_path / f"output-{name}"

    async def execute(name: str) -> bytes:
        source, output = docs[name]
        result = await volume.pipeline.process_many(source, output)
        assert not result.error
        candidate = result.output_path.read_bytes()
        ready = output / ".ppvl_runs/.layout-ready.json"
        run = ready.parent / json.loads(ready.read_bytes())["run"]
        report = json.loads((run / "review/核验报告.json").read_bytes())
        manifest = json.loads((run / "preocr/manifest.json").read_bytes())
        assert len({p["candidate"] for p in manifest["pages"]}) == 4
        assert [p["source_sha256"] for p in report["pages"]] == [
            hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(source.iterdir())
        ]
        assert report["final_sha256"] == hashlib.sha256(candidate).hexdigest()
        events = json.loads((output / "profile.json").read_bytes())
        balances = [e["attrs"] for e in events if e["name"] == "photo.balance"]
        assert len(balances) == 1
        assert balances[0]["complete"] == 1
        return candidate

    expected = {name: await execute(name) for name in "AB"}
    assert expected["A"] != expected["B"]
    for order in (("B", "A"), ("A", "B", "A")):
        for name in order:
            assert await execute(name) == expected[name]
    volume.vl.clear()
    volume.pp.clear()
    volume.guard.clear()
    _photo(docs["B"][0] / "a.png", 130)
    a, b = await asyncio.gather(execute("A"), execute("B"))
    assert a == expected["A"]
    assert b != expected["B"]
    assert volume.pp == volume.guard == volume.vl == [130]
    second, first = await asyncio.gather(execute("B"), execute("A"))
    assert (second, first) == (b, a)


async def test_verified_pixels_reused_but_bytes_checked_each_time(
    volume: _Calls, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _run(volume, count=2, calls=_LEVELS)
    marker = json.loads(volume.marker.read_bytes())
    preocr = volume.marker.parent / marker["run"] / "preocr"
    original = cv2.imdecode
    decodes = 0

    def decode(*args: Any, **kwargs: Any) -> Any:
        nonlocal decodes
        decodes += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(cv2, "imdecode", decode)
    for index, path in enumerate(sorted(preocr.glob("*.png")), start=1):
        folder = volume.output / f"{path.stem}_OCR"
        page = await volume.engine._load_reusable_cache(path, folder)
        assert page is not None
        assert page.geometry_sha256
        assert page.image_size
        assert geometry_reference._verify_image(
            path, expected_sha256=page.geometry_sha256, expected_size=page.image_size,
        )
        assert decodes == index
        _photo(path, 164)
        assert not geometry_reference._verify_image(
            path, expected_sha256=page.geometry_sha256, expected_size=page.image_size,
        )
        assert await volume.engine._load_reusable_cache(path, folder) is None
    assert decodes == len(_LEVELS)


@pytest.mark.parametrize("file", ["layout", "runtime"])
async def test_layout_reply_cannot_change_before_crop(
    volume: _Calls, monkeypatch: pytest.MonkeyPatch, file: str,
) -> None:
    command = canvas_ocr._command
    changed = False

    async def replace(args: list[str], *a: Any, **kw: Any) -> None:
        nonlocal changed
        await command(args, *a, **kw)
        if "infer" in args and Path(args[3]).name == "part-0":
            root = Path(args[3]) / ".worker"
            path = root / ("one.json" if file == "layout" else "runtime/metadata.json")
            data = json.loads(path.read_bytes())
            if file == "layout":
                data["lines"][0]["text"] = "changed in transit"
            else:
                data["python"] = "3.10.11"
            path.write_text(json.dumps(data, indent=5))
            changed = True

    monkeypatch.setattr(canvas_ocr, "_command", replace)
    volume.config.canvas_ocr.handoff_pages = 4
    with pytest.raises(ValueError, match="证据|回执"):
        await volume.pipeline.process_many(volume.source, volume.output)
    assert changed
    assert not volume.vl
    assert not volume.marker.exists()
