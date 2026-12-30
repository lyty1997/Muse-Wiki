# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""仅将能在完整来源中独立证明的强调放回原位。"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from docrestore.output.markdown_refs import MarkdownDocument, page_marker_candidates
from docrestore.processing.refinement_structure import (
    SourceBlock,
    change_kind,
    source_blocks,
)

_Span = tuple[int, int]


@dataclass(frozen=True, slots=True)
class Rollback:
    """范围始终指向本阶段的输入字符串，右端不含分隔符。"""

    text: str
    reason: str
    restored: tuple[_Span, ...]
    kept: tuple[_Span, ...] = ()

    @classmethod
    def whole(cls, source: str, reason: str) -> Rollback:
        return cls(source, reason, ((0, len(source)),))


def _boundaries(
    text: str, blocks: list[SourceBlock], registered: Collection[str] | None,
) -> bool:
    """标题、页标是不可跳过的边界。其他跨块结构不参与局部回退。"""
    markers = {m.span(): m[1] for m in page_marker_candidates(text)}
    names = set(registered or ())
    if set(markers.values()) != names or len(markers) != len(names):
        return False
    for block in blocks:
        if not block.independent:
            return False
        if block.kind == "html_block":
            if not registered or not markers.pop((block.start, block.end), None):
                return False
        elif block.kind == "heading_open":
            if not block.tokens[0].markup.startswith("#") or any(
                c.type != "text" for c in block.tokens[1].children or ()
            ):
                return False
        elif block.kind != "paragraph_open":
            return False
    return not markers


def _ambiguity(left: list[SourceBlock]) -> str:
    # 即使未解析为链接，裸标签也可能在另一个片段中绑定定义。
    seen: set[str] = set()
    for old in left:
        if old.kind == "paragraph_open":
            if not old.plain_line or any(c in old.raw for c in "[]<>*"):
                return "unverified_scope"
            if old.raw in seen:
                return "ambiguous"
            seen.add(old.raw)
    return ""


def recover_emphasis(
    source: str, proposed: str, registered: Collection[str] | None,
) -> Rollback:
    """只匹配唯一的原文子序列。固定边界须完整出现，不允许跨页或跨章节跳过。"""
    left = source_blocks(MarkdownDocument(source))
    right = source_blocks(MarkdownDocument(proposed))
    if (left is None or right is None or not _boundaries(source, left, registered)
            or not _boundaries(proposed, right, registered)):
        return Rollback.whole(source, "unverified_scope")
    if reason := _ambiguity(left):
        return Rollback.whole(source, reason)

    keys = [block.raw.replace("**", "") for block in right]
    kept: list[_Span] = []
    restored: list[_Span] = []
    parts: list[str] = []
    cursor = j = 0
    for old in left:
        new = right[j] if j < len(right) else None
        if new and (old.kind, old.raw) == (new.kind, new.raw):
            j += 1
        elif old.kind != "paragraph_open":
            return Rollback.whole(source, "boundary")
        elif new and old.raw == keys[j] and change_kind(old, new) == "bold":
            parts.extend((source[cursor:old.start], new.raw))
            cursor = old.end
            kept.append((old.start, old.end))
            j += 1
        else:
            restored.append((old.start, old.end))
    if j != len(right):
        return Rollback.whole(source, "unmapped")
    if not kept:
        return Rollback.whole(source, "no_independent_edit")
    parts.append(source[cursor:])
    return Rollback(
        "".join(parts), "independent_emphasis", tuple(restored), tuple(kept),
    )
