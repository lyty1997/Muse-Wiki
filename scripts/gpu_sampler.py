#!/usr/bin/env python3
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

"""nvidia-smi 持续采样，写出 CSV 时序。

用法：
    python scripts/gpu_sampler.py --gpu-id 0 --interval-ms 500 \\
        --output output/bench/gpu_trace.csv

SIGTERM/SIGINT 信号到来时：
- 向 nvidia-smi 子进程发 SIGTERM
- 保证 CSV 写完 flush 后退出（父进程拿到完整数据）
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path
from types import FrameType


def _run(
    gpu_id: str, interval_ms: int, output: Path, *, watch_stdin: bool = False,
) -> int:
    """启动 nvidia-smi -lms 循环采样，stdout 重定向到 output CSV。"""
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        print("未找到 nvidia-smi，无法采样 GPU", file=sys.stderr)
        return 1

    output.parent.mkdir(parents=True, exist_ok=True)
    argv = [
        nvidia_smi,
        "--query-gpu=timestamp,index,utilization.gpu,utilization.memory,"
        "memory.used,memory.total,temperature.gpu,power.draw",
        "--format=csv,nounits",
        f"--id={gpu_id}",
        f"-lms={interval_ms}",
    ]

    stopping = False

    def stop(_signo: int, _frame: FrameType | None) -> None:
        nonlocal stopping
        stopping = True

    def watch_owner() -> None:
        nonlocal stopping
        try:
            # 此管道不传业务数据。仅基准进程持有写端，异常退出也会触发 EOF。
            os.read(0, 1)
        finally:
            stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if watch_stdin:
        threading.Thread(target=watch_owner, daemon=True).start()
    with output.open("w", encoding="utf-8", buffering=1) as fout:
        proc = subprocess.Popen(  # noqa: S603 — nvidia_smi 来自 shutil.which
            argv,
            stdin=subprocess.DEVNULL,
            stdout=fout,
        )
        try:
            while not stopping:
                try:
                    return proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    continue
            proc.terminate()
            try:
                return proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                return 0
        finally:
            # 若 wait 被打断，兜底确保子进程退出
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def main() -> None:
    parser = argparse.ArgumentParser(description="nvidia-smi GPU 采样器")
    parser.add_argument(
        "--gpu-id", default="0",
        help="GPU 索引（对应 nvidia-smi --id）",
    )
    parser.add_argument(
        "--interval-ms", type=int, default=500, help="采样间隔（毫秒）",
    )
    parser.add_argument("--output", required=True, help="输出 CSV 路径")
    parser.add_argument("--watch-stdin", action="store_true", help="父进程关闭管道后停止")
    args = parser.parse_args()

    rc = _run(
        args.gpu_id, args.interval_ms, Path(args.output), watch_stdin=args.watch_stdin,
    )
    # nvidia-smi 被 SIGTERM 打断时返回非 0，不作为失败看待
    sys.exit(0 if rc in (0, -signal.SIGTERM, 143) else rc)


if __name__ == "__main__":
    main()
