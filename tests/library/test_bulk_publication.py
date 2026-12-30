# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""任务交付的批量对象发布，覆盖同批复用、配额、打断和最后一次复验。"""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import BinaryIO
from unittest.mock import patch

import pytest

from docrestore.library import objects
from docrestore.library.contracts import LibraryError, digest, new_id
from docrestore.library.delivery import (
    Delivery, Material, ReadingUnit, TaskInput, WatchedFiles,
)
from docrestore.library.files import sync_dir
from docrestore.library.objects import LEASE_SECONDS, Holder, Role
from docrestore.library.schema import connect
from docrestore.library.settings import LibrarySettings
from docrestore.library.staging import attempt_for
from docrestore.library.store import Store
from docrestore.models import PipelineResult
from scripts.bench_library_db import Counter

from .conftest import Clock

_HOLDER = Holder("operation", "fixture")


def test_same_bytes_distinct_references_and_bounded_queries(store: Store) -> None:
    items: list[tuple[Role, bytes]] = [("body", bytes([i])) for i in range(16)]
    refs = store.objects.put_many(_HOLDER, items)
    observer = Counter()
    with patch("sqlite3.connect", new=observer.observe(sqlite3.connect)):
        again = store.objects.put_many(_HOLDER, items)
    assert observer.connections <= 4
    assert observer.selects <= 3
    assert [ref.sha256 for ref in again] == [ref.sha256 for ref in refs]
    assert len({ref.id for ref in refs + again}) == 32
    store.objects.release(_HOLDER, again)
    assert list(store.objects.read_many(_HOLDER, refs)) == [raw for _, raw in items]


def test_split_by_bytes_and_roles(store: Store) -> None:
    large = b"x" * (4 * 1024 * 1024 + 1)
    items: list[tuple[Role, bytes]] = [
        ("body", b"same"), ("original", b"same"), ("attachment", large),
        ("comparison", b"other"),
    ]
    observer = Counter()
    with patch("sqlite3.connect", new=observer.observe(sqlite3.connect)):
        refs = store.objects.put_many(_HOLDER, items)
    assert observer.connections == 9
    assert len({ref.id for ref in refs}) == 4
    assert [ref.role for ref in refs] == [role for role, _ in items]
    assert list(store.objects.read_many(_HOLDER, refs)) == [data for _, data in items]
    with pytest.raises(LibraryError, match="LIBRARY_NOT_FOUND"):
        store.objects.read(_HOLDER, refs[1].model_copy(update={"role": "body"}))


def test_capacity_prefix_and_failed_second_part(settings: LibrarySettings) -> None:
    store = Store(settings.model_copy(update={"quota_bytes": 4}))
    store.open()
    try:
        saved = store.objects.put_many(_HOLDER, [("body", b"ab")] * 3)
        assert len({r.id for r in saved}) == 3
        with pytest.raises(LibraryError, match="LIBRARY_QUOTA_EXCEEDED"):
            store.objects.put_many(_HOLDER, [("body", b"cd"), ("body", b"ef")])
        assert list(store.objects.read_many(_HOLDER, saved)) == [b"ab"] * 3
        assert store.objects.usage() == {
            "refs": 3, "actual": 2, "registered": 2, "reserved": 0,
            "extra": 0, "collecting": 0, "leases": 0,
        }
    finally:
        store.close()


def test_failed_temporary_waits_for_other_writer(store: Store) -> None:
    blocked, resume, failed = Event(), Event(), Event()
    original = objects._stream

    def write(stream: BinaryIO, path: Path, expected: int) -> str:
        if expected == 1:
            assert blocked.wait(10)
            failed.set()
            raise OSError("临时文件失败")
        blocked.set()
        assert resume.wait(10)
        return original(stream, path, expected)

    items: list[tuple[Role, bytes]] = [("body", b"x"), ("original", b"yy")]
    with (
        patch.object(objects, "_stream", write),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        operation = pool.submit(store.objects.put_many, _HOLDER, items)
        try:
            assert failed.wait(10)
            assert not operation.done()
            assert store.objects.usage()["leases"] == 2
            assert not list(store.objects.root.iterdir())
        finally:
            resume.set()
        with pytest.raises(OSError, match="临时文件失败"):
            operation.result()
    assert not any(store.objects.usage().values())
    assert not list(store.objects.incoming.iterdir())


@pytest.mark.parametrize("point", ["_install", "_register"])
def test_batch_interrupt_and_reopen(store: Store, point: str) -> None:
    class Crash(BaseException):
        """进程中断，无异常补偿。"""

    kept = store.objects.put(_HOLDER, "body", b"kept")
    with patch.object(store.objects, point, side_effect=Crash), pytest.raises(Crash):
        store.objects.put_many(_HOLDER, [
            ("original", b"kept"), ("body", b"new"), ("attachment", b"new"),
        ])
    assert store.objects.usage()["leases"] == 3
    store.close()
    restarted = Store(store.settings)
    restarted.open()
    try:
        assert restarted.objects.read(_HOLDER, kept) == b"kept"
        assert not restarted.objects.object_path(digest(b"new")).exists()
        assert not list(restarted.objects.incoming.iterdir())
        assert restarted.objects.usage()["leases"] == 0
        assert restarted.objects.usage()["refs"] == 1
    finally:
        restarted.close()


def test_expiry_after_install_rolls_back_batch(store: Store, clock: Clock) -> None:
    def expire(path: Path) -> None:
        sync_dir(path)
        if path == store.objects.root:
            clock.now += LEASE_SECONDS

    with (
        patch.object(objects, "sync_dir", expire),
        pytest.raises(LibraryError, match="LEASE_EXPIRED"),
    ):
        store.objects.put_many(_HOLDER, [("body", b"one"), ("original", b"two")])
    assert not any(store.objects.usage().values())


@pytest.mark.parametrize("fault", ["file", "verify", "none"])
def test_delivery_compensates_exact_refs(
    store: Store, tmp_path: Path, fault: str,
) -> None:
    attempt = attempt_for(new_id())
    kept = store.objects.put(attempt.holder, "original", b"0")
    output = tmp_path / "delivered"
    output.mkdir()
    watched = WatchedFiles(output, output)
    photo = output / "a.jpg"
    photo.write_bytes(b"image")
    assert watched.read(photo) == b"image"
    units = [ReadingUnit(f"{i}.txt", str(i).encode()) for i in range(17)]
    units[-1].assets.append(Material("a.jpg", "image/jpeg", "attachment", photo))
    delivery = Delivery(
        output, None, PipelineResult(output / "document.md", ""),
        TaskInput(kind="task_result", task_id=new_id(), result_index=0),
        False, "code", watched, units=units,
    )
    if fault == "file":
        photo.write_bytes(b"other")
    if fault == "none":
        item = delivery.save(store, attempt)
        assert [u.name for u in item.units] == [u.name for u in units]
        assert list(store.objects.read_many(attempt.holder, item.refs)) == [
            *(unit.body for unit in units), b"image",
        ]
        assert item.units[-1].assets[0].ref.role == "attachment"
    else:
        with (
            patch.object(
                watched, "verify", side_effect=LibraryError("SNAPSHOT_CHANGED"),
            ) as verify,
            pytest.raises(LibraryError, match="SNAPSHOT_CHANGED"),
        ):
            delivery.save(store, attempt)
        assert verify.call_count == int(fault == "verify")
        assert store.objects.usage()["refs"] == 1
    assert store.objects.read(attempt.holder, kept) == b"0"
    assert not store.objects.usage()["leases"]
    with connect(store.path) as db:
        for table in ("stages", "sources", "jobs"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()  # noqa: S608
