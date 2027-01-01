# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""合成 PDF 经真实任务、引擎交接与本地精修，控制进程及传输边界。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import AsyncClient
from PIL import Image

from docrestore.api import routes
from docrestore.llm import circuit_breaker
from docrestore.llm.circuit_breaker import CircuitState, LLMCircuitBreaker, get_breaker
from docrestore.models import PageOCR
from docrestore.ocr import engine_manager
from docrestore.ocr.base import OCR_RESULT_FILENAME
from docrestore.ocr.engine_manager import EngineManager
from docrestore.persistence.database import TaskDatabase
from docrestore.pipeline import llama_swap
from docrestore.pipeline.config import (
    CodeRestoreConfig, LLMConfig, OCRConfig, PIIConfig, PipelineConfig,
    PowerPointRestoreConfig,
)
from docrestore.pipeline.llama_swap import LlamaSwap
from docrestore.pipeline.pipeline import Pipeline
from docrestore.pipeline.task_manager import (
    OutputDirectoryBusyError, Task, TaskManager, TaskStatus,
)
from docrestore.storage.base import StorageArea
from docrestore.storage.local import LocalFileSystemStorage
from docrestore.supervisor.base import ProcessTerminationError
from tests.ocr.conftest import SpySupervisor
from tests.pipeline.test_code_crop_geometry import _BasicLineEngine
from tests.semantics.checks import chunks


@dataclass
class _Run:
    root: Path
    tasks: TaskManager
    db: TaskDatabase
    swap: LlamaSwap
    engine: MagicMock
    control: AsyncMock
    send: AsyncMock
    config: LLMConfig
    supervisor: SpySupervisor
    passages: dict[Path, str]

    def create(self, name: str, *, private: bool = False, passage: str = "") -> Task:
        directory = self.root / name
        directory.mkdir()
        self.passages[directory] = passage
        with Image.new("RGB", (32, 32), "white") as page:
            page.save(directory / f"{name}.pdf")
        return self.tasks.create_task(
            str(directory), llm=self.config,
            pii=PIIConfig(
                enable=private, redact_person_name=False, redact_org_name=False,
            ),
        )

    def start(self, task: Task) -> asyncio.Task[None]:
        runner = asyncio.create_task(self.tasks.run_task(task.task_id))
        self.tasks.register_running_task(task.task_id, runner)
        return runner


@pytest.fixture
async def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Run]:
    passages: dict[Path, str] = {}

    async def ocr(path: Path, output: Path) -> PageOCR:
        folder = output / f"{path.stem}_OCR"
        (folder / "images").mkdir(parents=True, exist_ok=True)
        text = f"## {path.stem}\n\nReading synthetic measurements yielded 42 samples."
        if extra := passages.get(path.parent):
            text += "\n\n" + extra
        (folder / OCR_RESULT_FILENAME).write_text(text)
        return PageOCR(path, (32, 32), text, output_dir=folder)

    async def echo(*, prediction: dict[str, str], **kwargs: object) -> SimpleNamespace:
        msg = SimpleNamespace(content=prediction["content"])
        choice = SimpleNamespace(message=msg, finish_reason="stop")
        return SimpleNamespace(choices=[choice])

    config = OCRConfig(gpu_id="0", paddle_pipeline="basic", enable_content_crop=False)
    pipe = Pipeline(PipelineConfig(ocr=config, debug=False))
    supervisor = SpySupervisor()
    engines = EngineManager(config, asyncio.Lock(), supervisor)
    pipe.set_engine_manager(engines)
    swap = LlamaSwap(engines, "swap-lifecycle")
    pipe.llama_swap = swap
    llm = swap.config()
    llm.enable_cache = llm.enable_gap_fill = llm.enable_final_refine = False
    llm.enable_prediction = True
    engine = MagicMock(initialize=AsyncMock(), ocr=AsyncMock(side_effect=ocr),
                       shutdown=AsyncMock())
    control, send = AsyncMock(), AsyncMock(side_effect=echo)
    monkeypatch.setattr(engine_manager, "create_engine", lambda *a, **kw: engine)
    monkeypatch.setattr(engine_manager, "_lookup_gpu_name", lambda *a, **kw: "stub")
    monkeypatch.setattr(engines, "_prepare_ppocr_server", AsyncMock())
    monkeypatch.setattr(llama_swap, "_control", control)
    monkeypatch.setattr(llama_swap, "_ready", AsyncMock())
    from tests.support.llm_slot import bind_slot, bind_unit

    bind_slot(monkeypatch)
    bind_unit(monkeypatch)
    monkeypatch.setattr("litellm.acompletion", send)
    monkeypatch.setattr(circuit_breaker, "_breakers", {})
    db = TaskDatabase(str(tmp_path / "tasks.db"))
    await db.initialize()
    tasks = TaskManager(pipe, db=db, storage=LocalFileSystemStorage({
        StorageArea.OUTPUTS: tmp_path / "outputs",
        StorageArea.UPLOADS: tmp_path / "uploads",
    }))
    monkeypatch.setattr(routes, "_get_manager", lambda: tasks)
    try:
        yield _Run(
            tmp_path, tasks, db, swap, engine, control, send, llm, supervisor, passages,
        )
    finally:
        await tasks.shutdown()
        await db.close()


async def _cancel_twice(
    task: Task, runner: asyncio.Task[None], api: AsyncClient, leave: asyncio.Event,
) -> tuple[int, str]:
    request = asyncio.create_task(api.post(f"/api/v1/tasks/{task.task_id}/cancel"))
    try:
        async with asyncio.timeout(5):
            while not runner.cancelling():
                assert not runner.done()
                assert not request.done()
                await asyncio.sleep(0)
            runner.cancel()
            await asyncio.sleep(0)
            assert task.active_prefix
            assert not runner.done()
            leave.set()
            response = await request
            return response.status_code, response.text
    finally:
        leave.set()
        await asyncio.gather(request, return_exceptions=True)


@pytest.mark.parametrize(("failure", "cancel", "private"), [
    ("", False, False), ("", True, False),
    ("worker", False, False), ("worker", True, False),
    ("worker", True, True), ("unexpected", False, True),
    ("worker_cancel", False, False), ("server_cancel", False, False),
    ("server", False, False), ("server", True, False),
    ("server_io", False, False),
])
async def test_handover_decides_task_outcome(
    api_client: AsyncClient, run: _Run, failure: str, *, cancel: bool, private: bool,
) -> None:
    """实际进程状态决定任务终态、目录占用和交付，同步核对取消响应及落库值。"""
    started, leave = asyncio.Event(), asyncio.Event()

    async def shutdown() -> None:
        started.set()
        await leave.wait()
        if failure == "worker":
            raise ProcessTerminationError(123)
        if failure == "worker_cancel":
            raise asyncio.CancelledError
        if failure == "unexpected":
            raise RuntimeError("synthetic worker failure")
        if failure.startswith("server"):
            run.swap.manager._ppocr_server_proc = run.supervisor.next_proc
            run.supervisor.terminate_error = {
                "server": ProcessTerminationError(run.supervisor.next_proc.pid),
                "server_io": OSError("synthetic wait failure"),
                "server_cancel": asyncio.CancelledError(),
            }[failure]

    run.engine.shutdown.side_effect = shutdown
    task = run.create("alpha", private=private)
    runner = run.start(task)
    try:
        await asyncio.wait_for(started.wait(), 10)
        with pytest.raises(OutputDirectoryBusyError):
            run.tasks.create_task(task.image_dir, task.output_dir)
        if cancel:
            status, message = await _cancel_twice(task, runner, api_client, leave)
            assert status == (409 if failure else 200)
            assert (ProcessTerminationError.code in message) == bool(failure)
        leave.set()
        await runner
        row = await run.db.get_task(task.task_id)
        assert row is not None
        expected = ProcessTerminationError.code if failure else (
            "用户取消" if cancel else None
        )
        assert task.error == row.error == expected
        assert task.status == (TaskStatus.FAILED if expected else TaskStatus.COMPLETED)
        assert row.status == task.status.value
        assert task.termination_unconfirmed == bool(failure)
        assert bool(task.active_prefix) == bool(failure and not private)
        assert (Path(task.output_dir) / "document.md").exists() == (expected is None)
        assert run.send.await_count == int(expected is None)
        if failure:
            run.control.assert_awaited_once_with("stop")
            if failure.startswith("server"):
                assert run.swap.manager._ppocr_server_proc is run.supervisor.next_proc
            else:
                assert run.swap.manager.engine is run.engine
            if not private:
                with pytest.raises(OutputDirectoryBusyError):
                    run.tasks.create_task(task.image_dir, task.output_dir)
            with pytest.raises(ProcessTerminationError):
                await run.swap.manager.ensure()
            with pytest.raises(ProcessTerminationError):
                await run.swap.restore_ocr()
    finally:
        leave.set()
        await asyncio.gather(runner, return_exceptions=True)


@pytest.mark.parametrize("mode", ["code", "ppt"])
@pytest.mark.parametrize("failure", [False, True])
async def test_page_and_code_fallback_must_wait_for_release(
    run: _Run, mode: str, *, failure: bool,
) -> None:
    """按页回退和代码回退均在实际交接后决定是否落成稿，传输失败仍允许交付原文。"""
    directory = run.root / mode
    directory.mkdir()
    with Image.new("RGB", (80, 40), "white") as page:
        page.save(directory / "page.png")
    if mode == "code":
        run.engine.ocr.side_effect = _BasicLineEngine().ocr
    run.send.side_effect = ConnectionResetError()
    if failure:
        run.engine.shutdown.side_effect = ProcessTerminationError(42)
    task = run.tasks.create_task(
        str(directory), llm=run.config,
        code=CodeRestoreConfig(enable=mode == "code"),
        ppt=PowerPointRestoreConfig(enable=mode == "ppt", rectify=False),
    )
    await run.start(task)
    run.engine.shutdown.assert_awaited_once()
    output = Path(task.output_dir)
    document = output / "document.md"
    if failure:
        assert task.status is TaskStatus.FAILED
        assert task.error == ProcessTerminationError.code
        assert task.active_prefix
        assert not document.exists()
        assert not (output / "files").exists()
        run.send.assert_not_awaited()
    else:
        assert task.status is TaskStatus.COMPLETED
        assert task.active_prefix is None
        assert ("code();" if mode == "code" else "42 samples") in document.read_text()
        assert run.send.await_count >= 1


@pytest.mark.parametrize("cancel", [False, True])
async def test_partial_delivery_does_not_release_a_failed_tree(
    api_client: AsyncClient, run: _Run, *, cancel: bool,
) -> None:
    """三册共享一个输出根，首册已交付、次册交接中断，余册不能再用旧引擎。"""
    task = run.create("one")
    with Image.new("RGB", (32, 32), "white") as page:
        for name in ("two", "three"):
            page.save(Path(task.image_dir) / f"{name}.pdf")
    started, leave = asyncio.Event(), asyncio.Event()

    async def shutdown() -> None:
        if run.engine.shutdown.await_count == 1:
            return
        started.set()
        await leave.wait()
        raise ProcessTerminationError(42)

    run.engine.shutdown.side_effect = shutdown
    runner = run.start(task)
    try:
        async with asyncio.timeout(20):
            await started.wait()
            if cancel:
                status, message = await _cancel_twice(task, runner, api_client, leave)
                assert status == 409
                assert ProcessTerminationError.code in message
            leave.set()
            await runner
        assert task.status is TaskStatus.FAILED
        row = await run.db.get_task(task.task_id)
        assert row is not None
        assert row.error == task.error == ProcessTerminationError.code
        assert task.active_prefix
        assert run.engine.ocr.await_count == 2
        run.send.assert_awaited_once()
        document, = Path(task.output_dir).glob("*/document.md")
        assert document.parent.name in document.read_text()
        if not cancel:
            assert len(task.results) == 3
            success, = [result for result in task.results if not result.error]
            assert success.output_path == document
    finally:
        leave.set()
        await asyncio.gather(runner, return_exceptions=True)


@pytest.mark.parametrize(("owner", "waiting"), [("alpha", "beta"), ("beta", "alpha")])
async def test_waiter_does_not_inherit_failed_writer(
    run: _Run, owner: str, waiting: str,
) -> None:
    """等待中的分册不能接管失败引擎，也不应永久占住尚未接触该引擎的工作根。"""
    started, leave = asyncio.Event(), asyncio.Event()

    async def shutdown() -> None:
        started.set()
        await leave.wait()
        raise ProcessTerminationError(42)

    run.engine.shutdown.side_effect = shutdown
    first, second = run.create(owner), run.create(waiting)
    runners = [run.start(first)]
    try:
        async with asyncio.timeout(15):
            await started.wait()
            runners.append(run.start(second))
            while not second.active_prefix:
                assert not runners[-1].done()
                await asyncio.sleep(0)
            leave.set()
            await asyncio.gather(*runners)
        assert first.error == ProcessTerminationError.code
        assert first.active_prefix
        assert second.status is TaskStatus.FAILED
        assert second.error
        assert ProcessTerminationError.code in second.error
        assert second.active_prefix is None
        assert not second.termination_unconfirmed
        run.control.assert_awaited_once_with("stop")
        run.engine.ocr.assert_awaited_once()
        run.send.assert_not_awaited()
    finally:
        leave.set()
        await asyncio.gather(*runners, return_exceptions=True)


async def _cool_down(run: _Run, monkeypatch: pytest.MonkeyPatch) -> LLMCircuitBreaker:
    """三次到达受控传输的请求均失败。时钟推进到下一次请求可以探测的时刻。"""
    now = 100.0
    breaker = await get_breaker(run.config.model, run.config.api_base)
    monkeypatch.setattr(breaker, "_clock", lambda: now)
    echo = run.send.side_effect
    run.send.side_effect = RuntimeError("synthetic provider error")
    for i in range(3):
        task = run.create(f"warm{i}")
        await run.start(task)
        assert task.status is TaskStatus.COMPLETED
    assert run.send.await_count == 3
    assert breaker.state == CircuitState.OPEN
    now = breaker.open_until + 1
    run.send.reset_mock()
    run.send.side_effect = echo
    run.engine.ocr.reset_mock()
    return breaker


@pytest.mark.parametrize("failure", [RuntimeError("模型身份不符"), TimeoutError()])
@pytest.mark.parametrize("order", ["ABA", "BAB"])
async def test_probe_retries_after_loading_failed(
    run: _Run, monkeypatch: pytest.MonkeyPatch, order: str, failure: Exception,
) -> None:
    """首个探测尚未发送即中断。后续分册可重探，原文回退与精修回显均按本册语法切片。"""
    breaker = await _cool_down(run, monkeypatch)
    ready = AsyncMock(side_effect=[failure, None, None])
    monkeypatch.setattr(llama_swap, "_ready", ready)
    for i, key in enumerate(order):
        name = f"sample{key}{i}"
        url = "https://lab.org_&" + ("amp;" if key == "A" else "")
        passage = f"前<a hidden>备注 {url} 后文</a>尾"
        task = run.create(name, passage=passage)
        await run.start(task)
        assert task.status is TaskStatus.COMPLETED
        delivered = (Path(task.output_dir) / "document.md").read_text()
        assert name in delivered
        assert passage in delivered
        indexed = chunks(delivered)
        assert "备注" not in indexed
        assert ("后文" in indexed) == (key == "A")
        assert "尾" in indexed
        assert ready.await_count == i + 1
        assert run.send.await_count == i
        assert breaker.state == (CircuitState.CLOSED if i else CircuitState.HALF_OPEN)
        if i:
            assert run.send.await_args is not None
            assert name in run.send.await_args.kwargs["prediction"]["content"]


async def test_cancelled_release_allows_next_document(
    run: _Run, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """释放确认后才结束普通取消，排队的下一册重新识别并独立交付。"""
    started, leave = asyncio.Event(), asyncio.Event()

    async def shutdown() -> None:
        started.set()
        await leave.wait()

    breaker = await _cool_down(run, monkeypatch)
    run.engine.shutdown.side_effect = shutdown
    first, second = run.create("first"), run.create("second")
    runners = [run.start(first)]
    try:
        async with asyncio.timeout(15):
            await started.wait()
            state_during_release = breaker.state
            assert state_during_release is CircuitState.HALF_OPEN
            runners.append(run.start(second))
            runners[0].cancel()
            await asyncio.sleep(0)
            run.engine.ocr.assert_awaited_once()
            leave.set()
            await asyncio.gather(*runners)
        assert first.status is TaskStatus.FAILED
        assert first.active_prefix is None
        assert second.status is TaskStatus.COMPLETED
        assert second.active_prefix is None
        assert breaker.state is CircuitState.CLOSED
        assert run.engine.ocr.await_count == 2
        run.send.assert_awaited_once()
        assert run.send.await_args is not None
        prediction = run.send.await_args.kwargs["prediction"]["content"]
        delivered = (Path(second.output_dir) / "document.md").read_text()
        for text in (prediction, delivered):
            assert Path(second.image_dir).name in text
            assert Path(first.image_dir).name not in text
    finally:
        leave.set()
        await asyncio.gather(*runners, return_exceptions=True)


@pytest.mark.parametrize("private", [False, True])
async def test_owner_lost_during_request_blocks_final_file_and_reuse(
    run: _Run, monkeypatch: pytest.MonkeyPatch, *, private: bool,
) -> None:
    """传输中丢失原进程时，正常答复和来源回退都不能盖过终止未确认。"""
    async def respond(**_: object) -> SimpleNamespace:
        monkeypatch.setattr(llama_swap, "_runtime", AsyncMock(side_effect=OSError()))
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="synthetic"), finish_reason="stop",
        )])

    run.send.side_effect = respond
    first = run.create("owner", private=private)
    await run.start(first)
    row = await run.db.get_task(first.task_id)
    assert row is not None
    assert row.error == first.error == ProcessTerminationError.code
    assert first.status == TaskStatus.FAILED
    assert first.termination_unconfirmed
    assert not (Path(first.output_dir) / "document.md").exists()
    second = run.create("next")
    await run.start(second)
    assert second.status == TaskStatus.FAILED
    assert not second.termination_unconfirmed
    run.send.assert_awaited_once()
    run.engine.ocr.assert_awaited_once()
    assert [c.args[0] for c in run.control.await_args_list] == ["stop", "start"]
