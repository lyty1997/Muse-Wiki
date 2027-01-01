# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""从任务持久化和真实分册并发核对目标继承。旧版运行相同配置与合成输入。"""

from __future__ import annotations

from pathlib import Path

import pytest

from docrestore.persistence.database import TaskDatabase
from docrestore.pipeline.config import PipelineConfig
from docrestore.pipeline.task_manager import Task, TaskManager, TaskStatus
from tests.pipeline.test_scheduler_baseline import TwoBooks
from tests.pipeline.test_task_manager import _make_storage


@pytest.mark.parametrize("operation", ["retry", "resume"])
async def test_manual_leaf_bound_survives_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    books = TwoBooks(monkeypatch, tmp_path, provider="off")
    configured = PipelineConfig.model_validate({
        "llm": books.cfg, "scheduling": {"objective": "interactive", "leaves": 1},
    })
    books.pipe._config = configured
    storage = _make_storage(tmp_path)
    db = TaskDatabase(str(tmp_path / "test.db"))
    await db.initialize()
    try:
        first = TaskManager(books.pipe, books.scheduler, db, storage)
        task = first.create_task(str(books.source))
        books.fail = True
        await first.run_task(task.task_id)
        assert task.status == TaskStatus.FAILED
        assert sum(not r.error for r in task.results) == 1
        assert task.trace.exit == "returned"
        assert task.trace.terminal == "failed"
        books.log.peak = 0
        books.fail = False
        books.pipe._config = PipelineConfig(llm=books.cfg)
        second = TaskManager(books.pipe, books.scheduler, db, storage)
        await second.load_persisted_tasks()
        recover = second.retry_task if operation == "retry" else second.resume_task
        current = await recover(task.task_id)
        assert isinstance(current, Task)
        await second.run_task(current.task_id)
        assert current.status == TaskStatus.COMPLETED
        assert len(current.results) == 2
        assert books.log.peak == 1
        assert current.schedule.objective == "interactive"
        assert current.schedule.units == 2
        assert current.schedule.source == "server"
        assert current.schedule == task.schedule
        assert current.trace.correlation != task.trace.correlation
        assert current.trace.reason == "no_binding"
        assert current.trace.exit == "returned"
        assert current.trace.terminal == "completed"
        assert not books.scheduler.leases.active
    finally:
        await db.close()


async def test_new_server_constraint_checked_after_queue_before_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    books = TwoBooks(monkeypatch, tmp_path, provider="off")
    books.pipe._config = PipelineConfig.model_validate({
        "llm": books.cfg, "scheduling": {"leaves": 2},
    })
    manager = TaskManager(books.pipe, books.scheduler, storage=_make_storage(tmp_path))
    task = manager.create_task(str(books.source))
    books.pipe._config = PipelineConfig.model_validate({
        "llm": books.cfg, "scheduling": {"leaves": 1},
    })
    await manager.run_task(task.task_id)
    assert task.status == TaskStatus.FAILED
    assert not books.log.peak
    assert not books.scheduler.leases.active


@pytest.mark.parametrize("count", [1, 2])
async def test_authorized_delivery_observer_and_anonymous_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int,
) -> None:
    from tests.scheduling.reader import reading

    books = TwoBooks(
        monkeypatch, tmp_path, provider="off", books="AB"[:count], direct=count == 1,
    )
    async with reading(tmp_path / "service", books.pipe, books.scheduler) as reader:
        unauthorized = await reader.api.get(
            "/tasks", headers={"Authorization": "Bearer other"},
        )
        assert unauthorized.status_code == 401
        task, at = await reader.submit({"image_dir": str(books.source)})
        received = await reader.read(task, at, count)
        assert task.schedule.objective == ("batch" if count > 1 else "interactive")
        assert received.terminal < received.last
        assert all(item.markdown for item in received.result)


@pytest.mark.parametrize("action", ["retry", "resume"])
async def test_recovery_checks_constraints_before_clearing_previous_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    books = TwoBooks(monkeypatch, tmp_path, provider="off")
    books.fail = True
    books.pipe._config = PipelineConfig.model_validate({
        "llm": books.cfg, "scheduling": {"leaves": 2},
    })
    manager = TaskManager(books.pipe, books.scheduler, storage=_make_storage(tmp_path))
    task = manager.create_task(str(books.source))
    await manager.run_task(task.task_id)
    assert task.status == TaskStatus.FAILED
    prior = Path(task.output_dir) / ".exports" / "prior.pdf"
    prior.parent.mkdir()
    prior.write_bytes(b"synthetic")
    books.pipe._config = PipelineConfig.model_validate({
        "llm": books.cfg, "scheduling": {"leaves": 1},
    })
    recover = manager.retry_task if action == "retry" else manager.resume_task
    try:
        result = await recover(task.task_id)
    finally:
        assert prior.read_bytes() == b"synthetic"
    assert isinstance(result, str)
    assert "调度" in result
    assert manager._resuming_output_prefixes == set()
    assert list(manager._tasks) == [task.task_id]


@pytest.mark.parametrize("load_all", [True, False])
async def test_legacy_target_uses_registered_units_not_the_new_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, load_all: bool,
) -> None:
    books = TwoBooks(monkeypatch, tmp_path, provider="off")
    books.fail = True
    storage = _make_storage(tmp_path)
    db = TaskDatabase(str(tmp_path / "test.db"))
    await db.initialize()
    try:
        old = TaskManager(books.pipe, books.scheduler, db, storage)
        first = old.create_task(str(books.source))
        await old.run_task(first.task_id)
        assert first.status == TaskStatus.FAILED
        assert len(first.results) == 2
        async with db._write_txn() as conn:
            await conn.execute("UPDATE tasks SET schedule=NULL")
        (books.source / "A").rename(tmp_path / "removed")
        manager = TaskManager(books.pipe, books.scheduler, db, storage)
        if load_all:
            await manager.load_persisted_tasks()
        task = await manager.get_task_async(first.task_id)
        assert task is not None
        assert task.schedule.source == "legacy"
        assert task.schedule.units == 2
        assert task.schedule.objective == "batch"
        child = await manager.retry_task(first.task_id)
        assert isinstance(child, Task)
        await manager.run_task(child.task_id)
        assert child.status == TaskStatus.COMPLETED
        assert [r.doc_dir for r in child.results] == ["B"]
        assert child.schedule.objective == "batch"
        row = await db.get_task(child.task_id)
        assert row is not None
        assert row.schedule == task.schedule
    finally:
        await db.close()
