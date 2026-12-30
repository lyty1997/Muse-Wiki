# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""只在临时目录建立合成资料库。SQL 跟踪、无跟踪计时及内存采样互相隔离。"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import tempfile
import time
import tracemalloc
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from itertools import groupby
from pathlib import Path
from typing import ParamSpec
from unittest.mock import patch

from docrestore.library import backup, removals, revisions, schema, snapshot, sources
from docrestore.library.candidate import Policy, Unit, decide
from docrestore.library.contracts import Principal, canonical, digest, new_id
from docrestore.library.objects import Ref
from docrestore.library.reading import parse_reading
from docrestore.library.restore import restore
from docrestore.library.schema import connect
from docrestore.library.selection import Metadata, revision_facets
from docrestore.library.settings import LibrarySettings
from docrestore.library.store import Store

_P = ParamSpec("_P")


class Counter:
    """只保留语句数和每千条虚拟机指令的回调次数。"""

    def __init__(self) -> None:
        self.selects = self.deletes = self.ticks = self.connections = 0

    def trace(self, sql: str) -> None:
        statement = sql.lstrip().upper()
        if statement.startswith(("SELECT", "WITH")):
            self.selects += 1
        elif statement.startswith("DELETE"):
            self.deletes += 1

    def tick(self) -> int:
        self.ticks += 1
        return 0

    def observe(self, original: Callable[_P, sqlite3.Connection]) -> Callable[_P, sqlite3.Connection]:
        def traced(*args: _P.args, **kwargs: _P.kwargs) -> sqlite3.Connection:
            db = original(*args, **kwargs)
            self.connections += 1
            db.set_trace_callback(self.trace)
            db.set_progress_handler(self.tick, 1000)
            return db
        return traced


class WriteTimes:
    """同步调用仍执行原操作。计时涵盖整个 commit，不能当作纯磁盘等待。"""

    def __init__(self) -> None:
        self.elapsed: list[float] = []
        self.cpu_ms: list[float] = []
        self.commit_ms: list[float] = []
        self.fsync_ms: list[float] = []
        self.fsync_count: list[int] = []

    @contextmanager
    def sample(self) -> Iterator[None]:
        commit = 0.0
        intervals: list[tuple[float, float]] = []
        fsync = os.fsync

        class TimedConnection(sqlite3.Connection):
            def commit(self) -> None:
                nonlocal commit
                start = time.perf_counter()
                super().commit()
                commit += time.perf_counter() - start

        def timed(fd: int) -> None:
            start = time.perf_counter()
            fsync(fd)
            intervals.append((start, time.perf_counter()))

        with (
            patch("sqlite3.connect", new=partial(sqlite3.connect, factory=TimedConnection)),
            patch("os.fsync", new=timed),
        ):
            cpu = time.process_time()
            start = time.perf_counter()
            yield
            self.elapsed.append(time.perf_counter() - start)
            self.cpu_ms.append(round((time.process_time() - cpu) * 1000, 3))
        self.commit_ms.append(round(commit * 1000, 3))
        # 多份临时文件可同时同步。计算区间并集，避免重复计算墙钟时间。
        sync = latest = 0.0
        for begin, end in sorted(intervals):
            sync += max(0.0, end - max(begin, latest))
            latest = max(latest, end)
        self.fsync_ms.append(round(sync * 1000, 3))
        self.fsync_count.append(len(intervals))

    def report(self, name: str, count: int) -> None:
        report(name, count, self.elapsed, cpu_ms=self.cpu_ms,
               commit_ms=self.commit_ms, fsync_ms=self.fsync_ms, fsync_count=self.fsync_count)


def report(name: str, count: int, times: list[float], **stats: object) -> None:
    print(json.dumps({
        "operation": name, "count": count, "ms": [round(t * 1000, 3) for t in times],
        "median_ms": round(statistics.median(times) * 1000, 3), **stats,
    }), flush=True)


def measure(
    name: str, count: int, repeat: int, fn: Callable[[], object], *, memory: bool = False,
) -> None:
    counter = Counter()
    with patch("sqlite3.connect", new=counter.observe(sqlite3.connect)):
        fn()
    elapsed = []
    for _ in range(repeat):
        before = time.perf_counter()
        fn()
        elapsed.append(time.perf_counter() - before)
    peak = None
    if memory:
        tracemalloc.start()
        try:
            fn()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    report(name, count, elapsed, selects=counter.selects, connections=counter.connections,
           vm_k=counter.ticks, peak_bytes=peak)


@contextmanager
def fixture() -> Iterator[tuple[Store, Principal]]:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        store = Store(LibrarySettings(
            db_root=root / "db", config_root=root / "config", library_root=root / "library",
        ))
        store.open()
        try:
            yield store, Principal(store.id, "owner")
        finally:
            store.close()


def documents(store: Store, count: int, parts: int) -> tuple[str, str]:
    """合成共享正文、独立引用的多文件来源。使用生产解析、修订指纹和分册写入函数。"""
    raw = "\n\n".join(f"记录 {i} 样品 15 mm" for i in range(parts)).encode()
    meta = Metadata(
        name="合成记录", format="markdown", format_version=1, quality={}, input_kind="paste",
        decision=decide(delivered=True, origin="personal", policy=Policy(), texts=[]),
    )
    body = Ref(id=new_id(), sha256=digest(raw), size=len(raw), role="body")
    example = Unit(name="0.md", body=body)
    reading = parse_reading(example, raw, "markdown")
    assert len(reading.blocks) == parts
    units = [Unit(
        name=f"{i}.md", body=body.model_copy(update={"id": new_id()}), reading=reading,
    ) for i in range(count)]
    facets = canonical(revision_facets(meta, units))
    source, revision, stage = new_id(), new_id(), new_id()
    path = store.objects.object_path(body.sha256)
    if not path.exists():
        path.write_bytes(raw)
    with connect(store.path, write=True) as db:
        db.execute("INSERT OR IGNORE INTO objects VALUES(?,?,'ready')", (body.sha256, len(raw)))
        db.execute("INSERT INTO sources VALUES(?,'owner',?,?,1,?,1)",
                   (source, store.id, meta.name, revision))
        db.execute("INSERT INTO revisions VALUES(?,?,NULL,1,?,?,?)",
                   (revision, source, meta.model_dump_json(), digest(facets), facets.decode()))
        db.executemany("INSERT INTO refs VALUES(?,?,'stage',?,'body',NULL)",
                       ((u.body.id, body.sha256, stage) for u in units))
        position = 0
        for i, unit in enumerate(units):
            position = revisions._insert_unit(db, stage, revision, i, unit, position)
    return source, revision


def revision_chain(store: Store, count: int, *, with_jobs: bool) -> tuple[str, str]:
    """每个修订可有两类作业。只有最新版仍在等待，历史作业随所属修订一起清除。"""
    source = new_id()
    ids = [new_id() for _ in range(count)]
    with connect(store.path, write=True) as db:
        db.execute("INSERT INTO sources VALUES(?,'owner',?,'s',0,?,?)",
                   (source, store.id, ids[-1], count))
        db.executemany(
            "INSERT INTO revisions VALUES(?,?,?,?,'{}','','{}')",
            ((key, source, ids[i - 1] if i else None, i) for i, key in enumerate(ids)),
        )
        if with_jobs:
            db.executemany(
                """INSERT INTO jobs VALUES(?,?,?,?,?,'local-v1',0,?,NULL,NULL,NULL)""",
                ((new_id(), source, revision, i + 1, kind,
                  "waiting" if i == count - 1 else "superseded")
                 for i, revision in enumerate(ids) for kind in ("fulltext", "suggestion")),
            )
    return source, ids[-1]


def chain(count: int, repeat: int, *, with_jobs: bool) -> None:
    """只测带自引用的级联 SQL，保存点回滚，不计文件删除和耐久提交。"""
    with fixture() as (store, _):
        source, latest = revision_chain(store, count, with_jobs=with_jobs)

        def run() -> None:
            with connect(store.path, write=True) as db:
                db.execute("SAVEPOINT removal")
                db.execute("DELETE FROM sources WHERE id=?", (source,))
                assert not db.execute("SELECT 1 FROM revisions").fetchone()
                if with_jobs:
                    assert not db.execute("SELECT 1 FROM jobs").fetchone()
                db.execute("ROLLBACK TO removal")
                db.rollback()

        def schedule() -> None:
            with connect(store.path, write=True) as db:
                revisions.schedule(db, source, latest, count + 1, ("fulltext", "suggestion"))
                db.rollback()

        measure("chain_jobs" if with_jobs else "chain", count, repeat, run)
        if with_jobs:
            measure("reschedule_latest", count, repeat, schedule)


def verify(count: int, repeat: int, memory: bool) -> None:
    """分别记录直接录入、创建正式备份、校验和完整恢复预检。"""
    with fixture() as (store, owner):
        start = time.perf_counter()
        documents(store, count, 8)
        report("seed_units", count, [time.perf_counter() - start])
        start = time.perf_counter()
        manifest = backup.create(store, owner, backup.BackupRequest(formal_only=True))
        report("backup", count, [time.perf_counter() - start], database_bytes=manifest.database.size)
        folder = store.settings.library_root / "backups" / manifest.backup_id
        path = folder / "library.db"

        def run() -> None:
            with connect(path) as db:
                result = snapshot.verify_formal(db, folder / "objects", manifest.checkpoint)
                assert result == manifest.counts
                assert result["blocks"] == count * 8

        measure("verify", count, repeat, run, memory=memory)
        store.close()
        started = time.perf_counter()
        checked = restore(store.settings, folder)
        assert not checked.published
        assert checked.blocks == count * 8
        assert snapshot.inspect_file(path) == manifest.database
        report("restore_check", count, [time.perf_counter() - started])


def remove(extra: int, repeat: int) -> None:
    """删除 500 个单元，与第二个来源共享正文。逐轮检查剩余来源和对象。"""
    samples = WriteTimes()
    for _ in range(repeat):
        with fixture() as (store, owner):
            source, revision = documents(store, 500, 1)
            other = documents(store, extra, 1) if extra else None
            with samples.sample():
                result = removals.delete(store, owner, source, revision, new_id())
            assert result["state"] == "deleted"
            assert result["shared_objects"] == int(bool(other))
            if other:
                page = sources.blocks(store, owner, *other, None, None, 1)
                assert page["blocks"]
            with connect(store.path) as db:
                assert db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == extra
                assert not db.execute("PRAGMA foreign_key_check").fetchone()
    samples.report("remove_500", extra)


def plans() -> None:
    """按外键编号组合各列，逐一检查反向查找。只读脚本新建的临时库。"""
    with fixture() as (store, _), connect(store.path) as db:
        settings = {
            key: db.execute("PRAGMA " + key).fetchone()[0]
            for key in ("journal_mode", "synchronous", "foreign_keys", "secure_delete",
                        "page_size", "temp_store", "busy_timeout")
        }
        print(json.dumps({"settings": settings}))
        for table in schema.tables_at(schema.VERSION):
            keys = db.execute(f"PRAGMA foreign_key_list({table})")
            for _, group in groupby(keys, key=lambda row: row[0]):
                fields = [row[3] for row in group]
                predicate = " AND ".join(col + "=?" for col in fields)
                # 表名和列名只来自当前仓库建表语句。
                sql = f"EXPLAIN QUERY PLAN SELECT rowid FROM {table} WHERE {predicate}"  # noqa: S608
                steps = [row[3] for row in db.execute(sql, ["x"] * len(fields))]
                print(json.dumps({"table": table, "columns": fields, "plan": steps}))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=["chain", "chain_jobs", "verify", "remove", "plans"])
    parser.add_argument("--count", type=int, nargs="+")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--memory", action="store_true")
    args = parser.parse_args()
    if args.case == "plans":
        plans()
        return
    if not args.count or min(args.count) < (0 if args.case == "remove" else 1) or args.repeat < 1:
        parser.error("规模或重复次数越界")
    print(json.dumps({"sqlite": sqlite3.sqlite_version, **vars(args)}), flush=True)
    for count in args.count:
        if args.case in ("chain", "chain_jobs"):
            chain(count, args.repeat, with_jobs=args.case == "chain_jobs")
        elif args.case == "verify":
            verify(count, args.repeat, args.memory)
        else:
            remove(count, args.repeat)


if __name__ == "__main__":
    main()
