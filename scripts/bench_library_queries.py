# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""在临时库测量真实服务入口。大批量种子只用于查询形状，不经过用户录入。"""

from __future__ import annotations

import argparse
import io
import json
import sqlite3
import statistics
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from zipfile import ZipFile

from docrestore.library import (
    admission, cleanup, grants, jobs, journal, removals, revisions, schema, sources, stage_views,
    staging,
)
from docrestore.library.candidate import Asset, Candidate, Policy, Unit, decide
from docrestore.library.contracts import LibraryError, Principal, canonical, digest, new_id
from docrestore.library.delivery import Delivery, Material, ReadingUnit, TaskInput, WatchedFiles
from docrestore.library.files import replace_head
from docrestore.library.objects import Holder, Ref, _identity
from docrestore.library.schema import connect
from docrestore.library.preparation import _pending
from docrestore.library.selection import Approval, Collection, Metadata
from docrestore.library.settings import LibrarySettings
from docrestore.library.staging import Group
from docrestore.library.store import Head, Store, load_head
from docrestore.library.text import Uploaded
from docrestore.models import PipelineResult
from scripts.bench_library_db import (
    Counter, WriteTimes, documents, fixture, measure, report, revision_chain,
)


def listing(count: int, repeat: int) -> None:
    """每个来源两个待办，排序键时间相同，比较本人翻页和授权来源。"""
    with fixture() as (store, owner):
        pairs = [(new_id(), new_id()) for _ in range(count)]
        with connect(store.path, write=True) as db:
            db.executemany(
                "INSERT INTO sources VALUES(?,'owner',?,'s',1,?,1)",
                ((s, store.id, r) for s, r in pairs),
            )
            db.executemany(
                "INSERT INTO revisions VALUES(?,?,NULL,1,'{}','','{}')",
                ((r, s) for s, r in pairs),
            )
            db.executemany(
                "INSERT INTO jobs VALUES(?,?,?,1,?,'local-v1',0,'waiting',NULL,NULL,NULL)",
                ((new_id(), s, r, k) for s, r in pairs for k in ("fulltext", "suggestion")),
            )
        ordered = sorted((s for s, _ in pairs), reverse=True)
        grant = grants.authorize(store, owner, ordered[-1], seconds=3600)

        def pages() -> None:
            first = sources.entries(store, owner, store.id, None, 25)
            token = first["next_cursor"]
            assert isinstance(token, str)
            second = sources.entries(store, owner, store.id, token, 25)
            a, b = first["items"], second["items"]
            assert isinstance(a, list)
            assert isinstance(b, list)
            assert [r["source_id"] for r in a + b] == ordered[:50]
            assert all(len(r["jobs"]) == 2 for r in a + b)

        def limited() -> None:
            items = sources.entries(store, grant, store.id, None, 25)["items"]
            assert isinstance(items, list)
            assert [i["source_id"] for i in items] == [ordered[-1]]
            assert not items[0]["jobs"]

        def schedule() -> None:
            with connect(store.path, write=True) as db:
                for source, revision in pairs[:100]:
                    revisions.schedule(db, source, revision, 2, ("fulltext", "suggestion"))
                db.rollback()

        def claim() -> None:
            item = jobs.claim(store, "fulltext")
            assert item is not None
            assert item.attempt == 1

        measure("entries_2_pages", count, repeat, pages)
        measure("entries_read_only", count, repeat, limited)
        measure("reschedule_100", count * 2, repeat, schedule)
        measure("claim", count * 2, repeat, claim)


def versions(count: int, repeat: int) -> None:
    """长修订链。每版都有 8 KiB 合成质量数据，接口只返回当前版元数据。"""
    with fixture() as (store, owner):
        source, latest = revision_chain(store, count, with_jobs=True)
        meta = Metadata(
            name="当前版", format="markdown", format_version=1,
            quality={"report": "a" * 8192}, input_kind="paste",
            decision=decide(delivered=True, origin="personal", policy=Policy(), texts=[]),
        )
        with connect(store.path, write=True) as db:
            old = meta.model_copy(update={"name": "历史版"})
            db.execute("UPDATE revisions SET metadata=?", (old.model_dump_json(),))
            db.execute("UPDATE revisions SET metadata=? WHERE id=?", (meta.model_dump_json(), latest))

        def read() -> None:
            result = sources.info(store, owner, source)
            assert result["metadata"] == meta.model_dump()
            items = result["revisions"]
            assert isinstance(items, list)
            assert len(items) == count
            assert items[0]["revision_id"] == latest
            assert items[-1]["parent"] is None
            assert all(a["parent"] == b["revision_id"] for a, b in zip(items, items[1:], strict=False))

        measure("source_versions", count, repeat, read, memory=True)


def blocks(count: int, repeat: int) -> None:
    with fixture() as (store, owner):
        # 4 万块只用于放大查询差异，不改变全量录入预算。
        parts = 8 if count % 8 == 0 else 1
        source, rev = documents(store, count // parts, parts)
        with connect(store.path) as db:
            first, last = (db.execute(
                "SELECT id FROM blocks WHERE revision=? AND position=?", (rev, pos),
            ).fetchone()[0] for pos in (0, count - 1))

        def read(key: str | None) -> None:
            page = sources.blocks(store, owner, source, rev, key, None, 25)
            rows = page["blocks"]
            assert isinstance(rows, list)
            assert len(rows) == (1 if key else min(25, count))
            assert rows[0]["block_id"] == (key or first)
            assert rows[0]["text"].endswith("15 mm")

        def missing() -> None:
            try:
                read("0" * 32)
            except LibraryError as exc:
                if exc.status != 404:
                    raise
            else:
                raise AssertionError("缺失的阅读块被返回")

        measure("block_first", count, repeat, lambda: read(first))
        measure("block_last", count, repeat, lambda: read(last))
        measure("block_missing", count, repeat, missing)
        measure("block_page", count, repeat, lambda: read(None))


def _stages(store: Store, count: int, *, pending: bool) -> list[str]:
    """保持操作排序键相同分布，仅改变暂存终态。"""
    keys = [new_id() for _ in range(count)]
    state, expiry, outcome = (
        ("pending", store.clock() + 3600, None) if pending else ("admitted", 2, "admitted")
    )
    with connect(store.path, write=True) as db:
        db.executemany(
            """INSERT INTO operations VALUES(?,'owner','b',0,?,1,1,'published',
            'paste',NULL,NULL,?,'f')""", ((k, i, k) for i, k in enumerate(keys)),
        )
        db.executemany(
            """INSERT INTO stages(id,op,state,version,published,expires,outcome)
            VALUES(?,?,?,2,1,?,?)""", ((new_id(), k, state, expiry, outcome) for k in keys),
        )
    return keys


def open_stages(count: int, repeat: int) -> None:
    with fixture() as (store, owner):
        keys = _stages(store, count, pending=True)

        def empty() -> None:
            groups: tuple[Group, ...] = ("preparing", "exported", "isolated", "cleanup")
            for group in groups:
                result = stage_views.operations(store, owner, group, None, 25)
                assert not result["items"]
                assert result["next_cursor"] is None

        def pages() -> None:
            first = stage_views.operations(store, owner, "pending", None, 25)
            token = first["next_cursor"]
            assert isinstance(token, str)
            second = stage_views.operations(store, owner, "pending", token, 25)
            a, b = first["items"], second["items"]
            assert isinstance(a, list)
            assert isinstance(b, list)
            assert [item["operation_id"] for item in a + b] == keys[:-51:-1]

        measure("open_4_empty_groups", count, repeat, empty)
        measure("pending_2_pages", count, repeat, pages)


def stages(count: int, repeat: int) -> None:
    with fixture() as (store, owner):
        _stages(store, count, pending=False)

        def run() -> None:
            groups: tuple[Group, ...] = ("preparing", "pending", "exported", "isolated", "cleanup")
            for group in groups:
                page = stage_views.operations(store, owner, group, None, 25)
                assert not page["items"]
                assert page["next_cursor"] is None

        measure("stages_5_groups", count, repeat, run)
        measure("preparing_restart", count, repeat, lambda: _pending(store))
        measure("closed_sweep", count, repeat, lambda: cleanup.sweep(store))


def collections(count: int, repeat: int) -> None:
    """单份暂存，同一批集合，复核比较接口的版本和归属查询。"""
    with fixture() as (store, owner):
        stage = staging.publish_stage(store, submission(store, owner, 1))
        linked = [Collection(id=new_id(), version=i + 1) for i in range(count)]
        with connect(store.path, write=True) as db:
            db.executemany(
                "INSERT INTO collections VALUES(?,?,?,?,?)",
                ((c.id, owner.owner_id, store.id, f"c{i}", c.version)
                 for i, c in enumerate(linked)),
            )
        approval = request(store, owner, stage).approval.model_copy(
            update={"collections": linked},
        )

        def run() -> None:
            reply = admission.compare(store, owner, stage, approval)
            assert reply["changed"]
            assert not reply["reuse"]

        measure("collections_compare", count, repeat, run)


def submission(store: Store, owner: Principal, count: int) -> Candidate:
    """合成多文件候选。直接登记字节相同的独立引用，计时从发布暂存开始。"""
    raw = b"sample 15 mm"
    operation = staging.reserve(
        store, owner, staging.Paste(kind="text", format="markdown", body=raw.decode()), new_id(),
    )
    original = staging.input_for(store, operation)
    assert original is not None
    assert isinstance(original[1], Uploaded)
    attempt = staging.attempt_for(operation)
    sha = digest(raw)
    units = [Unit(
        name=f"{i}.md", body=Ref(id=new_id(), role="body", size=len(raw), sha256=sha),
    ) for i in range(count)]
    units[0].assets.append(Asset(name="source.md", media_type="text/markdown", ref=original[1].ref))
    with connect(store.path, write=True) as db:
        holder = attempt.holder.id
        db.executemany("INSERT INTO refs VALUES(?,?,'operation',?,'body',?)",
                       ((u.body.id, sha, holder, store.clock() + 3600) for u in units))
    return Candidate(
        attempt=attempt, name="合成记录", format="markdown", units=units,
        decision=decide(delivered=True, origin="personal", policy=Policy(), texts=[]),
        provenance={"kind": "paste"},
    )


def request(store: Store, owner: Principal, stage: str) -> admission.DecisionRequest:
    with connect(store.path) as db:
        row = db.execute("SELECT * FROM stages WHERE id=?", (stage,)).fetchone()
        retained = [a.ref.id for u in staging.candidate_for(db, row).units for a in u.assets]
    approval = Approval(
        library_id=store.id, snapshot=row["snapshot"], policy_hash=row["policy"],
        policy_version=1, state_version=row["version"], retained_ids=retained, collections=[],
        intent="new", confirmed=True, acknowledged_hashes=[],
    )
    return admission.DecisionRequest(owner, stage, approval, new_id(), approval.fingerprint(stage))


def admission_cost(store: Store, owner: Principal, units: int, count: int, repeat: int) -> None:
    publish_times: list[float] = []
    commit_times: list[float] = []
    sweeps: list[float] = []
    publish_counter = Counter()
    commit_counter = Counter()

    def timed(instance: Store, *, stage: str | None = None) -> None:
        start = time.perf_counter()
        if stage is None:
            cleanup.sweep(instance)
        else:
            cleanup.sweep(instance, stage=stage)
        sweeps.append(time.perf_counter() - start)

    for sample in range(repeat + 1):
        item = submission(store, owner, units)
        if not sample:
            with patch("sqlite3.connect", new=publish_counter.observe(sqlite3.connect)):
                stage = staging.publish_stage(store, item)
            action = request(store, owner, stage)
            with patch("sqlite3.connect", new=commit_counter.observe(sqlite3.connect)):
                result = action.commit(store)
        else:
            start = time.perf_counter()
            stage = staging.publish_stage(store, item)
            publish_times.append(time.perf_counter() - start)
            action = request(store, owner, stage)
            with patch.object(admission, "sweep", timed):
                start = time.perf_counter()
                result = action.commit(store)
                commit_times.append(time.perf_counter() - start)
        assert result["state"] == "admitted"
        with connect(store.path) as db:
            assert db.execute("SELECT state FROM stages WHERE id=?", (stage,)).fetchone()[0] \
                == "admitted"
            assert db.execute("SELECT count(*) FROM units WHERE revision=?",
                              (result["revision_id"],)).fetchone()[0] == units
    assert len(sweeps) == repeat
    report("publish", count, publish_times, units=units, selects=publish_counter.selects,
           connections=publish_counter.connections)
    report("commit", count, commit_times, units=units, selects=commit_counter.selects,
           connections=commit_counter.connections)
    report("commit_sweep", count, sweeps, units=units)


def admission_files(count: int, repeat: int) -> None:
    with fixture() as (store, owner):
        admission_cost(store, owner, count, count, repeat)


def delivered(count: int, repeat: int) -> None:
    """从已检查的任务单元开始计时，实际写入临时文件、对象目录、租约和独立引用。"""
    costs = WriteTimes()
    observed = Counter()
    for sample in range(repeat + 1):
        with fixture() as (store, _):
            folder = store.path.parent.parent / "task"
            folder.mkdir()
            bodies = [f"{n:032x}".encode() for n in range(count)]
            delivery = Delivery(
                directory=folder, registered_input=None, private=False, format="code",
                request=TaskInput(kind="task_result", task_id=new_id(), result_index=0),
                result=PipelineResult(output_path=folder / "document.md", markdown=""),
                files=WatchedFiles(folder, folder),
                units=[ReadingUnit(f"{i}.txt", data) for i, data in enumerate(bodies)],
            )
            attempt = staging.attempt_for(new_id())
            if not sample:
                with patch("sqlite3.connect", new=observed.observe(sqlite3.connect)):
                    item = delivery.save(store, attempt)
            else:
                with costs.sample():
                    item = delivery.save(store, attempt)
            assert len({r.id for r in item.refs}) == count
            assert [store.objects.read(attempt.holder, ref) for ref in item.refs] == bodies
            assert not store.objects.usage()["leases"]
    report("delivered", count, costs.elapsed, cpu_ms=costs.cpu_ms, commit_ms=costs.commit_ms,
           fsync_ms=costs.fsync_ms, fsync_count=costs.fsync_count,
           selects=observed.selects, connections=observed.connections)


def attachments(count: int, repeat: int) -> None:
    """两份不同的受监视大文件，分别测交付、发布与导出的 Python 峰值。规模为单件 MiB。"""
    for sample in range(repeat):
        with fixture() as (store, owner):
            folder = store.path.parent.parent / "task"
            folder.mkdir()
            watched = WatchedFiles(folder, folder)
            unit = ReadingUnit("sample.md", b"document")
            for i in (1, 2):
                path = folder / f"{i}.bin"
                path.write_bytes(bytes([i]) * (count * 1024 * 1024))
                assert watched.read(path) is not None
                unit.assets.append(Material(path.name, "application/octet-stream", "attachment", path))
            submission = staging.Delivered(kind="task_result", task_id=new_id(), result_index=0)
            operation = staging.reserve(store, owner, submission, new_id())
            delivery = Delivery(
                folder, None, PipelineResult(folder / "document.md", ""), submission, False,
                "markdown", watched, units=[unit],
            )
            tracemalloc.start()
            try:
                item = delivery.save(store, staging.attempt_for(operation))
                _, saved = tracemalloc.get_traced_memory()
                tracemalloc.reset_peak()
                stage = staging.publish_stage(store, item)
                _, published = tracemalloc.get_traced_memory()
                tracemalloc.reset_peak()
                download = stage_views.export(store, owner, stage, new_id())
                _, exported = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            assert len(item.refs) == 3
            with ZipFile(io.BytesIO(download.payload)) as archive:
                for i, ref in enumerate(item.refs[1:], 1):
                    assert ref.size == count * 1024 * 1024
                    assert archive.read(f"{i}.bin") == bytes([i]) * ref.size
                    assert digest(store.objects.read(Holder("stage", stage), ref)) == ref.sha256
            print(json.dumps({"operation": "attachments", "count": count, "sample": sample,
                              "save_peak": saved, "publish_peak": published,
                              "export_peak": exported}), flush=True)


def objects(count: int, repeat: int) -> None:
    """合成账面占用。对象都有持有者，无需从磁盘读取占位数据。"""
    with fixture() as (store, owner):
        holder = Holder("stage", new_id())
        keys = [digest(str(i).encode()) for i in range(count)]
        with connect(store.path, write=True) as db:
            db.executemany("INSERT INTO objects VALUES(?,32,'ready')", ((k,) for k in keys))
            db.executemany("INSERT INTO refs VALUES(?,?,'stage',?,'body',NULL)",
                           ((new_id(), k, holder.id) for k in keys))
        measure("collect", count, repeat, store.objects.collect)

        def write() -> None:
            ref = store.objects.put(holder, "body", new_id().encode())
            assert ref.size == 32

        measure("put", count, repeat, write)
        costs = WriteTimes()
        for _ in range(repeat):
            with costs.sample():
                write()
        costs.report("put_breakdown", count)
        with connect(store.path) as db:
            assert db.execute("SELECT COUNT(*) FROM objects").fetchone()[0] == count + 2 * repeat + 1
        admission_cost(store, owner, 1, count, repeat)


def unreferenced(store: Store, count: int) -> list[str]:
    """每个对象有独立内容和一份磁盘文件。直接构造撤回最后一条引用后的状态。"""
    keys = []
    for i in range(count):
        data = f"{i:032x}".encode()
        key = digest(data)
        store.objects.object_path(key).write_bytes(data)
        keys.append(key)
    with connect(store.path, write=True) as db:
        db.executemany("INSERT INTO objects VALUES(?,32,'ready')", ((k,) for k in keys))
    return keys


def reclaim(count: int, repeat: int) -> None:
    """在第一份文件开始回收时竞争同一把实例锁。回查未撤回的独立引用。"""
    costs = WriteTimes()
    waits: list[float] = []
    observed = Counter()
    with fixture() as (store, _), ThreadPoolExecutor(max_workers=1) as pool:
        objects = store.objects
        held = Holder("stage", new_id())
        retained = objects.put(held, "body", b"retained")
        remove = objects._remove
        ready = Event()

        def begin(key: str) -> None:
            ready.set()
            remove(key)

        for i in range(repeat + 1):
            keys = unreferenced(store, count)
            if i == 0:
                with patch("sqlite3.connect", new=observed.observe(sqlite3.connect)):
                    objects.collect()
            else:
                ready.clear()
                with patch.object(objects, "_remove", begin), costs.sample():
                    task = pool.submit(objects.collect)
                    if not ready.wait(30):
                        task.result()
                        raise RuntimeError("回收未进入文件阶段")
                    start = time.perf_counter()
                    with store.lock:
                        waits.append(time.perf_counter() - start)
                    task.result()
            assert all(not objects.object_path(k).exists() for k in keys)
            assert objects.read(held, retained) == b"retained"
            with connect(store.path) as db:
                assert db.execute("SELECT count(*) FROM objects").fetchone()[0] == 1
    costs.report("reclaim", count)
    report("reader_wait", count, waits, connections=observed.connections, selects=observed.selects)


def stranded(store: Store, count: int) -> list[str]:
    """模拟断电时只保留一半临时件、另一半已安装但尚未登记。"""
    records = []
    objects = store.objects
    for i in range(count):
        token, payload = new_id(), f"temporary-{i}".encode()
        key = digest(payload)
        path = objects.object_path(key) if i % 2 else objects.incoming / token
        path.write_bytes(payload)
        records.append((token, len(payload), key, store.clock() - 1, _identity(path)))
    with connect(store.path, write=True) as db:
        db.executemany("INSERT INTO leases VALUES(?,?,?,?,?)", records)
    return [r[0] for r in records]


def recovery(count: int, repeat: int) -> None:
    """真实过期回收与启动恢复走相同输入，旧分支也须能执行基准。"""
    with fixture() as (store, _):
        holder = Holder("stage", new_id())
        ref = store.objects.put(holder, "body", b"retained")
        for run in (store.objects.collect, store.objects.recover):
            costs = WriteTimes()
            observed = Counter()
            for i in range(repeat + 1):
                stranded(store, count)
                if i == 0:
                    with patch("sqlite3.connect", new=observed.observe(sqlite3.connect)):
                        run()
                else:
                    with costs.sample():
                        run()
                assert not list(store.objects.incoming.iterdir())
                assert store.objects.usage()["leases"] == 0
                assert store.objects.read(holder, ref) == b"retained"
                assert list(store.objects.root.iterdir()) == [store.objects.object_path(ref.sha256)]
            report(
                "stranded_" + run.__name__, count, costs.elapsed,
                connections=observed.connections, selects=observed.selects,
                deletes=observed.deletes, cpu_ms=costs.cpu_ms, commit_ms=costs.commit_ms,
                fsync_ms=costs.fsync_ms, fsync_count=costs.fsync_count,
            )


def leases(count: int, repeat: int) -> None:
    """同一临时库上仅改变租约索引。未知摘要占一半，其余各保护一个对象。"""
    with fixture() as (store, _):
        keys = [f"{i:064x}" for i in range(count)]
        expected = set(keys[1::2])
        with connect(store.path, write=True) as db:
            db.execute("DROP INDEX IF EXISTS leases_digest")
            db.executemany("INSERT INTO objects VALUES(?,32,'ready')", ((k,) for k in keys))
            db.executemany(
                "INSERT INTO leases VALUES(?,32,?,?,NULL)",
                ((new_id(), None if i % 2 else k, store.clock() + 3600)
                 for i, k in enumerate(keys)),
            )

        def claim() -> None:
            with connect(store.path, write=True) as db:
                rows = store.objects._claim(db, None)
                assert {r[0] for r in rows} == expected
                db.rollback()

        measure("claim_unindexed", count, repeat, claim)
        with connect(store.path, write=True) as db:
            schema.ensure_indexes(db)
        measure("claim_indexed", count, repeat, claim)


def _history(store: Store, count: int) -> None:
    """预先生成合法历史，不把造数耗时计入测量。"""
    head = load_head(store.settings)
    for seq in range(1, count + 1):
        entry = journal.Entry(
            store_id=store.id, sequence=seq, previous=head.digest,
            change=journal.Change(operation=new_id(), source=new_id(), kind="revoke"),
        )
        path = store.settings.control / "limits" / f"{seq:020}.json"
        path.write_bytes(canonical(entry.model_dump()))
        head = entry.head
    replace_head(store.settings.head, canonical(head.model_dump()))
    store.reconcile()


def limits(count: int, repeat: int) -> None:
    with fixture() as (store, owner):
        _history(store, count)
        measure("metadata", count, repeat, lambda: store.metadata(owner))
        history = journal.history
        reads: list[float] = []
        elapsed = []

        def timed(
            settings: LibrarySettings, identity: str, *, retain: bool = True,
        ) -> tuple[Head, list[journal.Entry]]:
            begin = time.perf_counter()
            result = (history(settings, identity) if retain else
                      history(settings, identity, retain=False))
            reads.append(time.perf_counter() - begin)
            return result

        for _ in range(repeat):
            source, revision = documents(store, 1, 1)
            with patch.object(journal, "history", timed):
                begin = time.perf_counter()
                result = removals.delete(store, owner, source, revision, new_id())
                elapsed.append(time.perf_counter() - begin)
            assert result["state"] == "deleted"
        checks = len(reads) // repeat
        assert checks * repeat == len(reads)
        report("delete_small", count, elapsed, checks=checks,
               history_ms=round(sum(reads) * 1000 / repeat, 3),
               per_check_ms=[round(statistics.median(reads[i::checks]) * 1000, 3)
                             for i in range(checks)])


def main() -> None:
    cases = {"listing": listing, "stages": stages, "blocks": blocks, "objects": objects,
             "limits": limits, "admission": admission_files, "collections": collections,
             "reclaim": reclaim, "delivered": delivered, "leases": leases, "recovery": recovery,
             "attachments": attachments, "versions": versions, "open_stages": open_stages}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=cases)
    parser.add_argument("--count", nargs="+", type=int, required=True)
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    lower = {"listing": max(100, args.repeat + 1), "limits": 0, "open_stages": 50}.get(args.case, 1)
    if min(args.count) < lower or args.repeat < 1:
        parser.error("当前规模不足以覆盖分页或认领，重复次数须为正")
    if args.case == "attachments" and max(args.count) > 200:
        parser.error("单件不能超过 200 MiB")
    print(json.dumps({"sqlite": sqlite3.sqlite_version, **vars(args)}), flush=True)
    for count in args.count:
        cases[args.case](count, args.repeat)


if __name__ == "__main__":
    main()
