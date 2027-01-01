# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""通过原启动器管理短寿命进程组，不绑定端口、不启动实际服务。"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("setsid") is None, reason="Linux 进程组",
)


def _executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\nset -eu\n" + body + "\n")
    path.chmod(0o700)


def _start(root: Path, mode: str) -> subprocess.Popen[bytes]:
    (root / "scripts").mkdir()
    (root / "frontend/node_modules").mkdir(parents=True)
    script = root / "scripts/start.sh"
    shutil.copyfile(Path(__file__).parents[2] / "scripts/start.sh", script)
    hook = root / "etc/profile.d/conda.sh"
    hook.parent.mkdir(parents=True)
    hook.touch()
    _executable(root / "conda", """
case "$1" in
    info) echo "$HOME";;
    env) echo "docrestore active";;
esac
""")
    _executable(root / "curl", """
[[ "$TEST_EXIT" != "boot" && "$TEST_EXIT" != "interrupt" && -e "$HOME/backend" ]]
""")
    _executable(root / "npm", "exit 19")
    _executable(root / "python", """
echo $$ > "$HOME/backend"
if [[ "$TEST_EXIT" == "boot" ]]; then exit 9; fi
until [[ -e "$HOME/exit" && "$TEST_EXIT" == "backend" ]]; do sleep 0.02; done
exit 7
""")
    _executable(root / "npx", """
echo $$ > "$HOME/front"
sleep 30 &
echo $! > "$HOME/worker"
until [[ -e "$HOME/exit" && "$TEST_EXIT" == "frontend" ]]; do sleep 0.02; done
exit 8
""")
    return subprocess.Popen(  # noqa: S603 — 只执行本仓脚本，隔离 PATH 和所有服务
        ["/bin/bash", str(script)], cwd=root, start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={"PATH": str(root) + ":/usr/bin:/bin", "HOME": str(root), "TEST_EXIT": mode,
             "DOCRESTORE_LLAMA_SWAP_MODEL": ""},
    )


def _alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(") ")[1][0] != "Z"
    except FileNotFoundError:
        return False


def _pid(root: Path, name: str) -> int:
    ready = root / name
    deadline = time.monotonic() + 4
    while not ready.exists() or not ready.stat().st_size:
        if time.monotonic() >= deadline:
            pytest.fail("启动器没有拉起预期的本次测试子进程")
        time.sleep(0.015)
    return int(ready.read_text())


@pytest.mark.parametrize(("mode", "code"), [
    ("boot", 9), ("backend", 7), ("frontend", 8), ("stop", 143), ("interrupt", 130),
])
def test_launcher_owns_until_group_exit(tmp_path: Path, mode: str, code: int) -> None:
    launcher = _start(tmp_path, mode)
    try:
        backend = _pid(tmp_path, "backend")
        group = [backend]
        if mode not in ("boot", "interrupt"):
            front, worker = _pid(tmp_path, "front"), _pid(tmp_path, "worker")
            assert os.getpgid(worker) == front
            assert os.getpgid(backend) == backend
            group.extend((front, worker))
        if mode == "interrupt":
            launcher.send_signal(signal.SIGINT)
        elif mode == "stop":
            launcher.terminate()
        else:
            (tmp_path / "exit").touch()
        assert launcher.wait(timeout=6) == code
        assert not any(map(_alive, group))
        if mode in ("boot", "interrupt"):
            assert not (tmp_path / "front").is_file()
    finally:
        if launcher.poll() is None:
            launcher.kill()
        launcher.wait(timeout=3)
        # 旧版失败时也只清理本次临时目录内记录、由 setsid 建立的两组。
        for name in ("backend", "front"):
            record = tmp_path / name
            if record.is_file() and record.stat().st_size:
                pid = int(record.read_text())
                with suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
