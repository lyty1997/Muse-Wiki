# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""删除所有版本。停读、逻辑清理、文件复核各自耐久，允许按同一操作续办。"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing

from .cleanup import settle_objects
from .contracts import LibraryError, Principal, canonical, digest
from .journal import Change, apply_limit
from .schema import connect
from .sources import missing, visible
from .staging import timestamp
from .store import Store

logger = logging.getLogger(__name__)

_STATUS = """
SELECT r.source,operation,visibility,effective,state,error,shared,expected,
    (SELECT count(*) FROM pending_objects p WHERE p.source=r.source) AS pending
FROM restrictions r JOIN erasures e ON r.source=e.source WHERE r.reason='delete'
"""


def _view(row: sqlite3.Row) -> dict[str, object]:
    return {
        "source_id": row["source"], "operation_id": row["operation"],
        "state": row["state"], "stopped_at": timestamp(row["effective"]),
        "visibility_version": row["visibility"], "reason": row["error"],
        "pending_objects": row["pending"], "shared_objects": row["shared"],
        "retryable": row["state"] != "deleted",
    }


def lookup(
    store: Store, principal: Principal, operation: str,
) -> dict[str, object] | None:
    principal.require(store.id, write=True)
    with store.lock, connect(store.path) as db:
        row = db.execute(_STATUS + " AND operation=?", (operation,)).fetchone()
        if not row:
            return None
        store.journal.guard(db)
        return _view(row)


def pending(
    store: Store, principal: Principal, library: str,
) -> dict[str, object]:
    principal.require(store.id, write=True)
    principal.require(library, write=True)
    with store.lock, connect(store.path) as db:
        store.journal.guard(db)
        with closing(db.execute(
            _STATUS + " AND state<>'deleted' ORDER BY effective DESC,operation",
        )) as rows:
            return {"items": [_view(row) for row in rows]}


def stop(
    store: Store, principal: Principal, source: str, expected: str, key: str,
) -> dict[str, object]:
    """到此返回时，独立终点和主库停读均已提交。断在两者之间只能重放限制。"""
    principal.require(store.id, write=True)
    operation = digest(canonical(["delete", store.id, principal.owner_id, key]))[:32]
    with store.lock:
        with connect(store.path, write=True) as db:
            store.journal.guard(db)
            previous = db.execute(_STATUS + " AND operation=?", (operation,)).fetchone()
            if previous:
                if previous["source"] != source or previous["expected"] != expected:
                    raise LibraryError("IDEMPOTENCY_CONFLICT")
                return _view(previous)
            row = visible(db, principal, source)
            if row["current_revision_id"] != expected:
                raise LibraryError("REVISION_CHANGED")
            change = Change(
                operation=operation, source=source, kind="delete", old=expected,
            )
            store.journal.intent(db, change)
            apply_limit(db, change, store.clock(), "delete")
            saved = db.execute(_STATUS + " AND operation=?", (operation,)).fetchone()
            state = _view(saved)
        store.reconcile()
        return state


def detach(db: sqlite3.Connection, source: str) -> None:
    """先登记可能失去所有者的字节，同一事务中按来源撤销材料、引用和版本。"""
    if not db.execute(
        "SELECT 1 FROM restrictions WHERE source=? AND state='stopped'", (source,),
    ).fetchone():
        return
    db.execute(
        """INSERT INTO pending_objects
        SELECT DISTINCT ?,f.digest FROM revisions r CROSS JOIN refs f ON r.id=f.holder
        WHERE r.source=? AND f.scope='revision'""", (source, source),
    )
    # 材料指向引用，先移除外键子项。修订仍在时可一次撤回所有版本的独立引用。
    db.execute(
        """DELETE FROM artifacts WHERE revision IN
        (SELECT id FROM revisions WHERE source=?)""", (source,),
    )
    db.execute(
        """DELETE FROM refs WHERE scope='revision' AND holder IN
        (SELECT id FROM revisions WHERE source=?)""", (source,),
    )
    db.execute("DELETE FROM sources WHERE id=?", (source,))
    db.execute(
        "UPDATE restrictions SET state='cleaning',error=NULL WHERE source=?",
        (source,),
    )


def _settle(store: Store, db: sqlite3.Connection, source: str) -> None:
    shared, error = settle_objects(store, db, source, stage=False)
    db.execute("UPDATE erasures SET shared=shared+? WHERE source=?", (shared, source))
    db.execute(
        """UPDATE restrictions SET state=?,error=?
        WHERE source=? AND state='cleaning'""",
        ("cleaning" if error else "deleted", error, source),
    )


def clean(store: Store, operation: str | None = None) -> None:
    """重启、定期复扫和显式重试共用。某来源的清理失败不改变其他来源的完成状态。"""
    with store.lock:
        with connect(store.path) as db:
            selection = "SELECT source FROM restrictions WHERE state<>'deleted'"
            rows = db.execute(selection) if operation is None else db.execute(
                selection + " AND operation=?", (operation,),
            )
            targets = [r[0] for r in rows]
            if not targets:
                return
            store.journal.guard(db)
        for source in targets:
            try:
                with connect(store.path, write=True) as db:
                    detach(db, source)
            except (OSError, sqlite3.Error, LibraryError) as exc:
                logger.warning("来源记录待清理，错误类型 %s", type(exc).__name__)
                with connect(store.path, write=True) as db:
                    db.execute(
                        "UPDATE restrictions SET error='CLEANUP_FAILED' WHERE source=?",
                        (source,),
                    )
        try:
            store.objects.collect()
        except (OSError, sqlite3.Error, LibraryError) as exc:
            logger.warning("来源对象待清理，错误类型 %s", type(exc).__name__)
        with connect(store.path, write=True) as db:
            for source in targets:
                _settle(store, db, source)


def retry(
    store: Store, principal: Principal, operation: str,
) -> dict[str, object]:
    if not lookup(store, principal, operation):
        raise missing()
    return _finish(store, principal, operation)


def _finish(
    store: Store, principal: Principal, operation: str,
) -> dict[str, object]:
    """新请求已由 stop 取得操作，外部重试则由 lookup 独立核验。"""
    clean(store, operation)
    state = lookup(store, principal, operation)
    if not state:
        raise missing()
    return state


def delete(
    store: Store, principal: Principal, source: str, expected: str, key: str,
) -> dict[str, object]:
    accepted = stop(store, principal, source, expected, key)
    return _finish(store, principal, str(accepted["operation_id"]))
