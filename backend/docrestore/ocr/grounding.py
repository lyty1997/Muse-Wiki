# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""DeepSeek 的侧栏过滤、裁图和补缺共用的标签及原始框位。"""

import ast
import re

GROUNDING_TAG = re.compile(
    r"<\|ref\|>(.*?)<\|/ref\|><\|det\|>(.*?)<\|/det\|>", re.DOTALL,
)
Box = tuple[int, int, int, int]


def grounding_boxes(raw: str) -> list[Box | None]:
    """每个子项保留一个位置。整组不可解析或为空时仍占用一个图片编号。"""
    try:
        group = ast.parse(raw.strip(), mode="eval").body
    except (SyntaxError, ValueError):
        return [None]
    if not isinstance(group, (ast.List, ast.Tuple)) or not group.elts:
        return [None]
    boxes: list[Box | None] = []
    for node in group.elts:
        if (not isinstance(node, (ast.List, ast.Tuple)) or len(node.elts) != 4
                or not all(isinstance(v, ast.Constant) and type(v.value) is int
                           and 0 <= v.value <= 999 for v in node.elts)):
            boxes.append(None)
            continue
        x1, y1, x2, y2 = ast.literal_eval(node)
        boxes.append((x1, y1, x2, y2))
    return boxes
