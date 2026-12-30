# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""用原锁、合成页、受控执行器核对相互独立的原业务与诊断投影。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from docrestore.canvas.activity import Phase, Recorder
from docrestore.models import TaskProgress
from docrestore.ocr.paddle_ocr import PaddleOCREngine
from docrestore.pipeline import canvas_timing, photo_timing as timing
from docrestore.pipeline.profiler import (
    MemoryProfiler,
    reset_current_profiler,
    set_current_profiler,
)
from docrestore.pipeline.task_manager import TaskManager, TaskStatus
from tests.pipeline.test_canvas_device import _Rig
from tests.pipeline.test_canvas_reuse import _Calls, _photo
from tests.pipeline.test_task_manager import _make_storage
from tests.scheduling.device_samples import Sample, coverage, durations


@contextmanager
def _profile() -> Iterator[MemoryProfiler]:
    profile = MemoryProfiler()
    token = set_current_profiler(profile)
    try:
        yield profile
    finally:
        reset_current_profiler(token)


def _book(n: int) -> timing.Book:
    book = timing.current()
    assert book is not None
    book.total = n
    return book


async def test_order_executor_and_cache_have_distinct_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    images = [tmp_path / key for key in ("p2.jpg", "p10.jpg", "p2.png")]
    path = tmp_path / "trace"
    messages: list[TaskProgress] = []
    with _profile() as p, timing.book(True, messages.append):
        book = _book(3)
        book.selection("gpu:1", "auto_gpu")
        cmd: list[str] = []
        with canvas_timing.observe(cmd, path, images) as reader:
            assert reader
            writer = Recorder(path)
            writer.order([3, 1, 2])
            monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "4")
            engine = SimpleNamespace(device="gpu:0")
            writer.executor(Phase.PP, SimpleNamespace(paddlex_pipeline=engine))
            writer.executor(Phase.GUARD, SimpleNamespace(paddlex_predictor=engine))
            writer.begin(Phase.PP, 1)
            await reader.poll(final=False)
            assert messages[-1].message_params["actual"] == "GPU-2"
            writer.end()
            with writer.span(Phase.GUARD, 1):
                pass
            for i in (2, 3):
                with writer.span(Phase.HIT, i):
                    pass
            await reader.poll(final=True)
            assert not reader.broken
        assert not path.exists()
        assert book.reused == {1, 2}
        assert book.inferred == book.protected == {3}
        events = [e for e in p._events if e.name == "photo.pp"]
        assert len(events) == 1
        evidence = events[0].attrs
        assert evidence["executor"] == "GPU-2"
        assert evidence["selected"] == "GPU-1"
        assert evidence["logical"] == 0
        assert "p2." not in str(p._events)


async def test_actual_cache_preserves_product_and_never_invents_gpu_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _Calls(tmp_path, monkeypatch)

    async def invoke(command: dict[str, object]) -> dict[str, object]:
        before = time.monotonic_ns()
        result = await calls._reply(
            Path(str(command["image_path"])), Path(str(command["output_dir"])),
        )
        if command.get("execution_timing"):
            result["execution"] = {
                "start": before, "stop": time.monotonic_ns(),
                "device": "gpu:0", "ordinal": 2,
            }
        return result

    monkeypatch.setattr(calls.engine, "_send_command", invoke)
    monkeypatch.setattr(
        calls.engine, "_send_ocr_cmd",
        PaddleOCREngine._send_ocr_cmd.__get__(calls.engine),
    )
    baseline = await calls.run([71, 86], [71, 86])
    assert not (calls.output / "profile.json").exists()
    calls.config.profiling_enable = True
    assert await calls.run([], []) == baseline
    data = json.loads((calls.output / "profile.json").read_text())
    warm = [e for e in data if e["name"].startswith("photo.")]
    names = [e["name"] for e in warm]
    assert names.count("photo.layout_hit") == names.count("photo.primary_hit") == 2
    assert "photo.primary_request" not in names
    assert "photo.pp" not in names
    assert "photo.guard" not in names
    assert "photo.audit" in names
    assert "photo.book_return" in names
    assert "one.png" not in str(warm)
    assert "Measured" not in str(warm)
    _photo(calls.source / "two.png", 94)
    assert await calls.run([94], [94]) != baseline
    mixed = json.loads((calls.output / "profile.json").read_text())
    for layer in ("pp", "guard", "primary_predict"):
        rows = [e for e in mixed if e["name"] == "photo." + layer]
        assert [e["attrs"]["page"] for e in rows] == [2]
    assert not list(calls.output.rglob(".activity"))


async def test_concurrent_books_retry_switch_and_unknown_worker(
    tmp_path: Path,
) -> None:
    entries: list[TaskProgress] = []
    both = asyncio.Barrier(2)

    async def work(i: int) -> None:
        path = tmp_path / "synthetic"
        with timing.ordinal(i), timing.book(True, entries.append):
            b = _book(1)
            b.selection("cpu", "memory_low")
            b.status("prepare")
            with p.stage("same"), timing.batch(3, {path: 1}):
                await both.wait()
                with pytest.raises(TimeoutError):
                    with timing.primary(path, object(), "gpu:2"):
                        raise TimeoutError
                with timing.primary(path, object(), "gpu:2") as report:
                    report["ok"] = True
                    if i == 1:
                        now = time.monotonic_ns()
                        report["execution"] = {
                            "start": now, "stop": now, "device": "gpu:0", "ordinal": 2,
                        }
                timing.audit_status()

    with _profile() as p, timing.tree():
        await asyncio.gather(work(1), work(2))
    assert timing.current() is None
    assert [e.depth for e in p._events if e.name == "same"] == [0, 0]
    records = [e.attrs for e in p._events if e.name == "photo.primary_request"]
    assert len({r["run"] for r in records}) == 1
    assert len({r["worker"] for r in records}) == 4
    assert {r["batch"] for r in records} == {3}
    for i in (1, 2):
        assert [r["attempt"] for r in records if r["book"] == i] == [1, 2]
    assert {m.message_params["actual"] for m in entries
            if m.message_key == "photo.audit"} == {"GPU-1", "?"}
    assert entries[0].message_params["reason"] == "memory_low"
    assert entries[0].message_params["actual"] == "?"


async def test_cancel_does_not_claim_or_release_another_owners_lock() -> None:
    lock = asyncio.Lock()
    observed = asyncio.Event()

    async def wait() -> None:
        with timing.book(True, lambda _: observed.set()):
            _book(3)
            async with timing.lock(lock, "canvas"):
                pytest.fail("取消后不得进入画布")

    with _profile() as p:
        async with lock:
            pending = asyncio.create_task(wait())
            await asyncio.wait_for(observed.wait(), 2)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert lock.locked()
    assert not lock.locked()
    assert [e.attrs["status"] for e in p._events if e.name == "photo.canvas_wait"] == [
        "cancelled",
    ]
    assert not any(e.name == "photo.canvas_held" for e in p._events)
    end = next(e.attrs for e in p._events if e.name == "photo.balance")
    assert end["outcome"] == "cancelled"
    assert end["unconfirmed"] == 3
    assert end["pp"] is None


@pytest.mark.parametrize("raw", [
    b"", b'["order",[1,1]]\n', b'["order",[1]]', b"private-text\n",
    b'["order",[1]]\n["pp",1,0,1,"ok"]\n',
])
async def test_absent_corrupt_or_incomplete_side_channel(
    tmp_path: Path, raw: bytes,
) -> None:
    with _profile() as p, timing.book(True, Mock(side_effect=OSError)):
        book = _book(1)
        dest = tmp_path / "activity"
        with canvas_timing.observe([], dest, [tmp_path]) as reader:
            assert reader
            dest.write_bytes(raw)
            await reader.poll(final=True)
            assert reader.broken
            assert book.missing
        assert not dest.exists()
    assert "private-text" not in str(p._events)


def test_private_and_disabled_no_device_or_diagnostic(tmp_path: Path) -> None:
    with timing.book(True, Mock()):
        assert timing.current() is None
    path = tmp_path / "trace"
    with _profile() as p, timing.task(private=True), timing.tree():
        with timing.book(True, Mock()), canvas_timing.observe([], path, []) as reader:
            assert reader is None
            assert not path.exists()
    assert p._events == []


def test_interval_union_and_unattributable_residency() -> None:
    result = durations((0, 5), [(-1, 2), (1, 3), (1, 2), (4, 8)])
    assert result.covered == 4
    assert result.concurrent == 1
    assert result.unknown == 1
    with pytest.raises(ValueError, match="区间无效"):
        durations((0, 5), [(float("nan"), 1)])
    owners = frozenset({1})
    assert coverage((0, 3), [], 2, owners).gap_seconds == 3
    series = [
        Sample(0, 99, 1, owners), Sample(0.25, 0, 2, owners),
        Sample(0.5, 65, 2, owners), Sample(0.75, 89, 2, owners),
        Sample(1, 70, 2, frozenset({1, 2})), Sample(1.25, 2, 2, owners),
        Sample(2, 99, 2, owners), Sample(2.25, None, 2, owners),
    ]
    report = coverage((0, 3), series, 2, owners)
    assert report.count == 7
    assert report.max_step == 0.75
    assert report.active_seconds == report.zero_seconds == 0.25
    assert report.ambiguous_seconds == 0.5
    assert report.gap_seconds == 2
    assert report.kernel_seconds is None
    with pytest.raises(ValueError, match="不递增"):
        coverage((0, 3), series[::-1], 2, owners)


async def test_missing_diagnostics_never_override_work_or_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    with _profile() as p, timing.book(True, None):
        monkeypatch.setattr(p, "record_interval", Mock(side_effect=RuntimeError))
        mutex = asyncio.Lock()
        async with timing.lock(mutex, "gpu"):
            calls.append("done")
        assert not mutex.locked()
        with pytest.raises(ValueError, match="primary"):
            async with timing.lock(mutex, "gpu"):
                raise ValueError("primary")
        assert not mutex.locked()
    assert calls == ["done"]


async def test_low_memory_cpu_and_explicit_cpu_are_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _Rig(tmp_path, monkeypatch)
    rig.card.memory_free_mb = 4095
    frames: list[TaskProgress] = []
    with _profile() as p, timing.book(True, frames.append):
        _book(1)
        await rig.submit()
        rig.device.device = "cpu"
        await rig.submit()
    assert rig.calls == [("cpu", False), ("cpu", False)]
    selected = [x.message_params for x in frames if x.message_key == "photo.prepare"]
    assert [x["reason"] for x in selected] == ["memory_low", "explicit_cpu"]
    assert all(x["actual"] == "?" for x in selected)
    probes = [e.attrs for e in p._events if e.name == "photo.admission"]
    assert [x["free_mib"] for x in probes] == [4095]
    assert [x["threshold_mib"] for x in probes] == [4096]


def test_all_cached_and_unknown_are_distinct() -> None:
    frames: list[TaskProgress] = []
    with timing.task(private=False), timing.book(True, frames.append):
        book = _book(1)
        book.selection("gpu:1", "auto_gpu")
        book.reused.add(1)
        book.main_hits.add(1)
        book.layout_complete = True
        timing.audit_status()
        book.missing = True
        timing.audit_status()
    assert frames[0].message_key == "photo.allCached"
    assert frames[0].message_params["actual"] == "none"
    assert frames[1].message_key == "photo.audit"


def test_cancel_retry_and_never_started_are_disjoint() -> None:
    path = Path("synthetic")

    def partial() -> None:
        with timing.book(True, None):
            book = _book(4)
            book.main_hits.add(1)
            with timing.batch(1, {path: 2}):
                with timing.primary(path, object(), "cpu") as event:
                    event["ok"] = False
                with timing.primary(path, object(), "cpu") as event:
                    now = time.monotonic_ns()
                    event.update(ok=True, execution={
                        "start": now, "stop": now, "device": "cpu", "ordinal": None,
                    })
            with timing.batch(2, {path: 3}), timing.primary(path, object(), "cpu"):
                raise asyncio.CancelledError

    with _profile() as p, pytest.raises(asyncio.CancelledError):
        partial()
    rows = [e.attrs for e in p._events if e.name == "photo.census"]
    primary = next(x for x in rows if x["layer"] == "primary")
    assert primary["confirmed"] == primary["cancelled"] == 1
    assert primary["hits"] == primary["not_started"] == 1
    assert primary["failed"] == primary["unknown"] == 0
    assert next(e.attrs["retried"] for e in p._events if e.name == "photo.balance") == 1


@pytest.mark.parametrize("reasons", [["hit", "old"], ["cold", "page_changed"]])
def test_unverified_manifest_never_advertises_full_reuse(reasons: list[object]) -> None:
    frames: list[TaskProgress] = []
    with _profile(), timing.book(True, frames.append):
        b = _book(2)
        b.reused = b.main_hits = {1, 2}
        b.layout_complete = True
        canvas_timing.check_cache(reasons)
        timing.audit_status()
    assert frames[-1].message_key == "photo.audit"


async def test_task_entry_publishes_diagnostics_without_profiler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _Calls(tmp_path, monkeypatch)
    manager = TaskManager(pipeline=calls.pipeline, storage=_make_storage(tmp_path))
    task = manager.create_task(str(calls.source), llm=calls.config.llm)
    selected: list[TaskProgress] = []
    original = manager.publish_progress

    def capture(task_id: str, progress: TaskProgress) -> None:
        original(task_id, progress)
        if progress.message_key.startswith("photo."):
            selected.append(progress)

    monkeypatch.setattr(manager, "publish_progress", capture)
    await manager.run_task(task.task_id)
    assert task.status is TaskStatus.COMPLETED
    assert task.progress is not None
    assert task.progress.stage == "completed"
    assert selected[0].message_key == "photo.snapshot"
    assert selected[-1].message_key == "photo.audit"
    assert selected[-1].current == selected[-1].total == 2
    assert not list(tmp_path.rglob(".activity"))
    assert not list(tmp_path.rglob("profile.json"))


async def test_elapsed_refresh_is_scoped_to_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frames: list[TaskProgress] = []
    timer = Mock()
    loop = asyncio.get_running_loop()
    with timing.task(private=False), timing.book(True, frames.append):
        _book(3)
        with monkeypatch.context() as patch:
            patch.setattr(loop, "call_later", timer)
            timing.audit_status()
            with timing.span("audit"):
                timer.call_args.args[1]()
                assert len(frames) == 2
            timer.return_value.cancel.assert_called_once()
    assert [e.current for e in frames] == [0, 0]
