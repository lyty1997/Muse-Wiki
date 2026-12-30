# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""对备份、原服务独立记录和切换前的再次复核分别构造反例。"""

from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import AsyncClient

from docrestore.library import admission, grants, removals, restore, sources
from docrestore.library.backup import stamp
from docrestore.library.contracts import LibraryError, Principal, canonical, new_id
from docrestore.library.files import publish, replace_head
from docrestore.library.journal import Change, Entry, history
from docrestore.library.settings import LibrarySettings
from docrestore.library.store import Head, Store

from .admit_support import admit, approve, choice, submit
from .conftest import Clock, make_app, make_desk, settings_at
from .restore_support import lose_primary, medium
from .stage_support import pasted, prepare


def _damage_copy(media: Path, settings: LibrarySettings, fault: str) -> None:
    obj = next((media / "objects").iterdir())
    if fault == "no_seal":
        stamp(settings, media.name).unlink()
    elif fault == "manifest":
        path = media / "manifest.json"
        row = json.loads(path.read_bytes())
        row["checkpoint"]["sequence"] = 2
        path.write_bytes(canonical(row))
    elif fault == "database":
        with (media / "library.db").open("ab") as output:
            output.write(b"wrong")
    elif fault == "no_object":
        obj.unlink()
    elif fault == "bad_digest":
        obj.write_bytes(b"x" * obj.stat().st_size)
    elif fault == "unexpected":
        (media / "objects" / new_id()).write_bytes(b"unlisted")
    else:
        assert fault == "symlink"
        elsewhere = media.parent / "another"
        obj.rename(elsewhere)
        obj.symlink_to(elsewhere)


@dataclass(frozen=True)
class _Recovery:
    root: Path
    media: Path
    old_head: bytes
    survivor: str


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def recovery_seed(tmp_path_factory: pytest.TempPathFactory) -> _Recovery:
    """用真实接口制作一次有删源记录的备份，关闭服务后才可复制。"""
    root = tmp_path_factory.mktemp("recovery")
    store = Store(settings_at(root), clock=Clock())
    store.open()
    try:
        owner = Principal(store.id, "owner")
        async with make_desk(make_app(store, owner)) as desk:
            first = await admit(desk, store, await prepare(desk, pasted("已删")))
            second = await admit(desk, store, await prepare(desk, pasted("可见")))
        grant = grants.authorize(store, owner, first["source_id"])
        await grants.revoke(store, owner, grant)
        media = medium(store, owner, root)
        old = store.settings.head.read_bytes()
        removals.delete(
            store, owner, first["source_id"], first["revision_id"], new_id(),
        )
        assert history(store.settings, store.id)[0].sequence == 2
        return _Recovery(root, media, old, second["source_id"])
    finally:
        store.close()


@pytest.fixture
def recovery_copy(tmp_path: Path, recovery_seed: _Recovery) -> _Recovery:
    """每例独占全部文件，拒绝用硬链接共享会被篡改的数据库或材料。"""
    root = shutil.copytree(recovery_seed.root, tmp_path / "instance", symlinks=True)
    media = root / recovery_seed.media.relative_to(recovery_seed.root)
    return replace(recovery_seed, root=root, media=media)


def test_intact_copy_publishes(recovery_copy: _Recovery) -> None:
    """同样的复制流程必须允许完好的备份通过，并重放一次删源。"""
    settings = settings_at(recovery_copy.root)
    report = restore.restore(settings, recovery_copy.media, publish=True)
    assert report.published
    assert report.original_preserved
    assert report.sources == report.removed_sources == 1
    reopened = Store(settings, clock=Clock())
    reopened.open()
    try:
        owner = Principal(reopened.id, "owner")
        items = sources.entries(reopened, owner, reopened.id, None, 10)["items"]
        assert isinstance(items, list)
        assert [item["source_id"] for item in items] == [recovery_copy.survivor]
    finally:
        reopened.close()


@pytest.mark.parametrize("fault", [
    "truncated", "missing_head", "old_head", "fork", "missing_control",
    "wrong_store", "no_seal", "manifest", "database", "no_object",
    "bad_digest", "unexpected", "symlink", "backup_check", "unfinished_journal",
])
def test_no_publish(recovery_copy: _Recovery, fault: str) -> None:
    settings = settings_at(recovery_copy.root)
    media = recovery_copy.media
    old = recovery_copy.old_head
    last = settings.control / "limits" / f"{2:020}.json"
    expected = "LIBRARY_HEAD_UNCERTAIN"
    if fault == "truncated":
        last.unlink()
    elif fault == "missing_head":
        settings.head.unlink()
    elif fault == "old_head":
        replace_head(settings.head, old)
    elif fault == "fork":
        row = json.loads(last.read_bytes())
        row["change"]["source"] = recovery_copy.survivor
        last.write_bytes(canonical(row))
    elif fault == "missing_control":
        settings.control.rename(recovery_copy.root / "missing")
    elif fault == "wrong_store":
        row = json.loads(settings.head.read_bytes())
        row["store_id"] = new_id()
        replace_head(settings.head, canonical(row))
    elif fault == "backup_check":
        # 原主库检查点 2，控制目录和配置同时被换成旧副本。
        last.unlink()
        replace_head(settings.head, old)
    elif fault == "unfinished_journal":
        settings.database.with_name("library.db-journal").touch()
        expected = "LIBRARY_RECOVERY_BUSY"
    else:
        _damage_copy(media, settings, fault)
        expected = "LIBRARY_STORAGE_INVALID" if fault == "symlink" else "BACKUP_INVALID"
    objects = settings.library_root / "objects"
    original = settings.database.read_bytes()
    contents = {p.name: p.read_bytes() for p in objects.iterdir()}
    with pytest.raises(LibraryError) as rejected:
        restore.restore(settings, media, publish=True)
    assert rejected.value.code == expected
    assert settings.database.read_bytes() == original
    assert {p.name: p.read_bytes() for p in objects.iterdir()} == contents
    assert not list((settings.library_root / "restored").glob("*"))


@pytest.mark.parametrize("outcome", ["committed", "rolled_back", "uncertain"])
async def test_conditional_replacement(
    tmp_path: Path, store: Store, owner: Principal, desk: AsyncClient, outcome: str,
) -> None:
    first = await admit(desk, store, await prepare(desk, pasted("旧内容")))
    media = medium(store, owner, tmp_path)
    item = await prepare(desk, pasted("新内容"))
    body = approve(choice(store, item, first))
    if outcome == "committed":
        assert (await submit(desk, item, body)).status_code == 200
    elif outcome == "rolled_back":
        with patch.object(admission, "retire", side_effect=sqlite3.OperationalError):
            assert (await submit(desk, item, body)).status_code == 503
    else:
        with patch.object(store, "reconcile", side_effect=OSError):
            assert (await submit(desk, item, body)).status_code == 503
    lose_primary(store, tmp_path)
    if outcome == "uncertain":
        with pytest.raises(LibraryError, match="LIBRARY_HEAD_UNCERTAIN"):
            restore.restore(store.settings, media, publish=True)
        assert not store.path.exists()
        return
    result = restore.restore(store.settings, media, publish=True)
    assert result.to_sequence == 2
    restored = Store(store.settings)
    restored.open()
    try:
        if outcome == "committed":
            assert result.sources == result.objects == 0
            with pytest.raises(LibraryError, match="LIBRARY_NOT_FOUND"):
                sources.info(restored, owner, first["source_id"])
        else:
            info = sources.info(restored, owner, first["source_id"])
            assert info["current_revision_id"] == first["revision_id"]
    finally:
        restored.close()


async def test_recheck_head_before_switch(
    tmp_path: Path, store: Store, owner: Principal, desk: AsyncClient,
) -> None:
    item = await admit(desk, store, await prepare(desk, pasted("旧库")))
    media = medium(store, owner, tmp_path)
    store.close()
    original = store.path.read_bytes()
    control = restore._control
    checks = 0

    def advance(settings: LibrarySettings) -> tuple[Head, list[Entry]]:
        nonlocal checks
        checks += 1
        if checks == 2:
            head, _ = control(settings)
            entry = Entry(
                store_id=head.store_id, previous=head.digest,
                sequence=head.sequence + 1,
                change=Change(
                    kind="delete", operation=new_id(), source=item["source_id"],
                    old=item["revision_id"],
                ),
            )
            path = settings.control / "limits" / f"{entry.sequence:020}.json"
            publish(path, canonical(entry.model_dump()))
            replace_head(settings.head, canonical(entry.head.model_dump()))
        return control(settings)

    with (
        patch.object(restore, "_control", advance),
        pytest.raises(LibraryError, match="LIBRARY_HEAD_UNCERTAIN"),
    ):
        restore.restore(store.settings, media, publish=True)
    assert checks == 2
    assert store.path.read_bytes() == original
    assert not list(store.settings.db_root.glob("library.previous-*.db"))
    assert not list((store.settings.library_root / "restored").iterdir())
