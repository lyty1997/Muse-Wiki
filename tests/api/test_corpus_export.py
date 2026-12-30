# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""用真实 HTTP 入口验证独立语料副本与任务清理边界。"""

from __future__ import annotations

import asyncio
import io
import shutil
import zipfile
from pathlib import Path

import pytest
from httpx import AsyncClient

from docrestore.api.corpus_export import ExportFolder
from docrestore.api.routes import _get_manager
from docrestore.models import PipelineResult, PipelineWarning
from docrestore.output.doc_meta_sidecar import has_entity_check_notice
from docrestore.pipeline.task_manager import Task
from docrestore.storage.base import StorageArea
from docrestore.storage.local import LocalFileSystemStorage


@pytest.fixture
def destination(
    api_client: AsyncClient, work_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> Path:
    storage = LocalFileSystemStorage({
        StorageArea.OUTPUTS: work_dir / "output",
        StorageArea.UPLOADS: work_dir / "uploads",
    })
    monkeypatch.setattr(_get_manager(), "_storage", storage)
    # 合成 OCR 引擎按任务工作目录查找回放件，预置在自动分配的子目录。
    monkeypatch.setattr(_get_manager(), "_generate_task_id", lambda: "1234abcd")
    for page in (work_dir / "output").glob("*_OCR"):
        shutil.copytree(page, page.parent / "docrestore_1234abcd" / page.name)
    return work_dir / "permanent"


async def run(
    client: AsyncClient, work: Path, dest: Path, kind: str,
) -> tuple[str, str | None]:
    reply = await client.post("/api/v1/tasks", json={
        "image_dir": str(work / "input"), "export_dir": str(dest),
        "export_format": kind,
    })
    assert reply.status_code == 200, reply.text
    key = reply.json()["task_id"]
    async with asyncio.timeout(30):
        while True:
            info = (await client.get("/api/v1/tasks/" + key)).json()
            if info["status"] not in ("pending", "processing"):
                assert info["status"] == "completed", info
                return key, info["error"]
            await asyncio.sleep(0.05)


@pytest.mark.parametrize("kind", ["markdown", "zip", "both"])
async def test_independent_copy(
    api_client: AsyncClient, work_dir: Path, destination: Path, kind: str,
) -> None:
    key, warning = await run(api_client, work_dir, destination, kind)
    assert not warning
    folder = destination / f"docrestore_{key}"
    path = "/api/v1/tasks/" + key
    download = await api_client.get(path + "/download?complete=true")
    assert download.status_code == 200
    task = _get_manager().get_task(key)
    assert task
    working = Path(task.output_dir)
    assert working.is_relative_to(work_dir / "output")
    assert working.is_dir()
    if kind == "both":
        response = await api_client.post(
            "/api/v1/tasks/cleanup", json={"statuses": ["completed"]},
        )
        assert key in response.json()["deleted_ids"]
    else:
        response = await api_client.delete(path)
    assert response.status_code == 200
    assert not working.exists()
    with zipfile.ZipFile(io.BytesIO(download.content)) as expected:
        assert "document.md" in expected.namelist()
        assert any(p.startswith("images/") for p in expected.namelist())
        archive = folder / (folder.name + ".zip")
        if kind != "markdown":
            with zipfile.ZipFile(archive) as actual:
                assert actual.namelist() == expected.namelist()
                for name in expected.namelist():
                    assert actual.read(name) == expected.read(name)
        else:
            assert not archive.exists()
        if kind != "zip":
            for name in expected.namelist():
                assert (folder / name).read_bytes() == expected.read(name)
        else:
            assert list(folder.iterdir()) == [archive]


async def test_copy_failure_keeps_result(
    api_client: AsyncClient, work_dir: Path, destination: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: object) -> None:
        raise OSError(str(destination))

    monkeypatch.setattr(ExportFolder, "publish", fail)
    key, warning = await run(api_client, work_dir, destination, "both")
    assert warning
    assert str(destination) not in warning
    assert (await api_client.get(f"/api/v1/tasks/{key}/download")).status_code == 200


async def test_cancel_during_publication(
    api_client: AsyncClient, work_dir: Path, destination: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    publish = ExportFolder.publish
    manager = _get_manager()
    outcomes: list[str | None] = []

    def attempt_cancel(
        folder: ExportFolder, key: str, data: bytes, kind: str, docs: list[str],
    ) -> None:
        request = asyncio.run_coroutine_threadsafe(manager.cancel_task(key), loop)
        outcomes.append(request.result(timeout=5))
        publish(folder, key, data, kind, docs)

    monkeypatch.setattr(ExportFolder, "publish", attempt_cancel)
    key, warning = await run(api_client, work_dir, destination, "markdown")
    assert outcomes == ["处理已完成，正在保存导出副本，无法取消"]
    assert not warning
    assert (destination / f"docrestore_{key}" / "document.md").is_file()


async def test_export_notice_and_partial_download(
    api_client: AsyncClient, work_dir: Path, destination: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _get_manager()
    process = manager._process_in_output_workspace

    async def annotated(key: str, task: Task, prefix: str) -> list[PipelineResult]:
        results = await process(key, task, prefix)
        results[0].warnings.append(PipelineWarning("pii_entity_check_incomplete"))
        return results

    monkeypatch.setattr(manager, "_process_in_output_workspace", annotated)
    key, warning = await run(api_client, work_dir, destination, "markdown")
    assert not warning
    body = (destination / f"docrestore_{key}" / "document.md").read_bytes()
    assert has_entity_check_notice(body.decode())
    path = f"/api/v1/tasks/{key}/download"
    task = manager.get_task(key)
    assert task
    assert not task.exporting
    task.results.append(PipelineResult(
        Path("missing"), "", doc_dir="missing", error="缺页",
    ))
    assert (await api_client.get(path + "?complete=true")).status_code == 409
    download = await api_client.get(path)
    assert download.status_code == 200
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        assert archive.read("document.md") == body


def test_reject_alias_change_and_existing_target(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(chosen, target_is_directory=True)
    folder = ExportFolder.select(str(alias), (work,))
    alias.unlink()
    alias.symlink_to(work, target_is_directory=True)
    with pytest.raises(ValueError, match="受管目录"):
        ExportFolder.select(str(alias / "sub"), (work,))
    with pytest.raises(ValueError, match="已变更"):
        folder.publish("abc", b"", "both", [""])
    assert not list(work.iterdir())
    fixed = ExportFolder.select(str(chosen), (work,))
    other = chosen / "docrestore_abc"
    other.mkdir()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("document.md", b"test")
    with pytest.raises(FileExistsError):
        fixed.publish("abc", buf.getvalue(), "both", [""])
    assert not list(other.iterdir())
    assert list(chosen.iterdir()) == [other]
