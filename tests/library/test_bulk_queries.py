# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""资料库查询规模、权限及跨事务的实物反例。"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from unittest.mock import patch

import pytest
from httpx import AsyncClient

from docrestore.library import admission, cleanup, grants, sources, stage_views, staging
from docrestore.library.contracts import LibraryError, Principal, new_id
from docrestore.library.objects import Holder
from docrestore.library.preparation import _pending
from docrestore.library.schema import connect
from docrestore.library.selection import Collection
from docrestore.library.store import Store
from scripts.bench_library_db import Counter, documents
from scripts.bench_library_queries import _history, _stages, request, submission

from .conftest import Clock


@contextmanager
def observe() -> Iterator[Counter]:
    count = Counter()
    with patch("sqlite3.connect", new=count.observe(sqlite3.connect)):
        yield count


@pytest.mark.parametrize("fault", ["middle", "missing", "extra"])
async def test_guard_rechecks_entire_history_per_request(
    store: Store, desk: AsyncClient, fault: str,
) -> None:
    """先成功读一次。终点不动，改中间记录且保持长度、修改时间和合法 JSON。"""
    _history(store, 5)
    url = f"libraries/{store.id}/entries"
    assert (await desk.get(url)).status_code == 200
    folder = store.settings.control / "limits"
    middle = folder / f"{3:020}.json"
    previous = middle.stat()
    if fault == "missing":
        middle.unlink()
    elif fault == "extra":
        (folder / "extra.json").write_bytes(middle.read_bytes())
    else:
        raw = middle.read_bytes()
        offset = raw.index(b'"source":"') + len(b'"source":"')
        changed = b"a" if raw[offset] != ord("a") else b"b"
        middle.write_bytes(raw[:offset] + changed + raw[offset + 1:])
        os.utime(middle, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        assert middle.stat().st_size == previous.st_size
        assert middle.stat().st_mtime_ns == previous.st_mtime_ns
    denied = await desk.get(url)
    assert denied.status_code == 503
    assert "LIBRARY_HEAD_UNCERTAIN" in denied.text


def test_entries_share_two_queries_per_page(store: Store, owner: Principal) -> None:
    pairs = sorted(((new_id(), new_id()) for _ in range(51)), reverse=True)
    with connect(store.path, write=True) as db:
        for source, revision in pairs:
            db.execute("INSERT INTO sources VALUES(?,'owner',?,'s',1,?,1)",
                       (source, store.id, revision))
            db.execute("INSERT INTO revisions VALUES(?,?,NULL,1,'{}','','{}')",
                       (revision, source))
            db.execute("INSERT INTO collections VALUES(?,'owner',?,'c',1)",
                       (source, store.id))
            db.execute("INSERT INTO memberships VALUES(?,?)", (source, source))
            db.execute(
                """INSERT INTO jobs VALUES(?,?,?,1,'fulltext','local-v1',0,
                'waiting',NULL,NULL,NULL)""", (new_id(), source, revision),
            )
    with observe() as one:
        sources.entries(store, owner, store.id, None, 1)
    with observe() as many:
        page = sources.entries(store, owner, store.id, None, 25)
    assert many.selects <= one.selects + 1
    items, token = page["items"], page["next_cursor"]
    assert isinstance(items, list)
    assert isinstance(token, str)
    rest = sources.entries(store, owner, store.id, token, 50)["items"]
    assert isinstance(rest, list)
    for (source, _), summary in zip(pairs, items + rest, strict=True):
        assert summary["source_id"] == source
        assert summary["collections"] == [source]
        assert [job["kind"] for job in summary["jobs"]] == ["fulltext"]
    grant = grants.authorize(store, owner, pairs[-1][0])
    with connect(store.path, write=True):
        limited = sources.entries(store, grant, store.id, None, 25)
    assert limited["collections"] == []
    assert limited["next_cursor"] is None
    assert limited["items"] == [{**rest[-1], "jobs": [], "collections": []}]


def test_details_read_only_current_metadata(store: Store, owner: Principal) -> None:
    """当前版本由登记确定。取回旧版标识无需将所有旧版报告解码到 Python。"""
    source, current = documents(store, 1, 1)
    other = new_id()
    with connect(store.path, write=True) as db:
        db.execute(
            """INSERT INTO revisions SELECT ?,source,NULL,created,
            replace(metadata,'合成记录','旧版材料'),fingerprint,facets
            FROM revisions WHERE id=?""", (other, current),
        )
    seen: list[str] = []

    def decode(raw: bytes) -> str:
        value = raw.decode()
        if "旧版材料" in value:
            seen.append(value)
        return value

    with connect(store.path) as db:
        db.text_factory = decode
        with patch.object(sources, "connect", return_value=nullcontext(db)):
            info = sources.info(store, owner, source)
    versions = info["revisions"]
    assert isinstance(versions, list)
    assert [v["revision_id"] for v in versions] == [other, current]
    metadata = info["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["name"] == "合成记录"
    assert not seen


def test_collection_batches_recheck_versions(store: Store, owner: Principal) -> None:
    stage = staging.publish_stage(store, submission(store, owner, 1))
    keys = [Collection(id=new_id(), version=i + 1) for i in range(257)]
    with connect(store.path, write=True) as db:
        db.executemany(
            "INSERT INTO collections VALUES(?,'owner',?,'c',?)",
            ((k.id, store.id, k.version) for k in keys),
        )
    action = request(store, owner, stage)
    approval = action.approval.model_copy(update={"collections": keys})
    action = replace(action, approval=approval, fingerprint=approval.fingerprint(stage))
    with observe() as calls:
        assert admission.compare(store, owner, stage, approval)["changed"]
    assert calls.selects <= 5
    for version, holder in ((2, "owner"), (keys[-1].version, "other")):
        with connect(store.path, write=True) as db:
            db.execute("UPDATE collections SET version=?,owner=? WHERE id=?",
                       (version, holder, keys[-1].id))
        with pytest.raises(LibraryError, match="COLLECTION_CHANGED"):
            action.commit(store)
        with connect(store.path, write=True) as db:
            assert not db.execute("SELECT 1 FROM sources").fetchone()
            db.execute("UPDATE collections SET owner='owner',version=? WHERE id=?",
                       (keys[-1].version, keys[-1].id))
    assert action.commit(store)["state"] == "admitted"
    with connect(store.path) as db:
        assert {r[0] for r in db.execute("SELECT collection FROM memberships")} == {
            k.id for k in keys
        }


def test_restart_and_sweep_ignore_closed_operations(store: Store) -> None:
    with connect(store.path, write=True) as db:
        db.executemany(
            """INSERT INTO operations VALUES(?,'owner','b',0,?,1,1,'dismissed',
            'paste',NULL,NULL,?,'f')""",
            ((new_id(), i, new_id()) for i in range(3000)),
        )
    with observe() as queries:
        assert not _pending(store)
        cleanup.sweep(store)
    assert queries.ticks < 5


@pytest.mark.parametrize("pending", [True, False])
def test_stage_pages_bound_work_for_dense_and_empty_groups(
    store: Store, owner: Principal, *, pending: bool,
) -> None:
    keys = _stages(store, 3000, pending=pending)
    with observe() as cost:
        groups: tuple[staging.Group, ...] = (
            "pending", "exported", "isolated", "cleanup",
        )
        for group in groups:
            result = stage_views.operations(store, owner, group, None, 25)
            items = result["items"]
            assert isinstance(items, list)
            if pending and group == "pending":
                assert [i["operation_id"] for i in items] == keys[:-26:-1]
                assert result["next_cursor"]
            else:
                assert not items
                assert not result["next_cursor"]
    assert cost.ticks < 20


def test_sparse_stage_page_with_late_matches_and_expiry(
    store: Store, owner: Principal, clock: Clock,
) -> None:
    keys = _stages(store, 600, pending=True)
    with connect(store.path, write=True) as db:
        db.executemany(
            "UPDATE stages SET state='exported' WHERE op=?",
            [(k,) for k in keys[:51] + keys[-1:]],
        )
        db.execute("UPDATE stages SET expires=? WHERE op=?", (clock.now, keys[1]))
        db.execute(
            "UPDATE stages SET state='discarding',outcome='discarded' WHERE op=?",
            (keys[0],),
        )
    cursor: str | None = None
    actual: list[str] = []
    for _ in range(2):
        result = stage_views.operations(store, owner, "exported", cursor, 25)
        rows, token = result["items"], result["next_cursor"]
        assert isinstance(rows, list)
        assert len(rows) == 25
        actual.extend(r["operation_id"] for r in rows)
        assert token is None or isinstance(token, str)
        cursor = token
    assert not cursor
    assert actual == [keys[-1], *reversed(keys[2:51])]
    cleanup_rows = stage_views.operations(store, owner, "cleanup", None, 25)["items"]
    assert isinstance(cleanup_rows, list)
    assert [(r["operation_id"], r["state"]) for r in cleanup_rows] == [
        (keys[1], "expired"), (keys[0], "discarding"),
    ]


def test_block_page_and_point_are_bounded(store: Store, owner: Principal) -> None:
    pair = documents(store, 40, 3)
    other = documents(store, 1, 1)
    with observe() as many:
        page = sources.blocks(store, owner, *pair, None, None, 100)
    assert many.connections == 1
    rows = page["blocks"]
    assert isinstance(rows, list)
    assert [r["position"] for r in rows] == list(range(100))
    block = rows[-1]["block_id"]
    # 另一连接持有写意向。点查不生成游标，仍应能读取现有版本。
    with connect(store.path, write=True), observe() as one:
        point = sources.blocks(store, owner, *pair, block, None, 25)
    assert point["blocks"] == [rows[-1]]
    assert point["next_cursor"] is None
    assert many.selects <= one.selects + 1
    with pytest.raises(LibraryError, match="LIBRARY_NOT_FOUND"):
        sources.blocks(store, owner, *other, block, None, 25)
    with pytest.raises(LibraryError, match="INVALID_CURSOR"):
        sources.blocks(store, owner, *pair, block, "cursor", 25)


@pytest.mark.parametrize("fault", [
    "UPDATE refs SET holder='other' WHERE rowid=1",
    "UPDATE refs SET expires=1 WHERE rowid=1",
    "UPDATE refs SET role='original' WHERE rowid=1",
    "DELETE FROM anchors WHERE rowid=1",
    "UPDATE artifacts SET unit=(SELECT id FROM units WHERE ordinal=1) WHERE rowid=1",
    "UPDATE objects SET state='collecting'",
])
def test_page_cannot_borrow_other_units_evidence(
    store: Store, owner: Principal, fault: str,
) -> None:
    pair = documents(store, 2, 3)
    with connect(store.path, write=True) as db:
        assert db.execute(fault).rowcount == 1
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    with pytest.raises(LibraryError, match="LIBRARY_NOT_FOUND|LIBRARY_STORAGE_INVALID"):
        sources.blocks(store, owner, *pair, None, None, 25)


def test_admission_rechecks_all_batches(store: Store, owner: Principal) -> None:
    item = submission(store, owner, 257)
    with observe() as published:
        stage = staging.publish_stage(store, item)
    assert published.connections <= 8
    with observe() as previewed:
        preview = stage_views.preview(store, owner, stage)
    assert previewed.selects < 15
    units = preview["units"]
    assert isinstance(units, list)
    assert [u["name"] for u in units] == [unit.name for unit in item.units]
    action = request(store, owner, stage)
    last = item.units[-1].body.id
    with connect(store.path, write=True) as db:
        db.execute("UPDATE refs SET holder='other' WHERE id=?", (last,))
    with pytest.raises(LibraryError, match="SNAPSHOT_CHANGED"):
        action.commit(store)
    with connect(store.path, write=True) as db:
        assert not db.execute("SELECT 1 FROM sources").fetchone()
        db.execute("UPDATE refs SET holder=? WHERE id=?", (stage, last))
    with observe() as saved:
        result = action.commit(store)
    assert result["state"] == "admitted"
    assert saved.selects < 20
    with connect(store.path) as db:
        assert db.execute("SELECT count(*) FROM units").fetchone()[0] == 257
        assert db.execute("SELECT count(*) FROM refs").fetchone()[0] == 258
        assert not db.execute("SELECT 1 FROM stage_cleanup").fetchone()


def test_stage_collection_is_scoped_and_retryable(
    store: Store, owner: Principal, clock: Clock,
) -> None:
    objects = store.objects
    other = Holder("stage", new_id())
    orphan = objects.put(other, "body", b"unrelated")
    item = submission(store, owner, 2)
    stage = staging.publish_stage(store, item)
    held = objects.put(Holder("stage", stage), "attachment", b"lease")
    busy = objects.put(Holder("stage", stage), "attachment", b"busy")
    with connect(store.path, write=True) as db:
        db.execute("DELETE FROM refs WHERE id=?", (orphan.id,))
        db.execute("INSERT INTO leases VALUES(?,5,?,?,NULL)",
                   (new_id(), held.sha256, clock.now + 100))
        # 未确定摘要的上传不能阻止其他无主文件回收。
        db.execute("INSERT INTO leases VALUES(?,1,NULL,?,NULL)",
                   (new_id(), clock.now + 100))
        staging.retire(db, stage, "discarded", clock.now)

    remove = objects._remove

    def fail_once(sha: str) -> None:
        if sha == busy.sha256:
            raise OSError("模拟文件占用")
        remove(sha)

    with patch.object(objects, "_remove", fail_once):
        cleanup.sweep(store, stage=stage)
    assert objects.object_path(orphan.sha256).is_file()
    assert objects.object_path(held.sha256).is_file()
    assert objects.object_path(busy.sha256).is_file()
    assert not objects.object_path(item.units[0].body.sha256).exists()
    with connect(store.path) as db:
        pending = {r[0] for r in db.execute("SELECT digest FROM stage_cleanup")}
        assert pending == {held.sha256, busy.sha256}
    clock.now += 101
    cleanup.sweep(store)
    assert not any(objects.usage().values())
    status = stage_views.operation_info(store, owner, item.attempt.operation_id)
    assert status["state"] == "deleted"
