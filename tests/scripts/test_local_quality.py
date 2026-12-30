# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""本地门禁的资源约束、命令接续与进程组回收。"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts import check_quality as gate


def test_nested_cpu_and_memory_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """即使主机空闲，父级 CPU 配额和子级剩余内存也必须生效。"""
    data = {
        "/proc/self/cgroup": "0::/parent/child\n",
        "/proc/meminfo": "MemAvailable: 41943040 kB\n",
        "/sys/fs/cgroup/parent/cpu.max": "650000 100000",
        "/sys/fs/cgroup/parent/child/cpu.max": "max 100000",
    }
    monkeypatch.setattr(gate, "_read", lambda p: data.get(str(p), ""))
    monkeypatch.setattr(
        os, "sched_getaffinity", lambda _: set(range(32)), raising=False,
    )
    assert gate.capacity() == 6
    data["/sys/fs/cgroup/parent/child/memory.max"] = str(8 << 30)
    data["/sys/fs/cgroup/parent/child/memory.current"] = str(6 << 30)
    assert gate.capacity() == 2
    data["/sys/fs/cgroup/parent/child/memory.current"] = str(9 << 30)
    assert gate.capacity() == 1
    data.clear()
    assert gate.capacity() == 32
    data["/proc/meminfo"] = "MemAvailable: 2097152 kB\n"
    assert gate.capacity() == 2


def test_plans_keep_coverage_and_reserve_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def commands(plan: gate.Plan) -> list[str]:
        return sorted(" ".join(cmd).split(" --maxWorkers")[0].split(" -n ")[0]
                      for lane in plan.lanes for cmd in lane)

    monkeypatch.setattr(gate, "capacity", lambda: 48)
    large = gate.plan([], None)
    assert (large.jobs, large.workers) == (4, 32)
    assert "--maxWorkers=8" in large.lanes[1][-1]
    manual = gate.plan([], "40")
    assert manual.workers == 40
    assert "--maxWorkers=4" in manual.lanes[1][-1]
    assert gate.plan([], "64").jobs == 1
    serial = gate.plan([], "1")
    assert serial.jobs == serial.workers == 1
    for bad in ("", "-1", "2.5", "0", " 4", "65", "8 --help"):
        with pytest.raises(ValueError, match="DOCRESTORE_PYTEST_WORKERS"):
            gate.plan([], bad)
    for slots in range(1, 129):
        monkeypatch.setattr(gate, "capacity", lambda n=slots: n)
        current = gate.plan([], None)
        assert 1 <= current.workers <= min(32, slots)
        assert current.jobs + current.workers - 1 <= slots
        assert commands(current) == commands(serial)

    def no_detection() -> int:
        raise AssertionError("CI 作业不能读取本地并行度")

    monkeypatch.setattr(gate, "capacity", no_detection)
    ci = gate.plan(["--ci", "true", "true", "true"], "4")
    assert ci.jobs == 1
    assert ci.workers == 4
    assert ("npm", "--prefix", "frontend", "run", "test") in ci.lanes[1]


def test_missing_checkout_blocks_only_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    marker = tmp_path / "other"
    touch = (
        sys.executable, "-c", "import pathlib,sys;pathlib.Path(sys.argv[1]).touch()",
    )
    forbidden = tmp_path / "pytest"
    schedule = gate.Plan(2, 2, [
        [gate.CHECKOUT, (*touch, str(forbidden))], [(*touch, str(marker))],
    ])
    assert gate.run(schedule) == 1
    assert marker.exists()
    assert not forbidden.exists()


def _wait_file(path: Path, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 8
    while not path.exists() and time.monotonic() < deadline:
        assert process.poll() is None
        time.sleep(.01)
    assert path.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux 进程组回收")
def test_gate_interrupt_reaps_group_and_stops_queue(tmp_path: Path) -> None:
    """首个信号触发清理，拒绝退出的子进程在二次中断时必须被回收。"""
    child = """
import os, signal, time
from pathlib import Path
def note(sig, frame):
    Path('terminating').touch()
signal.signal(signal.SIGTERM, note)
signal.signal(signal.SIGINT, signal.SIG_IGN)
Path('pid').write_text(str(os.getpid()))
Path('ready').touch()
time.sleep(15)
"""
    main = """
from scripts import check_quality as gate
import os, sys
os.chdir(sys.argv[1])
command = (sys.executable, '-c', sys.argv[2])
extra = (sys.executable, '-c', "from pathlib import Path; Path('started').touch()")
raise SystemExit(gate.run(gate.Plan(4, 2, [[command, extra]])))
"""
    root = Path(__file__).resolve().parents[2]
    with subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", main, str(tmp_path), child], cwd=root,
    ) as proc:
        try:
            _wait_file(tmp_path / "ready", proc)
            pid = int((tmp_path / "pid").read_text())
            assert os.getpgid(pid) == pid
            proc.terminate()
            _wait_file(tmp_path / "terminating", proc)
            proc.send_signal(signal.SIGINT)
            assert proc.wait(timeout=5) == 128 + signal.SIGTERM
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            assert not (tmp_path / "started").exists()
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=6)
