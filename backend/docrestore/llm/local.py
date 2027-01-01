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

"""本地 LLM 精修器（通过 OpenAI 兼容 API）"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from docrestore.llm import request_budget
from docrestore.llm.base import BaseLLMRefiner

if TYPE_CHECKING:
    from docrestore.pipeline.llama_swap import LlamaSwap


class LocalLLMRefiner(BaseLLMRefiner):
    """本地 LLM 精修器（ollama/vllm/llama.cpp 等 OpenAI 兼容服务）。

    与 CloudLLMRefiner 共享 refine/fill_gap/final_refine（本地场景数据不出本地）。
    """

    swap: LlamaSwap | None = None

    def _counter(self) -> request_budget.Meter | None:
        if self.swap is None or not self.swap.matches(self._config):
            return None
        return self.swap.count_request

    def _build_kwargs(
        self, messages: list[dict[str, str]], *, prediction_content: str | None = None,
    ) -> dict[str, object]:
        kwargs = super()._build_kwargs(messages, prediction_content=prediction_content)
        if self.swap is not None:
            # 免密端点仍需满足 SDK 非空约束，禁止读取或转发环境中的云端凭据。
            kwargs["api_key"] = "not-required"
        return kwargs

    @asynccontextmanager
    async def _rate_limit(self) -> AsyncIterator[None]:
        async with super()._rate_limit():
            if self.swap is None:
                yield
            else:
                async with self.swap.inference():
                    yield
