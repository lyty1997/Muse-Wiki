# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Paddle 客户端回收边界。只有当轮可核对的同卡、同进程余量允许短暂延后。"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from docrestore.ocr.hardware_profile import CANVAS_GPU_MIN_MIB
from docrestore.pipeline import resources
from docrestore.pipeline.config import OCRConfig

CHECKPOINT = 20
MAX_ATTEMPTS = CHECKPOINT + CHECKPOINT // 2


@dataclass(frozen=True)
class Policy:
    """固定间隔不读取机器状态。只有自动且具备延后资格时才保留设备约束。"""

    limit: int
    card: int | None = None
    margin_mib: int = 0


def policy(config: OCRConfig, *, managed: bool = False) -> Policy:
    interval = config.paddle_restart_interval
    if isinstance(interval, int):
        return Policy(interval)
    if (
        sys.platform == "linux" and not config.production_runtime
        and config.paddle_pipeline == "vl" and config.paddle_pipeline_version == "v1.6"
        and config.paddle_server_model_name == "PaddleOCR-VL-1.6-0.9B"
        and not config.paddle_use_doc_unwarping and not config.paddle_worker_script
        and config.paddle_server_python and config.paddle_python
        and config.paddle_server_host in ("127.0.0.1", "localhost")
        and (config.paddle_server_url == config.build_default_paddle_server_url()
             or (managed and not config.paddle_server_url))
        and config.resolved_ocr_acceleration_profile == "gpu_balanced"
        and config.gpu_id is not None
    ):
        return Policy(
            MAX_ATTEMPTS, int(config.gpu_id), config.gpu_memory_safety_margin_mib,
        )
    return Policy(CHECKPOINT)


def _client_mib(pid: int, pci: str) -> int | None:
    """读进程与物理卡对应的唯一记录。不能用整卡占用或其他进程的记录代替。"""
    output = subprocess.check_output(  # noqa: S603 — 固定可执行文件与查询字段
        ["/usr/bin/nvidia-smi", "--query-compute-apps=pid,gpu_bus_id,used_gpu_memory",
         "--format=csv,noheader,nounits"], timeout=1, text=True,
        stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    matches = []
    for row in output.splitlines():
        process, address, used = (s.strip() for s in row.split(","))
        if process == str(pid):
            matches.append((address.lower(), used))
    if len(matches) != 1 or matches[0][0] != pci.lower():
        return None
    return int(matches[0][1])


def check_client(rule: Policy, pid: int) -> str:
    """只返回受控原因。缺失、过期或不可解析的读数都不延长生命周期。"""
    try:
        host = resources.snapshot(0, margin_mib=rule.margin_mib)
        if (rule.card is None or host.allowed != (rule.card,) or len(host.cards) != 1
                or host.cards[0].index != rule.card or pid <= 0):
            return "device_unknown"
        card = host.cards[0]
        address = card.physical_address
        if (not address or card.available is None
                or card.available < CANVAS_GPU_MIN_MIB
                or host.ram_mib is None or host.ram_mib < 16384):
            return "capacity"
        status = Path(f"/proc/{pid}/status").read_text(
            encoding="ascii", errors="replace",
        )
        high = re.findall(r"^VmHWM:[ \t]+([0-9]+)[ \t]+kB$", status, re.MULTILINE)
        if len(high) != 1 or not 0 < int(high[0]) <= 3 * 1024**2:
            return "client_ram"
        used = _client_mib(pid, address)
        if used is None or not 0 < used <= 1024:
            return "client_vram"
        if not 0 <= time.monotonic_ns() - host.measured_ns <= 2_000_000_000:
            return "stale"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "probe_unknown"
    return "defer"
