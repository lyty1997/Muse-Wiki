# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""合成分册经过脚本真实入口，核对退出、报告归属和共享引擎关停顺序。"""

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from docrestore.models import PageOCR, PipelineResult
from docrestore.pipeline.pipeline import Pipeline
from docrestore.pipeline.profiler import MemoryProfiler
from scripts import bench_pipeline_parallel as bench
from scripts import run_e2e
from tests.support.pdf_fixtures import make_pdf
from tests.support.pptx_fixtures import make_pptx


@pytest.fixture
def cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, AsyncMock]:
    src, out = tmp_path / "in", tmp_path / "out"
    src.mkdir()
    out.mkdir()
    monkeypatch.setenv("SYNTHETIC_ENV", "fixture")
    monkeypatch.setattr(sys, "argv", [
        "test", "-i", str(src), "-o", str(out), "--llm-model", "",
        "--llm-api-key-env", "SYNTHETIC_ENV", "--paddle-python", "/nonexistent",
    ])
    shutdown = AsyncMock()
    monkeypatch.setattr(Pipeline, "initialize", AsyncMock())
    monkeypatch.setattr(Pipeline, "shutdown", shutdown)
    monkeypatch.setattr(Pipeline, "_render_pptx_slides", AsyncMock(return_value={}))
    return src, out, shutdown


@pytest.mark.parametrize("mode", ["e2e", "serial", "parallel"])
@pytest.mark.parametrize("case", ["empty", "broken", "mixed", "init"])
async def test_failure_cannot_publish_success(
    cli: tuple[Path, Path, AsyncMock], mode: str, case: str,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    src, out, shutdown = cli
    old, current = "prior-output", "current-output"
    stale = out / "document.md"
    if case == "mixed":
        make_pptx(src / "good.pptx", [current])
        stale = out / "bad" / "document.md"
        stale.parent.mkdir()
    if case in {"broken", "mixed"}:
        (src / "bad.pptx").write_bytes(b"broken")
    if case == "init":
        monkeypatch.setattr(Pipeline, "initialize", AsyncMock(side_effect=OSError()))
    stale.write_text(old)
    report = out / "summary.json"
    if mode != "e2e":
        report.write_text(old)
        sys.argv.extend(["--repeat", "2", "--modes", mode])
    failure = {
        "empty": FileNotFoundError, "init": OSError,
        "broken": RuntimeError, "mixed": RuntimeError,
    }[case]
    if mode == "parallel" and case != "init":
        with pytest.raises(ExceptionGroup) as exc:
            await bench.main()
        assert exc.value.subgroup(failure) is not None
    else:
        with pytest.raises(failure):
            await (run_e2e if mode == "e2e" else bench).main()
    shutdown.assert_awaited_once()
    stdout = capsys.readouterr().out
    assert old not in stdout
    assert "全部处理完成" not in stdout
    assert stale.read_text() == old
    assert not report.exists()
    if mode == "e2e" and case == "mixed":
        assert current in stdout
    if mode != "e2e":
        previous, = out.glob("run-*/previous-summary.json")
        assert previous.read_text() == old


async def test_benchmark_uses_current_profiles_and_task_local_inputs(
    cli: tuple[Path, Path, AsyncMock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    src, out, shutdown = cli
    originals = [src / "first.PPTX", src / "second.pptx"]
    for path in originals:
        make_pptx(path, [path.stem])
    old = out / "parallel/task_0/profile.json"
    old.parent.mkdir(parents=True)
    old.write_text('[{"name":"old-stage","duration_s":987}]')
    sys.argv.extend(["--repeat", "2"])
    observed: list[tuple[Path, asyncio.Lock]] = []
    process_tree = Pipeline.process_tree

    async def observe(
        self: Pipeline, image_dir: Path, output_dir: Path, gpu_lock: asyncio.Lock,
    ) -> list[PipelineResult]:
        observed.append((image_dir, gpu_lock))
        return await process_tree(self, image_dir, output_dir, gpu_lock=gpu_lock)

    monkeypatch.setattr(Pipeline, "process_tree", observe)
    await bench.main()
    assert shutdown.await_count == 2
    assert len({path for path, _ in observed}) == 4
    assert all(not path.exists() for path, _ in observed)
    assert set(src.iterdir()) == set(originals)
    assert observed[0][1] is observed[1][1]
    assert observed[2][1] is observed[3][1]
    records = json.loads((out / "summary.json").read_bytes())
    assert [record["mode"] for record in records] == ["serial", "parallel"]
    for record in records:
        for i in range(2):
            task = out / record["run_dir"] / record["mode"] / f"task_{i}"
            events = json.loads((task / "profile.json").read_bytes())
            total, = [e for e in events if e["name"] == "pipeline.total"]
            assert record["profiles"][f"t{i}"] == {
                "pipeline.total": {"count": 1, "total_s": total["duration_s"]},
            }
            for path in originals:
                assert path.stem in (task / path.stem / "document.md").read_text()


@pytest.mark.parametrize("payload", [None, "[]", "{", '[{"name":"pipeline.total"}]'])
async def test_failed_profile_export_rejects_stale_report(
    cli: tuple[Path, Path, AsyncMock], monkeypatch: pytest.MonkeyPatch,
    payload: str | None,
) -> None:
    src, out, shutdown = cli
    make_pptx(src / "sample.pptx", [src.name])
    old = out / "serial/task_0/profile.json"
    old.parent.mkdir(parents=True)
    old.write_text('[{"name":"pipeline.total","duration_s":987}]')
    sys.argv.extend(["--repeat", "1", "--modes", "serial"])

    def failed_export(self: MemoryProfiler, path: Path) -> None:
        if payload is None:
            raise OSError
        path.write_text(payload)

    monkeypatch.setattr(MemoryProfiler, "export_json", failed_export)
    with pytest.raises((FileNotFoundError, ValueError)):
        await bench.main()
    shutdown.assert_awaited_once()
    assert not (out / "summary.json").exists()


@pytest.mark.parametrize("case", ["raise", "partial", "cancel"])
async def test_group_drains_before_shutdown(
    cli: tuple[Path, Path, AsyncMock], monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    _, out, shutdown = cli
    sys.argv.extend(["--repeat", "2", "--modes", "parallel"])
    ready = asyncio.Event()
    events: list[str] = []

    async def run(
        self: Pipeline, image_dir: Path, output_dir: Path, gpu_lock: asyncio.Lock,
    ) -> list[PipelineResult]:
        if output_dir.name == "task_0":
            await ready.wait()
            if case == "raise":
                raise OSError
            if case == "partial":
                return [PipelineResult(output_dir / "x", "", error="failed")]
        try:
            ready.set()
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            events.append(output_dir.name)
        raise AssertionError

    monkeypatch.setattr(Pipeline, "process_tree", run)
    shutdown.side_effect = lambda: events.append("shutdown")
    async with asyncio.timeout(5):
        if case == "cancel":
            task = asyncio.create_task(bench.main())
            await ready.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert sorted(events[:-1]) == ["task_0", "task_1"]
        else:
            with pytest.raises(ExceptionGroup) as exc:
                await bench.main()
            assert exc.value.subgroup(OSError if case == "raise" else RuntimeError)
            assert events[:-1] == ["task_1"]
    assert events[-1] == "shutdown"
    assert not (out / "summary.json").exists()


async def test_cancel_during_shutdown(
    cli: tuple[Path, Path, AsyncMock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, out, shutdown = cli
    started = asyncio.Event()
    finished = asyncio.Event()

    async def close() -> None:
        started.set()
        await asyncio.sleep(0)
        finished.set()

    shutdown.side_effect = close
    monkeypatch.setattr(Pipeline, "process_tree", AsyncMock(return_value=[
        PipelineResult(out / "document.md", out.name),
    ]))
    task = asyncio.create_task(run_e2e.main())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.usefixtures("stub_canvas_stages")
async def test_pdf_parallel_ocr_is_serialized(
    cli: tuple[Path, Path, AsyncMock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    src, out, shutdown = cli
    source = src / "input.PDF"
    make_pdf(source, [source.stem])
    sys.argv.extend(["--repeat", "2", "--modes", "parallel"])
    active = peak = 0
    images: list[Path] = []

    async def recognize(image: Path, output: Path) -> PageOCR:
        nonlocal active, peak
        images.append(image)
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0.05)
        active -= 1
        return PageOCR(
            image_path=image, image_size=(300, 400), raw_text=image.name,
        )

    async def initialize(self: Pipeline) -> None:
        engine = MagicMock()
        engine.ocr = AsyncMock(side_effect=recognize)
        self.set_ocr_engine(engine)

    monkeypatch.setattr(Pipeline, "initialize", initialize)
    await bench.main()
    shutdown.assert_awaited_once()
    assert peak == 1
    assert len(set(images)) == 2
    assert list(src.iterdir()) == [source]
    assert len(list(out.glob("run-*/parallel/task_*/document.md"))) == 2
