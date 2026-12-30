# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""在临时任务库对照分页、锁等待、历史载入、上传引用、成稿读取与清理。只使用合成任务。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import statistics
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Literal
from unittest.mock import patch

from docrestore.persistence.database import TaskDatabase
from docrestore.pipeline.config import PipelineConfig
from docrestore.pipeline.pipeline import Pipeline
from docrestore.pipeline.task_manager import TaskManager
from docrestore.storage.base import StorageArea
from docrestore.storage.local import LocalFileSystemStorage


def _report(name: str, count: int, samples: list[float], **metrics: object) -> None:
    print(json.dumps({
        "operation": name, "tasks": count,
        "ms": [round(t * 1000, 3) for t in samples],
        "median_ms": round(statistics.median(samples) * 1000, 3), **metrics,
    }), flush=True)


@asynccontextmanager
async def _fixture(
    count: int, results: int, *, files: bool = False,
) -> AsyncIterator[tuple[TaskDatabase, Callable[[], TaskManager], Path]]:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        storage = LocalFileSystemStorage({
            StorageArea.OUTPUTS: root / "out", StorageArea.UPLOADS: root / "in",
        })
        api = Pipeline(PipelineConfig())
        database = TaskDatabase(str(root / "tasks.db"))
        await database.initialize()
        try:
            connection = database._get_db()
            tasks, volumes = [], []
            for i in range(count):
                key = f"t{i:06}"
                dest = root / "out" / key
                created = (datetime(2026, 1, 1) + timedelta(seconds=i)).isoformat()
                status = "completed" if results else "failed"
                tasks.append((key, status, str(root / "in" / key), str(dest),
                              str(dest), created, created))
                for j in range(results):
                    section = f"part{j}" if results > 1 else ""
                    document = dest / section / "document.md"
                    volumes.append((key, str(document), section))
                    if files:
                        document.parent.mkdir(parents=True)
                        document.write_text(key, encoding="utf-8")
            await connection.executemany(
                "INSERT INTO tasks(task_id,status,image_dir,output_dir,output_root,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?)", tasks,
            )
            await connection.executemany(
                "INSERT INTO task_results(task_id,output_path,doc_dir) VALUES(?,?,?)", volumes,
            )
            await connection.commit()
            yield database, lambda: TaskManager(api, db=database, storage=storage), root
        finally:
            await database.close()


async def _measure(
    name: str, count: int, repeat: int, db: TaskDatabase, run: Callable[[], Awaitable[object]],
    *, manager: TaskManager | None = None,
) -> None:
    """另跑一次 SQL 计数，计时阶段移除所有 SQLite 回调。"""
    queries = ticks = 0

    def trace(sql: str) -> None:
        nonlocal queries
        if sql.lstrip().upper().startswith(("SELECT", "WITH")):
            queries += 1

    def progress() -> int:
        nonlocal ticks
        ticks += 1
        return 0

    conn = db._get_db()
    metrics: dict[str, int] = {}
    await conn.set_trace_callback(trace)
    await conn.set_progress_handler(progress, 1000)
    try:
        if manager is None:
            await run()
        else:
            with patch.object(manager, "_output_prefix", wraps=manager._output_prefix) as resolve:
                await run()
                metrics["resolutions"] = resolve.call_count
    finally:
        # sqlite3 用 None 卸载回调，aiosqlite 0.22 的参数注解未列出 None。
        await conn.set_trace_callback(None)  # type: ignore[arg-type]
        await conn.set_progress_handler(None, 0)  # type: ignore[arg-type]
    samples = []
    for _ in range(repeat):
        start = time.perf_counter()
        await run()
        samples.append(time.perf_counter() - start)
    _report(name, count, samples, selects=queries, vm_k=ticks, **metrics)


async def _waits(db: TaskDatabase, count: int, repeat: int, status: str) -> None:
    """读者先持有共享连接锁，计量随后写者等到同一个锁的时间，不含提交。"""
    entered = asyncio.Event()
    waits: list[float] = []

    class Probe(asyncio.Lock):
        async def acquire(self) -> Literal[True]:
            before = time.perf_counter()
            result = await super().acquire()
            if entered.is_set():
                waits.append(time.perf_counter() - before)
            entered.set()
            return result

    original = db._write_lock
    db._write_lock = Probe()
    try:
        for _ in range(repeat):
            entered.clear()
            async with asyncio.TaskGroup() as group:
                group.create_task(db.list_tasks(status=status))
                await asyncio.wait_for(entered.wait(), 5)
                await db.update_status("t000000", status)
    finally:
        db._write_lock = original
    assert len(waits) == repeat
    _report("writer_wait", count, waits)


async def _reads(count: int, repeat: int, results: int) -> None:
    async with _fixture(count, results) as (db, make, root):
        manager = make()
        state_filter = "completed" if results else "failed"
        for status in (None, state_filter):
            for page in dict.fromkeys((1, (count + 19) // 20)):
                async def listing(state: str | None = status, pos: int = page) -> None:
                    batch = await manager.list_tasks(status=state, page=pos, page_size=20)
                    assert batch.total == count
                    assert len(batch.tasks) == min(20, count - (pos - 1) * 20)
                    assert batch.tasks[0].task_id == f"t{count - (pos - 1) * 20 - 1:06}"
                    assert all(item.result_count == results for item in batch.tasks)
                await _measure(f"list_{status}_{page}", count, repeat, db, listing)
        await _waits(db, count, repeat, state_filter)

        async def references() -> None:
            dirs = await manager.collect_referenced_image_dirs()
            assert len(dirs) == count
            assert str(root / "in" / "t000000") in dirs

        async def targets() -> None:
            keys = await manager._collect_cleanup_targets(["completed", "failed"])
            assert len(keys) == count
            assert keys[0] == "t000000"

        await _measure("references", count, repeat, db, references)
        await _measure("targets", count, repeat, db, targets)


async def _history(count: int, repeat: int, results: int) -> None:
    async with _fixture(count, results, files=True) as (db, make, _):
        async def load() -> None:
            manager = make()
            assert await manager.load_persisted_tasks() == count
            assert next(iter(manager._tasks)) == f"t{count - 1:06}"
            assert all(len(task.results) == results for task in manager._tasks.values())
            assert all(r.markdown == key for key, task in manager._tasks.items() for r in task.results)

        await _measure(f"history_{results}", count, repeat, db, load)


async def _delivery(count: int, repeat: int) -> None:
    """固定两份极小成稿，改变无关持有人数。单独测仅库内和已载入全部任务的读取。"""
    async with _fixture(count, 0) as (db, make, root):
        targets = {"old": "t000000", "new": f"t{count - 1:06}"}
        for key in dict.fromkeys(targets.values()):
            document = root / "out" / key / "document.md"
            document.parent.mkdir(parents=True)
            document.write_bytes(key.encode())
            await db.complete_task_with_results(key, "completed", [(str(document), "", "")])
        manager = make()

        async def read(key: str) -> None:
            task = await manager.get_task_async(key)
            assert task is not None
            async with manager.hold_delivery(task):
                content = await manager.storage.get_bytes(f"outputs/{key}/document.md")
                assert content == key.encode()

        for mode in ("cold", "loaded"):
            if mode == "loaded":
                assert await manager.load_persisted_tasks() == count
            for age, key in targets.items():
                await _measure(
                    f"delivery_{mode}_{age}", count, repeat, db, partial(read, key),
                    manager=manager,
                )


async def _uploads(count: int, repeat: int) -> None:
    """四个过期会话有一个仍被引用。另以定时器测量单次主循环停顿。"""
    from docrestore.api.upload import (
        UploadRuntime, UploadSession, cleanup_expired_sessions,
    )

    samples: list[float] = []
    stalls: list[float] = []
    async with _fixture(count, 0) as (_, make, root):
        manager = make()
        for _ in range(repeat):
            runtime = UploadRuntime(manager.storage)
            for name in ("t000000", "a", "b", "c"):
                folder = root / "in" / name
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "page").write_bytes(b"fixture")
                runtime.sessions[name] = UploadSession(
                    name, "uploads/" + name, folder, last_activity=datetime(2000, 1, 1),
                )
            worst = 0.0
            last = start = time.perf_counter()
            runner = asyncio.create_task(
                cleanup_expired_sessions(runtime, manager.collect_referenced_image_dirs),
            )
            while not runner.done():
                await asyncio.sleep(0.005)
                tick = time.perf_counter()
                worst = max(worst, tick - last - 0.005)
                last = tick
            await runner
            samples.append(time.perf_counter() - start)
            stalls.append(round(1000 * worst, 3))
            assert list(runtime.sessions) == ["t000000"]
            assert (root / "in" / "t000000" / "page").read_bytes() == b"fixture"
            assert not any((root / "in" / name).exists() for name in ("a", "b", "c"))
    _report("uploads", count, samples, max_stall_ms=stalls)


async def _cleanup(count: int, repeat: int, *, cold: bool) -> None:
    samples: list[float] = []
    commits: list[float] = []
    selects = versions = resolutions = 0

    def trace(sql: str) -> None:
        nonlocal selects, versions
        if sql.lstrip().upper().startswith(("SELECT", "WITH")):
            selects += 1
        if sql.strip().upper() == "PRAGMA DATA_VERSION":
            versions += 1

    async def sample(index: int) -> None:
        async with _fixture(count, 1, files=True) as (db, make, root):
            manager = make()
            if not cold:
                assert await manager.load_persisted_tasks() == count
            connection = db._get_db()
            resolve = manager._output_prefix
            commit = connection.commit
            commit_time = 0.0

            def counted(path: str, expected_root: str | None = None) -> str:
                nonlocal resolutions
                resolutions += 1
                return resolve(path, expected_root)

            async def timed_commit() -> None:
                nonlocal commit_time
                start = time.perf_counter()
                await commit()
                commit_time += time.perf_counter() - start

            if not index:
                await connection.set_trace_callback(trace)
                with patch.object(manager, "_output_prefix", counted):
                    deleted, failures = await manager.cleanup_tasks(["completed"])
                await connection.set_trace_callback(None)  # type: ignore[arg-type]
            else:
                with patch.object(connection, "commit", timed_commit):
                    start = time.perf_counter()
                    deleted, failures = await manager.cleanup_tasks(["completed"])
                    samples.append(time.perf_counter() - start)
                    commits.append(commit_time)
            assert not failures
            assert len(deleted) == count
            assert not manager._tasks
            assert not (await db.list_tasks()).total
            assert not list((root / "out").iterdir())

    for index in range(repeat + 1):
        await sample(index)
    _report("cleanup_cold" if cold else "cleanup", count, samples,
            selects=selects, version_checks=versions,
            prefix_resolutions=resolutions, commit_ms=[round(c * 1000, 3) for c in commits],
            other_ms=round(statistics.median(t - c for t, c in zip(samples, commits, strict=True))
                           * 1000, 3))


async def _plans() -> None:
    """读取实际连接设置和任务列表执行计划，不输出含参数的 SQL。"""
    async with _fixture(50, 2) as (db, _, _root):
        conn = db._get_db()
        settings = {}
        for key in ("journal_mode", "synchronous", "foreign_keys", "secure_delete",
                    "page_size", "temp_store", "busy_timeout"):
            row, = await conn.execute_fetchall("PRAGMA " + key)
            settings[key] = row[0]
        print(json.dumps({"settings": settings}))
        for status in (None, "completed"):
            queries: list[str] = []
            await conn.set_trace_callback(queries.append)
            try:
                await db.list_tasks(status=status, page=2, page_size=20)
            finally:
                await conn.set_trace_callback(None)  # type: ignore[arg-type]
            for sql in queries:
                if sql.lstrip().upper().startswith(("SELECT", "WITH")):
                    rows = await conn.execute_fetchall("EXPLAIN QUERY PLAN " + sql)
                    print(json.dumps({"status": status, "plan": [r[3] for r in rows]}))
        for table in ("task_results", "task_output_exclusions"):
            sql = f"EXPLAIN QUERY PLAN SELECT rowid FROM {table} WHERE task_id=?"  # noqa: S608
            rows = await conn.execute_fetchall(sql, ("t000000",))
            print(json.dumps({"table": table, "plan": [r[3] for r in rows]}))


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "case", choices=["reads", "history", "delivery", "cleanup", "cold", "uploads", "plans"],
    )
    parser.add_argument("--tasks", type=int, nargs="+")
    parser.add_argument("--results", type=int)
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    if args.case == "plans":
        await _plans()
        return
    if not args.tasks or min(args.tasks) < 1 or args.repeat < 1 or (args.results or 0) < 0:
        parser.error("任务和重复次数须为正，分册数量不能为负")
    print(json.dumps({"sqlite": sqlite3.sqlite_version, **vars(args)}), flush=True)
    for count in args.tasks:
        if args.case == "reads":
            await _reads(count, args.repeat, args.results if args.results is not None else 10)
        elif args.case == "history":
            await _history(count, args.repeat, args.results or 0)
        elif args.case == "delivery":
            await _delivery(count, args.repeat)
        elif args.case == "uploads":
            await _uploads(count, args.repeat)
        else:
            await _cleanup(count, args.repeat, cold=args.case == "cold")


if __name__ == "__main__":
    asyncio.run(main())
