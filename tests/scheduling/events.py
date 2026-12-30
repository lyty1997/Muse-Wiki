# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""跨册顺序判据。计数来自锁内入口、最终发送参数与真实缓存，独立于调度决策。"""

from __future__ import annotations

import math
from collections.abc import Mapping


def check_books(
    times: Mapping[str, float], counts: Mapping[str, int], *,
    requests: tuple[int, int], hits: int, peer: bool = True,
    suspended: bool = False,
) -> None:
    """只用于就绪且不存在真实资源冲突的分册。首册失败时允许主识别提前终止。"""
    if any(not math.isfinite(t) or t < 0 for t in times.values()):
        raise ValueError("缺少单调时间")
    if counts.get("timeout", 0) or counts.get("wait", 0):
        raise ValueError("校准仍阻塞处理")
    if counts.get("hitA", 0) + counts.get("hitB", 0) != hits:
        raise ValueError("实际复用次数不符")
    for key, expected in zip("AB", requests, strict=True):
        if (counts.get("request" + key, 0) != expected
                or counts.get("sample" + key, 0) != expected):
            raise ValueError("有效请求或样本不符")
    if not peer:
        if counts.get("createB", 0) or counts.get("ocrB", 0):
            raise ValueError("单册启动不存在的任务")
        return
    if (counts.get("ocrB", 0) != 2 or "ocrB" not in times
            or "createB" not in times or times["createB"] > times["ocrB"]):
        raise ValueError("未实际执行第二册识别")
    if suspended:
        _overlap(times)


def _overlap(times: Mapping[str, float]) -> None:
    if not all(k in times for k in ("requestA", "resume", "doneA")):
        raise ValueError("缺少首册暂停或退出证据")
    if not (times["requestA"] < times["resume"] <= times["doneA"]
            and times["ocrB"] < times["resume"]):
        raise ValueError("无冲突时仍串行")
