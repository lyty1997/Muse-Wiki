# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""给使用受控传输的测试提供同一个确定性执行槽。实际执行预算检查仍走生产路径。"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from docrestore.llm.base import BaseLLMRefiner
from docrestore.llm.local import LocalLLMRefiner
from docrestore.llm.request_budget import Count
from docrestore.pipeline import fixed_unit, llama_swap


async def count_payload(payload: dict[str, object]) -> Count:
    # 该测试模型定义一个 UTF-8 字节恰好一个 token，另有两个开始和结束符。
    assert not ({"api_key", "base_url", "timeout", "num_retries"} & payload.keys())
    data = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    return Count(len(data) + 2, 2_000_000)


def bind_slot(patch: pytest.MonkeyPatch) -> None:
    for refiner in (BaseLLMRefiner, LocalLLMRefiner):
        patch.setattr(refiner, "_counter", lambda _: count_payload)


def bind_unit(patch: pytest.MonkeyPatch) -> fixed_unit.Instance:
    identity = fixed_unit.Instance(731, "1" * 32, ("00000000:01:00.0",))
    patch.setattr(llama_swap, "_runtime", AsyncMock(return_value=identity))
    return identity
