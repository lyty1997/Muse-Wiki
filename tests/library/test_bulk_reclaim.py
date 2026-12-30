# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""无主对象回收的目录同步、提交和恢复边界。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest

from docrestore.library import objects
from docrestore.library.contracts import digest, new_id
from docrestore.library.files import sync_dir
from docrestore.library.objects import Holder, RemovalDeferred
from docrestore.library.schema import connect
from docrestore.library.store import Store
from scripts.bench_library_db import Counter
from scripts.bench_library_queries import stranded, unreferenced


def _pending(store: Store) -> set[str]:
    with connect(store.path) as db:
        return {row[0] for row in db.execute(
            "SELECT digest FROM objects WHERE state='collecting'",
        )}


def test_unique_objects_share_commits_within_directory(store: Store) -> None:
    owner = Holder("stage", new_id())
    held = store.objects.put(owner, "body", b"keep")
    keys = unreferenced(store, 129)
    counter = Counter()
    with (
        patch("sqlite3.connect", new=counter.observe(sqlite3.connect)),
        patch.object(objects, "sync_dir", wraps=sync_dir) as synced,
    ):
        store.objects.collect()
    assert counter.connections <= 4
    assert synced.call_count == 2
    assert not _pending(store)
    assert store.objects.read(owner, held) == b"keep"
    assert all(not store.objects.object_path(key).exists() for key in keys)


@pytest.mark.parametrize("startup", [False, True])
def test_stranded_leases_share_commits(store: Store, *, startup: bool) -> None:
    stranded(store, 129)
    counter = Counter()
    run = store.objects.recover if startup else store.objects.collect
    with (
        patch("sqlite3.connect", new=counter.observe(sqlite3.connect)),
        patch.object(objects, "sync_dir", wraps=sync_dir) as synced,
    ):
        run()
    assert counter.connections <= (6 if startup else 4)
    assert counter.selects <= 6
    assert counter.deletes <= 4
    assert synced.call_count == 4
    assert not any(store.objects.usage().values())


def test_lease_batches_bound_declared_footprint(store: Store) -> None:
    """预留后尚未写入就中断，按声明的容量切分。"""
    mib = 1024 * 1024
    sizes = {new_id(): n for n in [3 * mib, 2 * mib, 5 * mib, 1, 1, 0, 0]}
    with connect(store.path, write=True) as db:
        db.executemany(
            "INSERT INTO leases(token,expected,expires) VALUES(?,?,?)",
            [(t, n, store.clock() - 1) for t, n in sizes.items()],
        )
    depot = store.objects
    with patch.object(depot, "_abandon", wraps=depot._abandon) as abandon:
        depot.collect()
    batches = [call.args[0] for call in abandon.call_args_list]
    assert all(
        len(batch) == 1 or sum(sizes[t] for t in batch) <= 4 * mib
        for batch in batches
    )
    assert sorted(t for batch in batches for t in batch) == sorted(sizes)
    assert not any(store.objects.usage().values())


@pytest.mark.parametrize(("size", "key"), [
    ("invalid", None), (objects.MAX_OBJECT + 1, None), (1, b"x"), (1, ""),
])
def test_bad_lease_does_not_remove_file_or_block_sibling(
    store: Store, size: str | int, key: bytes | str | None,
) -> None:
    broken, healthy = new_id(), new_id()
    depot = store.objects
    (depot.incoming / broken).write_bytes(b"x")
    (depot.incoming / healthy).write_bytes(b"y")
    expired = store.clock() - 1
    with connect(store.path, write=True) as db:
        db.executemany(
            "INSERT INTO leases VALUES(?,?,?,?,NULL)",
            [(broken, size, key, expired), (healthy, 1, None, expired)],
        )
    with pytest.raises(RemovalDeferred, match="LIBRARY_STORAGE_INVALID"):
        depot.collect()
    assert (depot.incoming / broken).read_bytes() == b"x"
    assert not (depot.incoming / healthy).exists()
    assert depot.usage()["leases"] == 1


def test_expired_lease_rechecked_before_unlink(store: Store) -> None:
    """读出候选后外部续期，在途写入、续期和被替换的文件均不能误删。"""
    active, _, renewed, _, changed = stranded(store, 5)
    depot = store.objects
    depot._writing.add(active)
    replaced = depot.incoming / changed
    replaced.write_bytes(b"replacement")
    extended = False

    @contextmanager
    def renew(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        nonlocal extended
        if write and not extended:
            with connect(path, write=True) as db:
                db.execute("UPDATE leases SET expires=? WHERE token=?",
                           (store.clock() + 100, renewed))
            extended = True
        with connect(path, write=write) as db:
            yield db

    try:
        with patch.object(objects, "connect", renew):
            depot.collect()
    finally:
        depot._writing.remove(active)
    assert extended
    assert replaced.read_bytes() == b"replacement"
    assert (depot.incoming / active).read_bytes() == b"temporary-0"
    assert (depot.incoming / renewed).read_bytes() == b"temporary-2"
    assert depot.usage()["leases"] == 2
    assert not list(depot.root.iterdir())


@pytest.mark.parametrize("fault", ["file", "sync", "commit", "crash"])
def test_reopen_stranded_batch_after_failure(store: Store, fault: str) -> None:
    """单件无权删除不能阻断其他件。目录或事务失败时整批租约留到重启。"""
    stranded(store, 4)
    depot = store.objects
    installed = depot.object_path(digest(b"temporary-1"))

    class Crash(BaseException):
        """模拟目录同步前断电。"""

    class FaultyCommit(sqlite3.Connection):
        def commit(self) -> None:
            if (fault == "commit"
                    and not self.execute("SELECT 1 FROM leases").fetchone()):
                raise sqlite3.OperationalError("提交中断")
            super().commit()

    def sync(folder: Path) -> None:
        if folder == depot.root and fault in {"sync", "crash"}:
            raise Crash if fault == "crash" else OSError
        sync_dir(folder)

    unlink = depot._unlink_unpublished

    def remove(path: Path, row: sqlite3.Row) -> None:
        if fault == "file" and path == installed:
            raise PermissionError
        unlink(path, row)

    expected = {"commit": sqlite3.OperationalError, "crash": Crash}.get(
        fault, RemovalDeferred,
    )
    with (
        patch("sqlite3.connect", new=partial(sqlite3.connect, factory=FaultyCommit)),
        patch.object(depot, "_unlink_unpublished", remove),
        patch.object(objects, "sync_dir", sync),
        pytest.raises(expected),
    ):
        depot.collect()
    assert depot.usage()["leases"] == (1 if fault == "file" else 4)
    assert installed.exists() is (fault == "file")
    assert not list(depot.incoming.iterdir())
    store.close()
    reopened = Store(store.settings)
    try:
        with patch.object(objects, "sync_dir", wraps=sync_dir) as synced:
            reopened.open()
        synced.assert_any_call(reopened.objects.incoming)
        synced.assert_any_call(reopened.objects.root)
        assert not any(reopened.objects.usage().values())
    finally:
        reopened.close()


@pytest.mark.parametrize("fault", ["sync", "commit", "interrupted"])
def test_after_unlink_before_confirmation(store: Store, fault: str) -> None:
    keys = unreferenced(store, 5)

    class Interrupted(BaseException):
        """模拟进程退出。"""

    class Connection(sqlite3.Connection):
        def commit(self) -> None:
            if not self.execute("SELECT 1 FROM objects LIMIT 1").fetchone():
                raise sqlite3.OperationalError("模拟提交失败")
            super().commit()

    if fault == "commit":
        with (
            patch("sqlite3.connect", new=partial(sqlite3.connect, factory=Connection)),
            pytest.raises(sqlite3.OperationalError, match="模拟提交失败"),
        ):
            store.objects.collect()
    else:
        error = OSError if fault == "sync" else Interrupted
        with (
            patch.object(objects, "sync_dir", side_effect=error),
            pytest.raises(RemovalDeferred if fault == "sync" else Interrupted),
        ):
            store.objects.collect()
    assert _pending(store) == set(keys)
    assert not list(store.objects.root.iterdir())
    store.close()
    reopened = Store(store.settings)
    try:
        with patch.object(objects, "sync_dir", wraps=sync_dir) as sync:
            reopened.open()
        sync.assert_any_call(reopened.objects.root)
        assert not any(reopened.objects.usage().values())
    finally:
        reopened.close()


@pytest.mark.parametrize("fault", ["replaced", "lease"])
def test_revalidate_after_directory_sync(store: Store, fault: str) -> None:
    keys = unreferenced(store, 4)
    target = store.objects.object_path(keys[0])

    def change(path: Path) -> None:
        sync_dir(path)
        if fault == "replaced":
            target.write_bytes(b"different")
        else:
            with connect(store.path, write=True) as db:
                db.execute("INSERT INTO leases VALUES(?,32,?,?,NULL)",
                           (new_id(), keys[0], store.clock() + 3600))

    with patch.object(objects, "sync_dir", change), pytest.raises(RemovalDeferred):
        store.objects.collect()
    assert _pending(store) == {keys[0]}
    assert not any(store.objects.object_path(k).exists() for k in keys[1:])
    if fault == "replaced":
        assert target.read_bytes() == b"different"
    else:
        assert store.objects.usage()["leases"] == 1
