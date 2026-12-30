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

"""DocRestore 文档照片还原为 Markdown。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from docrestore.pipeline.config import PipelineConfig

__all__ = ["PipelineConfig"]


def __getattr__(name: str) -> type[PipelineConfig]:
    """保留顶层配置入口，独立 watchdog 启动不加载转换依赖。"""
    if name != "PipelineConfig":
        raise AttributeError(name)
    from docrestore.pipeline.config import PipelineConfig

    globals()[name] = PipelineConfig
    return PipelineConfig
