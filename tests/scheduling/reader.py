# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""只使用独立合成进程。运行同一受权 ASGI 入口，保留本轮任务身份和读到结果的时刻。"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import Depends, FastAPI

from docrestore.api import auth, routes
from docrestore.api.errors import ApiBusinessError, api_business_error_handler
from docrestore.api.schemas import (
    ActionResponse,
    TaskResponse,
    TaskResultResponse,
    TaskResultsResponse,
)
from docrestore.api.upload import UploadRuntime
from docrestore.persistence.database import TaskDatabase
from docrestore.pipeline.pipeline import Pipeline
from docrestore.pipeline.scheduler import PipelineScheduler
from docrestore.pipeline.task_manager import Task, TaskManager
from docrestore.storage.base import StorageArea
from docrestore.storage.local import LocalFileSystemStorage


@dataclass(frozen=True)
class Read:
    task: Task = field(repr=False)
    result: tuple[TaskResultResponse, ...] = field(repr=False)
    accepted: float
    first: float
    last: float
    terminal: float
    longest_poll: float
    previous: frozenset[Path] = field(repr=False)


@dataclass(frozen=True)
class Reader:
    manager: TaskManager
    api: httpx.AsyncClient = field(repr=False)
    _existing: dict[str, frozenset[Path]] = field(default_factory=dict, repr=False)

    async def submit(self, payload: dict[str, object]) -> tuple[Task, float]:
        return await self._post("/tasks", payload, payload.get("output_dir"))

    async def recover(self, parent: Task, action: str) -> tuple[Task, float]:
        assert action in ("retry", "resume")
        return await self._post(
            f"/tasks/{parent.task_id}/{action}", None, parent.output_dir,
        )

    async def _post(
        self, route: str, payload: dict[str, object] | None, output: object,
    ) -> tuple[Task, float]:
        # 在接纳计时前固定复用目录已有代次。合成组只有单册和一级分册。
        previous: frozenset[Path] = frozenset()
        if isinstance(output, str):
            folder = Path(output)
            self.manager.storage.key_for_path(StorageArea.OUTPUTS, folder)
            previous = frozenset(
                child.resolve() for pattern in (".ppvl_runs/*", "*/.ppvl_runs/*")
                for child in folder.glob(pattern) if child.is_dir()
            )
        accepted = time.monotonic()
        response = await self.api.post(route, json=payload)
        response.raise_for_status()
        model = TaskResponse if payload is not None else ActionResponse
        key = model.model_validate_json(response.content).task_id
        task = self.manager.get_task(key)
        assert task is not None
        self._existing[key] = previous
        return task, accepted

    async def read(self, task: Task, accepted: float, count: int) -> Read:
        """轮询授权入口。仅完整成功组用于计时，混合失败另验可读边界。"""
        start = previous = time.monotonic()
        longest = 0.0
        key = task.task_id
        while True:
            current = time.monotonic()
            longest = max(current - previous, longest)
            previous = current
            state = await self.api.get(f"/tasks/{key}")
            state.raise_for_status()
            status = TaskResponse.model_validate_json(state.content)
            assert status.task_id == key
            if status.status in ("completed", "failed"):
                terminal = time.monotonic()
                break
            await asyncio.sleep(max(0, current + 0.05 - time.monotonic()))
        if status.status != "completed":
            raise ValueError("任务未完整成功，不能作为有效交付")
        prefix = f"/tasks/{key}"
        if count == 1:
            single = await self.api.get(prefix + "/result")
            single.raise_for_status()
            read = TaskResultResponse.model_validate_json(single.content)
            first = time.monotonic()
            assert read.task_id == key
            assert read.markdown
            assert not read.error
            last = first
        batch = await self.api.get(prefix + "/results")
        batch.raise_for_status()
        group = TaskResultsResponse.model_validate_json(batch.content)
        if count != 1:
            first = last = time.monotonic()
        assert accepted <= start <= terminal <= first <= last
        assert group.task_id == key
        assert len(group.results) == len(task.results) == count
        if count == 1:
            assert group.results[0] == read
        for item, expected in zip(group.results, task.results, strict=True):
            assert item.task_id == key
            assert item.doc_dir == expected.doc_dir
            assert item.output_path == str(expected.output_path)
            assert not item.error
            assert item.markdown
            if task.code and task.code.enable:
                # 代码模式只在磁盘交付文件与文稿，PipelineResult 不保留正文。
                assert item.markdown == expected.output_path.read_text(encoding="utf-8")
            else:
                assert item.markdown == expected.markdown
        return Read(
            task, tuple(group.results), accepted, first, last, terminal, longest,
            self._existing[key],
        )


@asynccontextmanager
async def reading(
    root: Path, pipe: Pipeline, scheduler: PipelineScheduler,
) -> AsyncIterator[Reader]:
    """不调用应用启动钩子或读取用户凭据。通过内存传输验证创建、状态、预览和下载。"""
    storage = LocalFileSystemStorage({area: root / area.value for area in StorageArea})
    database = TaskDatabase(str(root / "tasks.db"))
    manager = TaskManager(pipe, scheduler, database, storage)
    app = FastAPI()
    app.add_exception_handler(
        ApiBusinessError,
        api_business_error_handler,  # type: ignore[arg-type]
    )
    app.state.upload_runtime = UploadRuntime(storage)
    app.include_router(routes.router, dependencies=[Depends(auth.require_auth)])
    # 每个独立观察者生成临时测试值，只供同一进程验证受权读取。
    fixture = secrets.token_urlsafe()
    await database.initialize()
    try:
        with (
            patch.object(auth, "_API_TOKEN", fixture),
            patch.object(routes, "_task_manager", manager),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                headers={"Authorization": f"Bearer {fixture}"}, trust_env=False,
            ) as api:
                try:
                    yield Reader(manager, api)
                finally:
                    await manager.shutdown()
    finally:
        await database.close()
