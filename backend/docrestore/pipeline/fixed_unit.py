# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""只核对预装固定单元的实际进程和运行状态，不读取启动命令或环境。"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from docrestore.ocr.engine_manager import EngineManager
from docrestore.supervisor.base import ProcessTerminationError

UNIT = "muse-wiki-llama.service"
PORT = 18081


@dataclass(frozen=True, repr=False)
class Instance:
    pid: int
    generation: str
    locations: tuple[str, ...] | None


def _properties() -> dict[str, str]:
    data = subprocess.check_output(  # noqa: S603 — 固定单元和属性
        ["/usr/bin/systemctl", "--user", "show", UNIT,
         "-p", "LoadState,ActiveState,MainPID,InvocationID,KillMode,ControlGroup"],
        text=True, timeout=5, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
    )
    return dict(line.split("=", 1) for line in data.splitlines() if "=" in line)


def _devices(pid: int) -> tuple[str, ...] | None:
    try:
        data = subprocess.check_output(  # noqa: S603 — 固定查询，不传用户参数
            ["/usr/bin/nvidia-smi", "--query-compute-apps=pid,gpu_bus_id",
             "--format=csv,noheader,nounits"], timeout=5, text=True,
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    found = set()
    for row in data.splitlines():
        process, _, address = row.partition(",")
        if process.strip() == str(pid):
            value = address.strip().lower()
            if not re.fullmatch(r"[0-9a-f]{4,8}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", value):
                return None
            found.add(value)
    return tuple(sorted(found)) or None


def _owns_listener(pid: int) -> bool:
    listeners = EngineManager._loopback_listener_inodes(PORT)
    if not listeners:
        return False
    directory = Path(f"/proc/{pid}/fd")
    found: set[str] = set()
    for path in directory.iterdir():
        try:
            name = os.readlink(path)
        except FileNotFoundError:
            continue
        if name.startswith("socket:["):
            found.add(name[8:-1])
    return listeners <= found


def running() -> Instance:
    """用真实主进程的监听句柄绑定本机端点，不能把端口可访问当作运行时归属。"""
    state = _properties()
    pid = int(state.get("MainPID", "0"))
    generation = state.get("InvocationID", "")
    if (pid <= 0 or state.get("LoadState") != "loaded"
            or state.get("ActiveState") != "active"
            or state.get("KillMode") != "control-group"
            or not re.fullmatch("[0-9a-f]{32}", generation)
            or not _owns_listener(pid)):
        raise RuntimeError("无法核验本机精修单元的进程、代次或监听归属")
    return Instance(pid, generation, _devices(pid))


def _empty(group: str) -> bool:
    """cgroup v2 的 populated 包括整棵子树。消失的单元组也已排空。"""
    if not group:
        return True
    root = Path("/sys/fs/cgroup")
    if not (root / "cgroup.controllers").exists():
        return False
    node = (root / group.lstrip("/")).resolve()
    if not node.is_relative_to(root) or node.name != UNIT:
        return False
    try:
        return "populated 0" in (node / "cgroup.events").read_text().splitlines()
    except FileNotFoundError:
        return not node.exists()


def _confirm_exit(pid: int, group: str) -> None:
    after = _properties()
    if (after.get("MainPID") != "0" or after.get("ActiveState") != "inactive"
            or (pid > 0 and Path(f"/proc/{pid}").exists())
            or not _empty(group)
            or EngineManager._loopback_listener_inodes(PORT)):
        raise ProcessTerminationError(pid)


def control(action: str, expected: Instance | None = None) -> None:
    """固定目的地和参数。退出证据不充分时保持失败，不凭命令返回码放开显卡。"""
    if action not in {"start", "stop"}:
        raise ValueError("不支持的本机模型操作")
    pid = 0
    try:
        state = _properties()
        pid = int(state.get("MainPID", "0"))
        if (state.get("KillMode") != "control-group"
                or state.get("LoadState") != "loaded"):
            raise RuntimeError("固定单元未启用进程组回收")
        if action == "start" and (pid or state.get("ActiveState") != "inactive"):
            raise ProcessTerminationError(pid)
        if expected is not None and (
            pid != expected.pid or state.get("InvocationID") != expected.generation
        ):
            raise ProcessTerminationError(expected.pid)
        group = state.get("ControlGroup", "")
        if pid and not group:
            raise ProcessTerminationError(pid)
        subprocess.run(  # noqa: S603 — 动作只允许启停固定单元
            ["/usr/bin/systemctl", "--user", action, UNIT], timeout=60,
            check=True, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if action == "stop":
            _confirm_exit(pid, group)
    except ProcessTerminationError:
        raise
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        if action == "stop":
            raise ProcessTerminationError(pid) from None
        raise
