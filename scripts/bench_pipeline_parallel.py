# Copyright 2026 @lyty1997
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file contains material from the public DocRestore baseline at
# 19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
# DocRestore Pro modified this file after 2026-07-03.

"""Pipeline 级并行吞吐基准

对比同样 N 份输入的两种运行模式：
  - serial   逐个 task 顺序跑
  - parallel 通过 asyncio.TaskGroup 并发执行，共享 gpu_lock 和 llm_semaphore

用法示例：
    conda activate docrestore && source .env
    python scripts/bench_pipeline_parallel.py \
        --input test_images/ocr_sample --repeat 3 --llm-concurrency 3

各 task 输出被写到 output/bench_pipeline_parallel/run-*/{mode}/task_{i}/ 下，
并从每个 task 的 profile.json 读取 stage 分布汇总。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from pydantic import BaseModel, Field, TypeAdapter

PROJECT_ROOT = Path(__file__).resolve().parent.parent

if TYPE_CHECKING:
    from docrestore.pipeline.pipeline import Pipeline


class _Event(BaseModel):
    name: str = Field(min_length=1)
    duration_s: float = Field(strict=True, ge=0, allow_inf_nan=False)


_EVENTS = TypeAdapter(list[_Event])
_Summary = dict[str, dict[str, float]]


class _Record(TypedDict):
    mode: str
    run_dir: str
    n_tasks: int
    llm_concurrency: int
    wall_seconds: float
    per_task_seconds: dict[str, float]
    profiles: dict[str, _Summary]


def _detect_conda_python(env_name: str) -> str:
    conda_bin = shutil.which("conda")
    if not conda_bin:
        return ""
    try:
        result = subprocess.run(  # noqa: S603 — conda_bin 来自 shutil.which
            [conda_bin, "run", "-n", env_name, "which", "python"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass
    return ""


def _task_inputs(image_dir: Path, scratch: Path, count: int) -> list[Path]:
    """原生文档会向输入目录写渲染页。计时前隔离各任务，不复制无关文件。"""
    from docrestore.pipeline.pipeline import has_foreign_images

    sources = [
        path for path in image_dir.iterdir()
        if path.suffix.lower() in {".pdf", ".pptx"} and path.is_file()
    ]
    if not sources:
        return [image_dir] * count
    kinds = {p.suffix.lower() for p in sources}
    word = "page" if ".pdf" in kinds else "slide"
    if len(kinds) > 1 or has_foreign_images(image_dir, word):
        raise ValueError("PDF、PPTX、图片不能混合执行基准")
    roots = [scratch / str(i) for i in range(count)]
    for root in roots:
        root.mkdir()
        for path in sources:
            shutil.copyfile(path, root / path.name)
    return roots


async def _run_single_task(
    pipeline: Pipeline,
    image_dir: Path,
    output_dir: Path,
    gpu_lock: asyncio.Lock,
) -> float:
    """只统计所有分册均成功的任务。"""
    from scripts.pipeline_run import require_success

    t0 = time.monotonic()
    results = await pipeline.process_tree(
        image_dir=image_dir,
        output_dir=output_dir,
        gpu_lock=gpu_lock,
    )
    require_success(results)
    return time.monotonic() - t0


def _read_profile_summary(output_dir: Path) -> _Summary:
    """只接受本次任务导出的完整计时记录，导出失败不发布报告。"""
    profile_path = output_dir / "profile.json"
    events = _EVENTS.validate_json(profile_path.read_bytes())
    if sum(e.name == "pipeline.total" for e in events) != 1:
        raise ValueError(f"基准任务缺少唯一的总耗时记录 {profile_path}")
    summary: _Summary = {}
    for e in events:
        agg = summary.setdefault(e.name, {"count": 0.0, "total_s": 0.0})
        agg["count"] += 1
        agg["total_s"] += e.duration_s
    # 保留前 8 个最耗时 stage
    top = sorted(
        summary.items(), key=lambda kv: kv[1]["total_s"], reverse=True,
    )[:8]
    return dict(top)


async def _bench_mode(
    mode: str,
    image_dir: Path,
    n_tasks: int,
    out_root: Path,
    llm_concurrency: int,
    args: argparse.Namespace,
) -> _Record:
    """跑 mode 下的 N 个任务，返回基准记录。"""
    from docrestore.pipeline.config import (
        LLMConfig,
        OCRConfig,
        PipelineConfig,
    )
    from scripts.pipeline_run import pipeline_session

    api_key = os.environ.get(args.llm_api_key_env, "")
    if not api_key:
        msg = f"环境变量 {args.llm_api_key_env} 未设置"
        raise RuntimeError(msg)

    config = PipelineConfig(
        profiling_enable=True,
        ocr=OCRConfig(
            model=args.ocr_model,
            model_path=args.ocr_model_path,
            gpu_memory_utilization=args.ocr_gpu_util,
            max_model_len=args.ocr_max_model_len,
            max_tokens=args.ocr_max_tokens,
            paddle_python=args.paddle_python,
            paddle_server_url=args.paddle_server_url,
            paddle_server_model_name=args.paddle_server_model,
            deepseek_python=args.deepseek_python,
        ),
        llm=LLMConfig(
            model=args.llm_model,
            api_base=args.llm_api_base,
            api_key=api_key,
            max_retries=3,
            timeout=600,
            max_concurrent_requests=llm_concurrency,
        ),
    )

    out_dirs = [out_root / mode / f"task_{i}" for i in range(n_tasks)]
    for d in out_dirs:
        d.mkdir(parents=True)

    with tempfile.TemporaryDirectory(dir=out_root) as scratch:
        inputs = _task_inputs(image_dir, Path(scratch), n_tasks)
        async with pipeline_session(config) as (pipeline, scheduler):
            pairs = zip(inputs, out_dirs, strict=True)
            t0 = time.monotonic()
            if mode == "serial":
                times = [
                    await _run_single_task(pipeline, src, dst, scheduler.gpu_lock)
                    for src, dst in pairs
                ]
            else:
                # 异常时先取消并等待同组协程，退出后才可关闭共享引擎。
                async with asyncio.TaskGroup() as group:
                    tasks = [
                        group.create_task(
                            _run_single_task(pipeline, src, dst, scheduler.gpu_lock),
                        )
                        for src, dst in pairs
                    ]
                times = [task.result() for task in tasks]
            wall = time.monotonic() - t0

    return {
        "mode": mode,
        "run_dir": out_root.name,
        "n_tasks": n_tasks,
        "llm_concurrency": llm_concurrency,
        "wall_seconds": wall,
        "per_task_seconds": {f"t{i}": t for i, t in enumerate(times)},
        "profiles": {f"t{i}": _read_profile_summary(d) for i, d in enumerate(out_dirs)},
    }


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Pipeline 级并行吞吐基准",
    )
    parser.add_argument(
        "-i", "--input",
        default="test_images/ocr_sample",
        help="输入图片根目录（相对项目根）",
    )
    parser.add_argument(
        "-n", "--repeat", type=int, default=3,
        help="每种模式下重复的 task 数（默认 3）",
    )
    parser.add_argument(
        "--llm-concurrency", type=int, default=3,
        help="LLMConfig.max_concurrent_requests（默认 3）",
    )
    parser.add_argument(
        "--modes", default="serial,parallel",
        help="逗号分隔的模式列表，默认 serial,parallel",
    )
    parser.add_argument(
        "-o", "--output",
        default="output/bench_pipeline_parallel",
        help="输出根目录（相对项目根）",
    )
    # OCR / LLM 参数（与 run_e2e.py 对齐）
    parser.add_argument(
        "--ocr-model", default="paddle-ocr/ppocr-v4",
    )
    parser.add_argument("--paddle-python", default="")
    parser.add_argument(
        "--paddle-server-url", default="http://localhost:8119/v1",
    )
    parser.add_argument(
        "--paddle-server-model", default="PaddleOCR-VL-1.6-0.9B",
    )
    parser.add_argument("--deepseek-python", default="")
    parser.add_argument(
        "--ocr-model-path", default="models/DeepSeek-OCR-2",
    )
    parser.add_argument("--ocr-gpu-util", type=float, default=0.9)
    parser.add_argument("--ocr-max-model-len", type=int, default=8192)
    parser.add_argument("--ocr-max-tokens", type=int, default=8192)
    parser.add_argument(
        "--llm-model",
        default="openai/gemini-3-flash-preview-nothinking",
    )
    parser.add_argument(
        "--llm-api-base", default="https://poloai.top/v1",
    )
    parser.add_argument(
        "--llm-api-key-env", default="GEMINI_API_KEY",
    )

    args = parser.parse_args()

    image_dir = PROJECT_ROOT / args.input
    if not image_dir.is_dir():
        parser.error(f"输入目录不存在 {image_dir}")
    if args.repeat < 1 or args.llm_concurrency < 1:
        parser.error("任务数和 LLM 并发上限必须为正整数")
    modes = [m.strip() for m in args.modes.split(",")]
    if len(set(modes)) != len(modes) or not set(modes) <= {"serial", "parallel"}:
        parser.error("模式只能是 serial 或 parallel，且不得重复")
    out_root = PROJECT_ROOT / args.output
    if out_root.resolve().is_relative_to(image_dir.resolve()):
        parser.error("基准输出目录必须位于输入树外")

    # 自动补全 OCR client python
    if not args.paddle_python and args.ocr_model.startswith("paddle"):
        args.paddle_python = _detect_conda_python("ppocr_client")
    if (
        not args.deepseek_python
        and args.ocr_model.startswith("deepseek")
    ):
        args.deepseek_python = _detect_conda_python("deepseek_ocr")

    out_root.mkdir(parents=True, exist_ok=True)
    run_root = Path(tempfile.mkdtemp(prefix="run-", dir=out_root))
    summary_path = out_root / "summary.json"
    if summary_path.is_file():
        summary_path.replace(run_root / "previous-summary.json")
    print(f"输入目录: {image_dir}")
    print(f"本次目录: {run_root}")
    print(f"任务数: {args.repeat}, LLM 并发上限: {args.llm_concurrency}")
    print(f"模式: {modes}\n")

    records: list[_Record] = []
    for mode in modes:
        print(f"=== 模式 {mode} ===")
        rec = await _bench_mode(
            mode=mode,
            image_dir=image_dir,
            n_tasks=args.repeat,
            out_root=run_root,
            llm_concurrency=args.llm_concurrency,
            args=args,
        )
        records.append(rec)
        print(
            f"  wall={rec['wall_seconds']:.1f}s, "
            f"per_task={list(rec['per_task_seconds'].values())}",
        )

    # 汇总输出
    pending = run_root / "summary.json"
    pending.write_text(
        json.dumps(records, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    pending.replace(summary_path)
    print(f"\n汇总写入: {summary_path}")

    # 对比一行
    if len(records) >= 2:
        s = next(
            (r for r in records if r["mode"] == "serial"), None,
        )
        p = next(
            (r for r in records if r["mode"] == "parallel"), None,
        )
        if s and p:
            speedup = s["wall_seconds"] / p["wall_seconds"]
            print(
                f"\n并发 vs 串行 wall-time speedup: "
                f"{speedup:.2f}×（目标 ≥ 1.67× 即 ≤ 0.6× 耗时）",
            )


if __name__ == "__main__":
    sys.path[:0] = [str(PROJECT_ROOT / "backend"), str(PROJECT_ROOT)]
    asyncio.run(main())
