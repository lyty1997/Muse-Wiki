# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file contains material from the public DocRestore baseline at
# 19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
# DocRestore Pro modified this file after 2026-07-03.

"""本地并行和 CI 共用一份检查清单。只依赖标准库，文档作业无需安装项目。"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import deque
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import IO

Command = tuple[str, ...]
CHECKOUT = ("python3", "scripts/check_python_checkout.py")
SEMANTICS = ("python3", "-m", "tests.semantics")
PYTEST = ("python3", "-m", "pytest", "--tb=short", "--durations=10")


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _groups() -> list[Path]:
    """cgroup v2 的配额也可能设置在上层，容器内层路径可能不可见。"""
    root = Path("/sys/fs/cgroup")
    for line in _read(Path("/proc/self/cgroup")).splitlines():
        if line.startswith("0::/"):
            path = root / line[4:].lstrip("/")
            if ".." not in path.parts:
                return [path, *(p for p in path.parents if p.is_relative_to(root))]
    return [root]


def capacity() -> int:
    """以逻辑 CPU、Linux 配额与可用内存的较小值规划本地并行度。"""
    cpus = os.cpu_count() or 1
    if hasattr(os, "sched_getaffinity"):
        with suppress(OSError):
            cpus = len(os.sched_getaffinity(0))
    available = re.search(r"^MemAvailable:\s+(\d+)", _read(Path("/proc/meminfo")), re.M)
    limits = [cpus]
    if available:
        limits.append(int(available[1]) // (1024**2))
    for group in _groups():
        cpu = _read(group / "cpu.max").split()
        if len(cpu) == 2 and cpu[0].isdigit() and cpu[1].isdigit() and int(cpu[1]):
            limits.append(int(cpu[0]) // int(cpu[1]))
        maximum = _read(group / "memory.max").strip()
        used = _read(group / "memory.current").strip()
        if maximum.isdigit() and used.isdigit():
            limits.append((int(maximum) - int(used)) // (1024**3))
    return max(1, min(limits))


@dataclass(frozen=True)
class Plan:
    workers: int
    jobs: int
    lanes: list[list[Command]]


def plan(args: list[str], configured: str | None) -> Plan:
    ci = bool(args)
    flags = args[1:] if ci else ["true"] * 3
    if (ci and args[0] != "--ci") or len(flags) != 3 or not set(flags) <= {"true", "false"}:
        raise ValueError("usage: bash scripts/check_quality.sh [--ci BACKEND FRONTEND MOBILE]")
    backend, frontend, mobile = (flag == "true" for flag in flags)
    slots = 1 if ci else capacity()
    maximum = 4 if ci else 64
    if configured is None:
        # 保留约三分之一的容量给其他检查，单文件的耗时下限和收集成本限制并行收益。
        workers = 1 if ci else min(32, slots - slots // 3)
    elif re.fullmatch("[1-9][0-9]?", configured) and int(configured) <= maximum:
        workers = int(configured)
    else:
        raise ValueError(f"DOCRESTORE_PYTEST_WORKERS must be 1..{maximum}")

    free = slots - workers
    jobs = 1 if workers == 1 or free < 2 else (2 if free < 6 else 4)
    options = ("-n", str(workers), "--dist", "loadfile", "--max-worker-restart=0")
    tests: list[Command] = [CHECKOUT, SEMANTICS] if backend or frontend else []
    static: list[Command] = []
    if backend:
        tests.append(PYTEST + (options if workers > 1 else ()))
        static.extend([
            ("mypy", "--strict", "backend", "tests", "scripts"),
            ("ruff", "check", "backend", "tests", "scripts"),
        ])
    static.append((
        "typos", "backend", "tests", "scripts", "frontend", "mobile", "docs",
        ".agents", "legal", "LICENSE", "LICENSES", "AGENTS.md", "CLAUDE.md",
        "COPYRIGHT.md", "OPEN_SOURCE_PROVENANCE.md", "README.md", "README.en.md",
        "THIRD_PARTY_NOTICES.md", "TRADEMARKS.md", "pyproject.toml",
    ))
    common: list[Command] = [
        ("python3", f"scripts/check_{name}.py")
        for name in ("secrets", "docs_links", "license_boundary")
    ]
    web: list[Command] = []
    if frontend:
        npm = ("npm", "--prefix", "frontend", "run")
        vitest: Command = npm + ("test",)
        if not ci:
            budget = free if jobs > 1 else slots
            vitest += ("--", f"--maxWorkers={min(8, max(1, budget // 2))}")
        web = [npm + ("typecheck",), npm + ("lint",), vitest]
    android: list[Command] = [("npm", "--prefix", "mobile", "run", "quality")] if mobile else []
    lanes = ([tests, web, android, static + common] if jobs > 1
             else [static, web, android, common, tests])
    return Plan(workers, jobs, [lane for lane in lanes if lane])


@dataclass
class Running:
    process: subprocess.Popen[bytes]
    queue: deque[Command]
    output: IO[bytes] | None
    started: float


def _launch(queue: deque[Command], stack: ExitStack, parallel: bool) -> Running:
    cmd = queue[0]
    print("==>", *cmd, flush=True)
    env = None
    if cmd in (CHECKOUT, SEMANTICS) or cmd[:len(PYTEST)] == PYTEST:
        path = str(Path.cwd() / "backend")
        if os.environ.get("PYTHONPATH"):
            path += os.pathsep + os.environ["PYTHONPATH"]
        env = {**os.environ, "PYTHONPATH": path}
    out = stack.enter_context(tempfile.TemporaryFile()) if parallel else None
    start = time.monotonic()
    process = subprocess.Popen(
        cmd, env=env, start_new_session=True,
        stdout=out, stderr=subprocess.STDOUT if out else None,
    )
    return Running(process, queue, out, start)


def run(schedule: Plan) -> int:
    """每组一次只运行一个命令。并行时分开保存日志，命令结束即输出。"""
    active: dict[int, Running] = {}
    pending = deque(deque(lane) for lane in schedule.lanes)
    interrupted: list[int] = []
    failed = False

    def stop(sig: int, frame: FrameType | None) -> None:
        # 只记信号，不在 Popen 返回和登记 PID 之间打断主循环。
        interrupted.append(sig)

    with ExitStack() as stack:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            stack.callback(signal.signal, sig, signal.signal(sig, stop))
        try:
            while not interrupted and (pending or active):
                while pending and len(active) < schedule.jobs and not interrupted:
                    lane = pending.popleft()
                    try:
                        item = _launch(lane, stack, schedule.jobs > 1)
                    except OSError as error:
                        print("FAILED:", *lane[0], error, file=sys.stderr)
                        failed = True
                        if lane.popleft() != CHECKOUT and lane:
                            pending.appendleft(lane)
                        continue
                    active[item.process.pid] = item
                for pid, item in list(active.items()):
                    if interrupted:
                        break
                    code = item.process.poll()
                    if code is None:
                        continue
                    del active[pid]
                    cmd = item.queue.popleft()
                    if item.output:
                        item.output.seek(0)
                        print("--- output:", *cmd, flush=True)
                        shutil.copyfileobj(item.output, sys.stdout.buffer)
                    print(f"elapsed: {time.monotonic() - item.started:.2f}s", flush=True)
                    if code:
                        print("FAILED:", *cmd, f"(exit {code})", file=sys.stderr)
                        failed = True
                        if cmd == CHECKOUT:
                            continue
                    if item.queue:
                        pending.appendleft(item.queue)
                if active and not interrupted:
                    # 单独运行的短命令完成后立即接续下一项。
                    with suppress(subprocess.TimeoutExpired):
                        next(iter(active.values())).process.wait(timeout=.05)
        finally:
            if active:
                _shutdown(active, interrupted)
    if interrupted:
        print("门禁已中断，子进程已回收", file=sys.stderr)
        return 128 + interrupted[0]
    return int(failed)


def _shutdown(active: dict[int, Running], interrupted: list[int]) -> None:
    """仅处理本轮独立进程组。给测试留出收尾时间，二次中断立即强制结束。"""
    for pid in active:
        with suppress(ProcessLookupError):
            os.killpg(pid, interrupted[0] if interrupted else signal.SIGTERM)
    deadline = time.monotonic() + 3
    while len(interrupted) < 2 and active and time.monotonic() < deadline:
        for pid, item in list(active.items()):
            item.process.poll()
            try:
                os.killpg(pid, 0)
            except ProcessLookupError:
                del active[pid]
        if active:
            time.sleep(.05)
    for pid, item in active.items():
        with suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)
        item.process.wait()


def main() -> int:
    try:
        schedule = plan(sys.argv[1:], os.getenv("DOCRESTORE_PYTEST_WORKERS"))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    print(f"quality jobs={schedule.jobs}", flush=True)
    if any(cmd[:len(PYTEST)] == PYTEST for lane in schedule.lanes for cmd in lane):
        print(f"pytest workers={schedule.workers}", flush=True)
    return run(schedule)


if __name__ == "__main__":
    raise SystemExit(main())
