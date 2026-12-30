# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""校验查询增量和失效反例，使用真实临时资料库与磁盘正文。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from docrestore.library import (
    backup, journal, removals, restore, schema, snapshot, sources,
)
from docrestore.library.contracts import LibraryError, Principal, new_id
from docrestore.library.store import Store, load_head
from scripts.bench_library_db import Counter, documents, revision_chain


def test_revision_cascade_includes_replaced_jobs(store: Store) -> None:
    """同一来源的历史作业很多时，级联删除也应接近按修订数线性增长。"""
    def cost(count: int) -> int:
        source, _ = revision_chain(store, count, with_jobs=True)
        counter = Counter()
        with schema.connect(store.path, write=True) as db:
            db.set_progress_handler(counter.tick, 1000)
            db.execute("DELETE FROM sources WHERE id=?", (source,))
            db.set_progress_handler(None, 0)
            assert not db.execute("SELECT 1 FROM revisions").fetchone()
            assert not db.execute("SELECT 1 FROM jobs").fetchone()
        return counter.ticks

    small, large = cost(128), cost(256)
    assert 0 < small < large <= 3 * small


def test_stop_clears_old_leases_without_rewriting_history(store: Store) -> None:
    """旧行若仍留有租约或截止时间，停读也要撤回。其余已替代的作业无需重新写。"""
    source, latest = revision_chain(store, 128, with_jobs=True)
    other, _ = revision_chain(store, 2, with_jobs=True)
    with schema.connect(store.path, write=True) as db:
        db.execute(
            """UPDATE jobs SET lease='old' WHERE source=? AND generation=1
            AND kind='fulltext'""", (source,),
        )
        db.execute(
            "UPDATE jobs SET deadline=1 WHERE source=? AND generation=2", (source,),
        )
        before = db.total_changes
        change = journal.Change(
            operation=new_id(), source=source, old=latest, kind="delete",
        )
        journal.apply_limit(db, change, store.clock(), "delete")
        assert db.total_changes - before < 16
        assert not db.execute(
            """SELECT 1 FROM jobs WHERE source=? AND
            (state<>'superseded' OR lease IS NOT NULL OR deadline IS NOT NULL)""",
            (source,),
        ).fetchone()
        assert db.execute(
            "SELECT count(*) FROM jobs WHERE source=? AND state='waiting'", (other,),
        ).fetchone()[0] == 2


@pytest.mark.parametrize("failure", ["write", "snapshot", "blocks"])
def test_error_allows_immediate_recovery(
    store: Store, owner: Principal, failure: str,
) -> None:
    """保留异常栈和未耗尽的游标时，下一连接仍应能立即提交补偿写入。"""
    source, revision = documents(store, 6, 1)
    head = load_head(store.settings)

    def interrupt() -> None:
        if failure == "write":
            with schema.connect(store.path, write=True) as db:
                cursor = db.executemany(
                    "UPDATE library SET visibility=visibility+?", [(1,), (2,)],
                )
                assert cursor.rowcount == 2
                raise LibraryError("LEASE_EXPIRED")
        elif failure == "snapshot":
            with schema.connect(store.path) as db, patch.object(
                snapshot, "_unit", side_effect=snapshot.invalid(),
            ):
                snapshot.verify_formal(db, store.objects.root, head, restored=True)
        else:
            with patch.object(store.objects, "verify", side_effect=sources.missing()):
                sources.blocks(store, owner, source, revision, None, None, 6)

    with pytest.raises(LibraryError) as caught:
        interrupt()
    with closing(sqlite3.connect(store.path, timeout=0)) as recovery:
        recovery.execute("BEGIN IMMEDIATE")
        assert recovery.execute("SELECT visibility FROM library").fetchone() == (1,)
        recovery.execute("UPDATE library SET visibility=visibility+1")
        recovery.commit()
    assert caught.value.code == {
        "write": "LEASE_EXPIRED", "snapshot": "BACKUP_INVALID",
        "blocks": "LIBRARY_NOT_FOUND",
    }[failure]


def test_verification_reads_whole_groups(store: Store) -> None:
    """增加修订、单元、块和锚点不再增加数据库往返。"""
    head = load_head(store.settings)

    def inspect() -> int:
        statements: list[str] = []
        with schema.connect(store.path) as db:
            db.set_trace_callback(statements.append)
            snapshot.verify_formal(db, store.objects.root, head, restored=True)
        return sum(sql.lstrip().upper().startswith("SELECT") for sql in statements)

    documents(store, 1, 1)
    single = inspect()
    documents(store, 18, 8)
    assert inspect() <= single + 1


def test_missing_or_reassigned_proof_is_refused(store: Store) -> None:
    """构造符合外键、仍有其他锚点或材料的反例。逐个回滚再确认原件可读。"""
    documents(store, 3, 3)
    head = load_head(store.settings)
    with schema.connect(store.path, write=True) as db:
        for change in (
            "DELETE FROM anchors WHERE rowid=1",
            "UPDATE anchors SET ordinal=2 WHERE rowid=1",
            "UPDATE artifacts SET unit=(SELECT id FROM units WHERE ordinal=1) "
            "WHERE rowid=1",
            "UPDATE blocks SET position=20 WHERE position=1",
            "UPDATE refs SET holder='wrong' WHERE rowid=1",
        ):
            db.execute("SAVEPOINT example")
            assert db.execute(change).rowcount == 1
            assert not db.execute("PRAGMA foreign_key_check").fetchone()
            with pytest.raises(LibraryError, match="BACKUP_INVALID"):
                snapshot.verify_formal(db, store.objects.root, head, restored=True)
            db.execute("ROLLBACK TO example")
            db.execute("RELEASE example")
        result = snapshot.verify_formal(db, store.objects.root, head, restored=True)
        assert result["blocks"] == result["anchors"] == 9


def test_older_formal_copy_replays_delete(store: Store, owner: Principal) -> None:
    old = documents(store, 4, 2)
    current = documents(store, 1, 2)
    # 模拟同版本、只含迁移内嵌索引的旧备份，不重写受保护的备份清单。
    with patch.object(schema, "ensure_indexes", return_value=None):
        manifest = backup.create(store, owner, backup.BackupRequest(formal_only=True))
    folder = store.settings.library_root / "backups" / manifest.backup_id
    assert removals.delete(store, owner, *old, new_id())["state"] == "deleted"
    store.close()
    result = restore.restore(store.settings, folder, publish=True)
    assert result.removed_sources == result.sources == 1
    assert snapshot.inspect_file(folder / "library.db") == manifest.database
    reopened = Store(store.settings)
    reopened.open()
    try:
        with pytest.raises(LibraryError, match="LIBRARY_NOT_FOUND"):
            sources.blocks(reopened, owner, *old, None, None, 2)
        assert sources.blocks(reopened, owner, *current, None, None, 2)["blocks"]
    finally:
        reopened.close()


def test_query_indexes_retry_without_version_change(store: Store) -> None:
    documents(store, 2, 2)
    store.close()
    with schema.connect(store.path, write=True) as db:
        db.execute("DROP INDEX revisions_parent")
        db.execute("DROP INDEX artifacts_unit")
    original = schema.ensure_indexes

    def interrupt(db: sqlite3.Connection) -> None:
        original(db)
        raise InterruptedError

    with patch.object(schema, "ensure_indexes", interrupt), pytest.raises(
        InterruptedError,
    ):
        schema.migrate(store.path, store.id)
    with schema.connect(store.path) as db:
        assert not db.execute("PRAGMA index_info(artifacts_unit)").fetchall()
    for _ in range(2):
        schema.migrate(store.path, store.id)
        with schema.connect(store.path) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == schema.VERSION
            assert db.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 2
            parents = db.execute("PRAGMA index_info(revisions_parent)").fetchall()
            materials = db.execute("PRAGMA index_info(artifacts_unit)").fetchall()
            assert [r[2] for r in parents] == ["source", "parent"]
            assert [r[2] for r in materials] == ["revision", "unit"]
