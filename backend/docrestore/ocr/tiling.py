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

"""DeepSeek-OCR-2 图片分块，保留网格选择和逐行裁剪顺序。"""

from __future__ import annotations

from PIL import Image


def _find_closest_aspect_ratio(
    aspect_ratio: float,
    target_ratios: list[tuple[int, int]],
    width: int,
    height: int,
    image_size: int,
) -> tuple[int, int]:
    """找到最接近原图宽高比的 tile 网格方案"""
    best_ratio_diff = float("inf")
    best_ratio = (1, 1)
    area = width * height
    for ratio in target_ratios:
        target_ar = ratio[0] / ratio[1]
        ratio_diff = abs(aspect_ratio - target_ar)
        if ratio_diff < best_ratio_diff:
            best_ratio_diff = ratio_diff
            best_ratio = ratio
        elif ratio_diff == best_ratio_diff:
            if area > 0.5 * image_size * image_size * ratio[0] * ratio[1]:
                best_ratio = ratio
    return best_ratio


def _count_tiles(
    orig_width: int,
    orig_height: int,
    min_crops: int,
    max_crops: int,
    image_size: int,
) -> tuple[int, int]:
    """计算最佳 tile 网格"""
    aspect_ratio = orig_width / orig_height
    target_ratios = sorted(
        {
            (i, j)
            for n in range(min_crops, max_crops + 1)
            for i in range(1, n + 1)
            for j in range(1, n + 1)
            if min_crops <= i * j <= max_crops
        },
        key=lambda x: x[0] * x[1],
    )
    return _find_closest_aspect_ratio(
        aspect_ratio,
        target_ratios,
        orig_width,
        orig_height,
        image_size,
    )


def _dynamic_preprocess(
    image: Image.Image,
    min_crops: int,
    max_crops: int,
    image_size: int,
) -> tuple[list[Image.Image], tuple[int, int]]:
    """动态裁切：resize 到最佳网格尺寸，按 tile 切分"""
    orig_width, orig_height = image.size
    ratio = _count_tiles(
        orig_width, orig_height, min_crops, max_crops, image_size
    )
    target_width = image_size * ratio[0]
    target_height = image_size * ratio[1]
    blocks = ratio[0] * ratio[1]

    resized = image.resize((target_width, target_height))
    tiles: list[Image.Image] = []
    cols = target_width // image_size
    for i in range(blocks):
        x0 = (i % cols) * image_size
        y0 = (i // cols) * image_size
        tiles.append(
            resized.crop(
                (x0, y0, x0 + image_size, y0 + image_size)
            )
        )
    return tiles, ratio
