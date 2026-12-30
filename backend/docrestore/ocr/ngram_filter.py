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

"""滑动窗口 ngram 循环抑制 logits processor

从 DeepSeek-OCR-2 提取，补全类型注解，去除 transformers 依赖。
vLLM 的 LogitsProcessor 协议只需 __call__(input_ids, scores)。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import torch


class NoRepeatNGramLogitsProcessor:
    """在最近 window_size token 内检测重复 ngram，ban 掉会导致循环的 token。

    白名单 token（如表格标签 <td>/<td>）不受限制。
    """

    # 兜底默认，生产路径由 OCRConfig.ngram_window_size 传入（当前 90）
    DEFAULT_WINDOW_SIZE = 90

    def __init__(
        self,
        ngram_size: int,
        window_size: int = DEFAULT_WINDOW_SIZE,
        whitelist_token_ids: set[int] | None = None,
    ) -> None:
        if ngram_size <= 0:
            msg = f"ngram_size 必须为正整数，当前值: {ngram_size}"
            raise ValueError(msg)
        if window_size <= 0:
            msg = f"window_size 必须为正整数，当前值: {window_size}"
            raise ValueError(msg)
        self.ngram_size = ngram_size
        self.window_size = window_size
        self.whitelist_token_ids = whitelist_token_ids or set()

    def _banned_tokens(self, input_ids: Sequence[int]) -> set[int]:
        """在窗口内查找与末尾前缀相同的历史片段，排除白名单后继。"""
        n = self.ngram_size
        # 旧实现 n=1 时把整个序列作前缀，不屏蔽任何 token。
        if n == 1 or len(input_ids) < n or self.window_size < n:
            return set()

        width = n - 1
        prefix = input_ids[-width:]
        start = max(0, len(input_ids) - self.window_size)
        # 先比首个 token，避免为窗口里每个候选都切片并构造元组。
        banned = {
            input_ids[i + width]
            for i in range(start, len(input_ids) - width)
            if input_ids[i] == prefix[0] and input_ids[i : i + width] == prefix
        }
        banned.difference_update(self.whitelist_token_ids)
        return banned

    def __call__(
        self,
        input_ids: Sequence[int],
        scores: torch.Tensor,
    ) -> torch.Tensor:
        """扫描滑动窗口内的 ngram，ban 掉重复 token。"""
        banned_tokens = self._banned_tokens(input_ids)
        if banned_tokens:
            scores = scores.clone()
            for token in banned_tokens:
                scores[token] = -float("inf")

        return scores
