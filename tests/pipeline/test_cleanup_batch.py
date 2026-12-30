# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""合成成稿、仅库内持有人和逐项清理期间的时序反例。"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from unittest.mock import patch

import pytest

from docrestore.persistence.database import TaskDatabase
from docrestore.pipeline.config import PipelineConfig
from docrestore.pipeline.pipeline import Pipeline
from docrestore.pipeline.task_manager import TaskManager
from docrestore.storage.base import StorageArea
from docrestore.storage.local import LocalFileSystemStorage
from docrestore.storage.output_watch import OutputWatch
from scripts.bench_task_db import _fixture


async def _add(db: TaskDatabase, name: str, path: Path) -> None:
    await db.insert_task(
        task_id=name, status="failed", image_dir="/in",
        output_dir=str(path), output_root=str(path.resolve()),
    )


@pytest.mark.parametrize("loaded", [True, False])
async def test_delivery_rechecks_only_relevant_or_uncertain_roots(
    *, loaded: bool,
) -> None:
    """打开最早的成稿，兄弟目录不应放大路径解析，旧路径和新持有人仍要核实。"""
    async with _fixture(48, 0) as (db, make, root):
        folder = root / "out/t000000"
        parent = folder.parent
        for part in ("a", "b", "c", "d", "e"):
            (folder / part).mkdir(parents=True)
        alias = parent / "alias"
        alias.symlink_to(folder / "b", target_is_directory=True)
        await _add(db, "child", folder / "a")
        await _add(db, "by_alias", alias)
        await _add(db, "sibling", folder.with_name("t0000001"))
        dotted = f"{parent}/./t000000/c/"
        await db.insert_task("dotted", "completed", "/in", dotted, output_root=dotted)
        await db.insert_task("old", "completed", "/in", str(folder / "d"))
        conn = db._get_db()
        await conn.execute(
            "UPDATE tasks SET created_at='2026-01-02' WHERE task_id NOT LIKE 't%'",
        )
        await conn.commit()
        manager = make()
        if loaded:
            assert await manager.load_persisted_tasks() == 53
        task = await manager.get_task_async("t000000")
        assert task is not None
        prefix = "outputs/t000000"
        leaves = {f"{prefix}/{part}" for part in ("a", "b", "c", "d", "e")}
        with patch.object(
            manager, "_output_prefix", wraps=manager._output_prefix,
        ) as resolve:
            async with manager.hold_result_batch(task, prefix, leaves) as held:
                assert held == {f"{prefix}/e"}
            peers = await manager._output_peers(task, prefix, include_older=True)
            assert peers.newer == leaves - {f"{prefix}/e"}
            if os.name == "posix":
                assert resolve.call_count <= 20
        # 删除仍要考虑其他目录对路径各段的引用。
        peers = await manager._output_peers(
            task, prefix, include_older=True, deleting=True,
        )
        assert str(parent / "t000047") in peers.references


@pytest.mark.parametrize("loaded", [True, False])
async def test_disjoint_cleanup_work_and_final_state(*, loaded: bool) -> None:
    count = 24
    async with _fixture(count, 1, files=True) as (db, make, root):
        manager = make()
        if loaded:
            assert await manager.load_persisted_tasks() == count
        watch = OutputWatch(root / "out")
        try:
            supported = watch.open()
        finally:
            watch.close()
        with (
            patch.object(db, "output_owners", wraps=db.output_owners) as query,
            patch.object(db, "get_task", wraps=db.get_task) as single,
            patch.object(
                manager, "_output_prefix", wraps=manager._output_prefix,
            ) as path,
        ):
            removed, failures = await manager.cleanup_tasks(["completed", "pending"])
        assert not failures
        assert removed == [f"t{i:06}" for i in range(count)]
        assert not list((root / "out").iterdir())
        assert not (await db.list_tasks()).total
        if supported:
            assert query.await_count == 1
            single.assert_not_awaited()
            assert path.call_count <= 3 * count


@pytest.mark.parametrize("observe", [True, False])
@pytest.mark.parametrize("loaded", [True, False])
async def test_malformed_claim_preserves_shared_files(
    *, observe: bool, loaded: bool,
) -> None:
    """坏标记不能被当成未认领，真实清理和逐项复核都要保护共享文件。"""
    async with _fixture(3, 1, files=True) as (db, make, root):
        conn = db._get_db()
        shared = root / "out/t000000"
        await conn.execute(
            "UPDATE tasks SET output_dir=?, output_root=? "
            "WHERE task_id='t000001'", (str(shared), str(shared)),
        )
        await conn.execute(
            "UPDATE task_results SET output_path=? WHERE task_id='t000001'",
            (str(shared / "document.md"),),
        )
        await conn.commit()
        manager = make()
        if loaded:
            assert await manager.load_persisted_tasks() == 3
        await conn.execute("UPDATE tasks SET output_claimed=2 WHERE task_id='t000001'")
        await conn.commit()
        if observe:
            deleted, errors = await manager.cleanup_tasks(["completed"])
        else:
            with patch.object(OutputWatch, "open", return_value=False):
                deleted, errors = await manager.cleanup_tasks(["completed"])
        assert deleted == ["t000000", "t000002"]
        assert [task for task, _ in errors] == ["t000001"]
        assert (shared / "document.md").read_bytes() == b"t000000"
        assert not (root / "out/t000002").exists()
        assert (await db.list_tasks()).total == 1


async def test_unloaded_malformed_task_cannot_be_deleted() -> None:
    async with _fixture(3, 1, files=True) as (db, make, root):
        conn = db._get_db()
        await conn.execute("UPDATE tasks SET pii='{' WHERE task_id='t000001'")
        await conn.commit()
        manager = make()
        deleted, errors = await manager.cleanup_tasks(["completed"])
        assert deleted == ["t000000", "t000002"]
        assert [task for task, _ in errors] == ["t000001"]
        assert not manager._tasks
        assert (root / "out/t000001/document.md").read_bytes() == b"t000001"
        assert (await db.list_tasks()).total == 1


@pytest.mark.parametrize("observe", [True, False])
@pytest.mark.parametrize("loaded", ["never", "before_damage", "after_damage"])
async def test_cleanup_rechecks_damaged_registrations(
    loaded: str, *, observe: bool,
) -> None:
    """未加载、已缓存和启动时隔离的登记都必须在物理删除前核实。"""
    async with _fixture(6, 1, files=True) as (db, make, root):
        manager = make()
        conn = db._get_db()
        await conn.execute("UPDATE tasks SET status='failed'")
        await conn.execute(
            "INSERT INTO task_output_exclusions VALUES ('t000000','outputs/旧册')",
        )
        await conn.commit()
        # 坏登记保留回收责任，随后删除同目录的正常任务也不能带走它的文件。
        shared = str(root / "out/t000001")
        await db.insert_task(
            "z-shared", "failed", "/in", shared, output_root=shared,
            created_at="2025-01-01",
        )
        if loaded == "before_damage":
            assert await manager.load_persisted_tasks() == 7
        await conn.execute(
            "INSERT INTO task_output_exclusions VALUES "
            "('t000001',CAST(X'80' AS TEXT)), ('t000002',CAST('outputs/x' AS BLOB))",
        )
        await conn.execute("UPDATE tasks SET pii='{' WHERE task_id='t000003'")
        await conn.execute(
            "UPDATE tasks SET output_superseded=2 WHERE task_id='t000004'",
        )
        await conn.commit()
        if loaded == "after_damage":
            assert await manager.load_persisted_tasks() == 3
            assert not manager._hydrated_from_db
        cached = set(manager._tasks)
        # 只固定目录监听能力，即使测试盘没有 inotify 也实际走两条清理路径。
        with (
            patch.object(manager.storage, "output_watch", autospec=True) as new_watch,
            patch.object(db, "get_task", wraps=db.get_task) as single,
        ):
            new_watch.return_value.open.return_value = observe
            new_watch.return_value.unchanged.return_value = observe
            deleted, errors = await manager.cleanup_tasks(["failed"])
        assert deleted == ["t000000", "t000005", "z-shared"]
        kept = [f"t{i:06}" for i in range(1, 5)]
        assert [key for key, _ in errors] == kept
        assert all(reason and "不存在" not in reason for _, reason in errors)
        if observe:
            single.assert_not_awaited()
        assert set(manager._tasks) == cached.intersection(kept)
        assert await db.cleanup_task_ids(["failed"]) == set(kept)
        assert {item.name for item in (root / "out").iterdir()} == set(kept)
        for key in kept:
            assert (root / "out" / key / "document.md").read_bytes() == key.encode()
            assert len(await db.get_results(key)) == 1
        assert not manager._deleting_output_prefixes


async def test_unloaded_timestamp_forms_preserve_identity() -> None:
    """旧记录的合法 ISO 写法在载入内存和按批预读时须有相同的清理结论。"""
    async with _fixture(3, 1, files=True) as (db, make, root):
        conn = db._get_db()
        await conn.executemany(
            "UPDATE tasks SET created_at=? WHERE task_id=?",
            [("2000-01-01", "t000000"), ("2000-01-01 01:12:34", "t000001"),
             ("2000-01-01T00:00:00.000Z", "t000002")],
        )
        await conn.commit()
        assert await make().cleanup_tasks(["completed"]) == (
            ["t000000", "t000001", "t000002"], [],
        )
        assert not list((root / "out").iterdir())


@pytest.mark.parametrize("observe", [True, False])
async def test_shared_ancestors_siblings_and_alias_only_in_db(*, observe: bool) -> None:
    async with _fixture(4, 1, files=True) as (db, make, root):
        manager = make()
        await manager.load_persisted_tasks()
        a, b, c, d = [root / "out" / f"t{i:06}" for i in range(4)]
        child = a / "child"
        child.mkdir()
        note = child / "document.md"
        note.write_bytes(b"preserve")
        sibling = b.with_name(b.name + "0")
        sibling.mkdir()
        link = c / "link"
        link.symlink_to(sibling, target_is_directory=True)
        await _add(db, "nested", child)
        await _add(db, "prefix", sibling)
        await _add(db, "alias", link)
        await _add(db, "same", d)
        if observe:
            deleted, errors = await manager.cleanup_tasks(["completed"])
        else:
            with patch.object(OutputWatch, "open", return_value=False):
                deleted, errors = await manager.cleanup_tasks(["completed"])
        assert not errors
        assert len(deleted) == 4
        assert not (a / "document.md").exists()
        assert note.read_bytes() == b"preserve"
        assert not b.exists()
        assert sibling.is_dir()
        assert link.is_symlink()
        assert not (c / "document.md").exists()
        assert (d / "document.md").read_bytes() == b"t000003"
        assert (await db.list_tasks()).total == 4


@pytest.mark.parametrize(
    "change", ["insert", "external", "alias", "pending", "status", "exclusion"],
)
async def test_change_after_first_file_delete(change: str) -> None:
    async with _fixture(3, 1, files=True) as (db, make, root):
        manager = make()
        await manager.load_persisted_tasks()
        first, second, third = [root / "out" / f"t{i:06}" for i in range(3)]
        peer = root / "out" / "peer"
        peer.mkdir()
        await _add(db, "peer", peer)
        storage = manager._storage
        remove = storage.delete_unshared

        async def after_first(prefix: str, refs: Mapping[str, str]) -> int:
            result = await remove(prefix, refs)
            if prefix != "outputs/t000000":
                return result
            if change == "insert":
                await _add(db, "new", second)
            elif change == "external":
                other = sqlite3.connect(root / "tasks.db")
                try:
                    with other:
                        other.execute(
                            """INSERT INTO tasks(task_id,status,output_dir,output_root,
                               image_dir,created_at,updated_at)
                               VALUES('new','failed',?,?,'','2026-01-02','')""",
                            (str(second), str(second)),
                        )
                finally:
                    other.close()
            elif change == "alias":
                peer.rmdir()
                peer.symlink_to(second, target_is_directory=True)
            elif change == "pending":
                manager.create_task("/in", output_dir=str(second))
            elif change == "exclusion":
                conn = db._get_db()
                await conn.execute(
                    "INSERT INTO task_output_exclusions VALUES "
                    "('t000001',CAST(X'80' AS TEXT))",
                )
                await conn.commit()
            else:
                await db.update_status("t000001", "failed")
                await db.update_status("t000002", "failed")
            return result

        with patch.object(storage, "delete_unshared", after_first):
            deleted, errors = await manager.cleanup_tasks(["completed"])
        assert not first.exists()
        assert (second / "document.md").read_bytes() == b"t000001"
        if change == "status":
            assert deleted == ["t000000"]
            assert [key for key, _ in errors] == ["t000001", "t000002"]
            assert (third / "document.md").read_bytes() == b"t000002"
        elif change in {"insert", "external"}:
            assert not errors
            assert len(deleted) == 3
            assert await db.get_task("new")
        else:
            assert deleted == ["t000000", "t000002"]
            assert [key for key, _ in errors] == ["t000001"]
            assert await db.cleanup_task_ids(["completed"]) == {"t000001"}


def test_lost_root_cannot_reactivate_old_snapshot(tmp_path: Path) -> None:
    parent, saved = tmp_path / "current", tmp_path / "old"
    outputs = parent / "out"
    outputs.mkdir(parents=True)
    watch = OutputWatch(outputs)
    try:
        if not watch.open():
            assert not watch.unchanged()
            return
        parent.rename(saved)
        assert not watch.unchanged()
        saved.rename(parent)
        assert not watch.unchanged()
    finally:
        watch.close()


async def test_replaced_parent_invalidates_output_watch() -> None:
    """上层目录整体换版时，旧根仍存在且没有收到移入事件。"""
    async with _fixture(0, 0) as (db, _, root):
        parent = root / "current"
        outputs = parent / "out"
        storage = LocalFileSystemStorage({
            StorageArea.OUTPUTS: outputs, StorageArea.UPLOADS: root / "in",
        })
        manager = TaskManager(Pipeline(PipelineConfig()), db=db, storage=storage)
        first, second, peer = [outputs / key for key in ("a", "b", "c")]
        for path in (first, second, peer):
            path.mkdir(parents=True)
            await _add(db, path.name, path)
        await db.update_status("c", "completed")
        remove = storage.delete_unshared

        async def swap(prefix: str, refs: Mapping[str, str]) -> int:
            result = await remove(prefix, refs)
            if prefix == "outputs/a":
                parent.rename(root / "old")
                second.mkdir(parents=True)
                (second / "document.md").write_bytes(b"preserve")
                peer.symlink_to(second, target_is_directory=True)
            return result

        with patch.object(storage, "delete_unshared", swap):
            deleted, errors = await manager.cleanup_tasks(["failed"])
        assert (second / "document.md").read_bytes() == b"preserve"
        assert deleted == ["a"]
        assert [key for key, _ in errors] == ["b"]
        assert await db.get_task("b")


async def test_target_rebound_after_ownership_check() -> None:
    """目录自身在归属核对和物理删除之间改指时，不能沿新链接删除其他成稿。"""
    async with _fixture(2, 1, files=True) as (db, make, root):
        manager = make()
        await manager.load_persisted_tasks()
        first, saved = root / "out" / "t000000", root / "out" / "saved"
        other = root / "out" / "keep"
        other.mkdir()
        await _add(db, "holder", other)
        (other / "document.md").write_bytes(b"private")
        storage = manager._storage
        remove = storage.delete_unshared

        async def rebind(prefix: str, refs: Mapping[str, str]) -> int:
            if prefix == "outputs/t000000":
                first.rename(saved)
                first.symlink_to(other, target_is_directory=True)
            return await remove(prefix, refs)

        with patch.object(storage, "delete_unshared", rebind):
            deleted, errors = await manager.cleanup_tasks(["completed"])
        assert deleted == ["t000001"]
        assert [task for task, _ in errors] == ["t000000"]
        assert await db.get_task("t000000")
        assert (other / "document.md").read_bytes() == b"private"
        assert (saved / "document.md").read_bytes() == b"t000000"


async def test_loaded_holder_rebound_in_database() -> None:
    """同一 ID 的持有人若已改指，不能用旧内存记录遮住数据库中的新归属。"""
    async with _fixture(2, 1, files=True) as (db, make, root):
        target = root / "out" / "t000000"
        peer = root / "out" / "peer"
        peer.mkdir()
        await _add(db, "holder", peer)
        manager = make()
        await manager.load_persisted_tasks()
        conn = db._get_db()
        await conn.execute(
            "UPDATE tasks SET output_dir=?,output_root=? WHERE task_id='holder'",
            (str(target), str(target)),
        )
        await conn.commit()
        deleted, errors = await manager.cleanup_tasks(["completed"])
        assert (target / "document.md").read_bytes() == b"t000000"
        assert deleted == ["t000001"]
        assert [key for key, _ in errors] == ["t000000"]
        assert not (root / "out/t000001").exists()
        assert await db.get_task("holder")


@pytest.mark.parametrize("fail", ["disk", "commit", "version"])
async def test_retry_after_failure_and_restart(fail: str) -> None:
    async with _fixture(3, 1, files=True) as (db, make, root):
        manager = make()
        await manager.load_persisted_tasks()
        calls = 0
        conn = db._get_db()
        operation = {
            "disk": (manager._storage, "delete_unshared"),
            "commit": (conn, "commit"),
            "version": (db, "output_version"),
        }[fail]
        normal = getattr(*operation)

        async def fail_once(*args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("fixture")
            return await normal(*args, **kwargs)

        with patch.object(*operation, side_effect=fail_once):
            deleted, errors = await manager.cleanup_tasks(["completed"])
        assert not manager._deleting_output_prefixes
        if fail == "version":
            assert len(deleted) == 3
            assert not errors
            return
        assert deleted == ["t000000", "t000002"]
        assert [key for key, _ in errors] == ["t000001"]
        saved = root / "out" / "t000001" / "document.md"
        assert saved.is_file() == (fail == "disk")
        await db.close()
        await db.initialize()
        restarted = make()
        assert await restarted.load_persisted_tasks() == 1
        assert await restarted.cleanup_tasks(["completed"]) == (["t000001"], [])
        assert not (await db.list_tasks()).total
        assert not list((root / "out").iterdir())


async def test_parent_exclusion_and_unclaimed_files_survive_restart() -> None:
    async with _fixture(3, 1, files=True) as (db, make, root):
        one, two, three = [root / "out" / f"t{i:06}" for i in range(3)]
        parent = root / "out" / "parent"
        parent.mkdir()
        child = parent / "child"
        one.rename(child)
        await db.insert_task(
            "parent", "failed", "/in", str(parent), output_root=str(parent),
            created_at="2025-12-31T00:00:00",
        )
        conn = db._get_db()
        await conn.execute(
            "UPDATE tasks SET output_dir=?,output_root=? WHERE task_id='t000000'",
            (str(child), str(child)),
        )
        await conn.execute(
            "UPDATE task_results SET output_path=? WHERE task_id='t000000'",
            (str(child / "document.md"),),
        )
        await conn.execute("UPDATE tasks SET output_claimed=0 WHERE task_id='t000001'")
        await conn.commit()
        manager = make()
        assert await manager.load_persisted_tasks() == 4
        deleted, errors = await manager.cleanup_tasks(["completed"])
        assert len(deleted) == 3
        assert not errors
        assert (child / "document.md").read_bytes() == b"t000000"
        assert (two / "document.md").read_bytes() == b"t000001"
        assert not three.exists()
        await db.close()
        await db.initialize()
        restored = await db.get_task("parent")
        assert restored
        assert restored.excluded_outputs == {"outputs/parent/child"}


async def test_cancel_waits_for_files_and_closes_watch() -> None:
    async with _fixture(2, 1, files=True) as (db, make, root):
        manager = make()
        await manager.load_persisted_tasks()
        storage = manager._storage
        watch = storage.output_watch()
        started, resume = asyncio.Event(), asyncio.Event()
        remove = storage.delete_unshared

        async def block(prefix: str, refs: Mapping[str, str]) -> int:
            started.set()
            await resume.wait()
            return await remove(prefix, refs)

        with (
            patch.object(storage, "delete_unshared", block),
            patch.object(storage, "output_watch", return_value=watch),
        ):
            action = asyncio.create_task(manager.cleanup_tasks(["completed"]))
            await asyncio.wait_for(started.wait(), timeout=5)
            try:
                action.cancel()
                await asyncio.sleep(0)
                action.cancel()
                await asyncio.sleep(0)
                assert not action.done()
                assert manager._deleting_output_prefixes == {"outputs/t000000"}
            finally:
                resume.set()
            with pytest.raises(asyncio.CancelledError):
                await action
        assert not watch.unchanged()
        assert not manager._deleting_output_prefixes
        assert (await db.list_tasks()).total == 2
        assert not (root / "out" / "t000000").exists()
        assert (root / "out" / "t000001" / "document.md").is_file()
        retried = await manager.cleanup_tasks(["completed"])
        assert retried == (["t000000", "t000001"], [])
