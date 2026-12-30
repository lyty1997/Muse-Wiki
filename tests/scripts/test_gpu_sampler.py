# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""在真实独立进程组中核对基准退出后的采样器与 CSV。"""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from docrestore.supervisor.ownership import read_process_identity


@pytest.mark.skipif(sys.platform != "linux", reason="通过 Linux 进程身份核验退出")
@pytest.mark.parametrize("interrupted", [False, True])
def test_sampler_stops_with_benchmark(tmp_path: Path, *, interrupted: bool) -> None:
    """父进程被强杀时没有 finally，拒绝正常终止的采样子进程也应退出。"""
    fake = tmp_path / "nvidia-smi"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print(os.getppid(), os.getpid(), flush=True)\n"
        "for _ in range(300):\n"
        "    if os.path.exists(__file__ + '.done'): break\n"
        "    print('sample', flush=True)\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    trace = tmp_path / "trace.csv"
    script = (
        "from scripts.bench_ocr import _start_gpu_sampler, _stop_gpu_sampler\n"
        "from pathlib import Path\n"
        "import sys\n"
        "sampler = _start_gpu_sampler('0', Path(sys.argv[1]), 50)\n"
        "input()\n"
        "_stop_gpu_sampler(sampler)\n"
    )
    with subprocess.Popen(  # noqa: S603 — 仅运行本测试脚本与合成采样进程
        [sys.executable, "-c", script, str(trace)], stdin=subprocess.PIPE,
        env={**os.environ, "PATH": str(tmp_path)},
    ) as parent:
        try:
            deadline = time.monotonic() + 8
            while not trace.exists() or b"sample" not in trace.read_bytes():
                assert time.monotonic() < deadline
                time.sleep(0.02)
            pids = trace.read_text().splitlines()[0].split()
            identities = [read_process_identity(int(pid)) for pid in pids]
            assert len(identities) == 2
            assert all(identities)
            if interrupted:
                parent.kill()
            else:
                assert parent.stdin
                parent.stdin.write(b"stop\n")
                parent.stdin.flush()
            assert parent.wait(8) == (-signal.SIGKILL if interrupted else 0)
            deadline = time.monotonic() + 4
            for identity in identities:
                assert identity is not None
                while read_process_identity(identity.pid) == identity:
                    assert time.monotonic() < deadline
                    time.sleep(0.02)
            snapshot = trace.read_bytes()
            time.sleep(0.12)
            assert trace.read_bytes() == snapshot
        finally:
            if parent.poll() is None:
                parent.kill()
            fake.with_suffix(".done").touch()
