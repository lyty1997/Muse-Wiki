# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""普通文档的精修冗余裁决。只对完整来源中的具体出现位置授权。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import groupby

from docrestore.models import PageOCR
from docrestore.output.markdown_refs import MarkdownDocument, page_marker_candidates
from docrestore.processing.refinement_structure import (
    SourceBlock,
    change_kind,
    source_blocks,
)

_Box = tuple[int, int, int, int]


@dataclass(frozen=True, slots=True)
class Occurrence:
    """页与版面索引用于本地回查，块序号仅在本次原稿中有效。"""

    page: int
    region: int
    reason: str
    block: int = -1
    count: int = 1


@dataclass(frozen=True, slots=True)
class Cleanup:
    source: str
    proposed: str | None
    removed: tuple[Occurrence, ...] = ()
    review: tuple[Occurrence, ...] = ()


def _intersects(a: _Box, b: _Box) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _bound(page: PageOCR) -> bool:
    w, h = page.image_size
    return (
        page.coordinate_space == "input" and page.ocr_input_path is not None
        and page.ocr_input_path == page.geometry_image_path
        and bool(page.ocr_input_sha256)
        and page.ocr_input_sha256 == page.geometry_sha256
        and page.has_eos and not page.repeat_review_required
        and all(0 <= x < r <= w and 0 <= y < b <= h
                for x, y, r, b in (reg.bbox for reg in page.layout_regions))
    )


def _hints(pages: Sequence[PageOCR]) -> Iterator[Occurrence]:
    for p, page in enumerate(pages):
        regions = page.layout_regions
        for i, region in enumerate(regions):
            if region.label in {"header", "footer"}:
                yield Occurrence(p, i, region.label)
        # 只把连续输出的同一版面块列作物理循环线索，第一处必须保留。
        at = 0
        for (role, value, _), run in groupby(
            regions, key=lambda r: (r.label, r.content, r.bbox),
        ):
            end = at + sum(1 for _ in run)
            if role == "text" and value and end - at >= 3:
                yield Occurrence(p, at + 1, "repeat", count=end - at - 1)
            at = end


def _page_ranges(
    source: str, blocks: list[SourceBlock], pages: Sequence[PageOCR],
) -> list[range] | None:
    names = [page.image_path.name for page in pages]
    markers = list(page_marker_candidates(source))
    if len(set(names)) != len(names) or [m[1] for m in markers] != names:
        return None
    positions = {(b.start, b.end): i for i, b in enumerate(blocks)
                 if b.kind == "html_block" and b.independent}
    starts = [positions.get(m.span(), -1) for m in markers]
    if not starts or starts[0] != 0 or -1 in starts:
        return None
    ends = [*starts[1:], len(blocks)]
    return [range(a + 1, b) for a, b in zip(starts, ends, strict=True)]


def _eligible(block: SourceBlock, value: str) -> bool:
    # 读数、版本、标识字段、表格、图片、行内代码或不可见结构一律不据此清理。
    return (
        bool(value) and len(value) <= 64 and value.strip() == value
        and all(c == " " or c.isalpha() and not c.isnumeric() for c in value)
        and block.plain_line and block.raw == value
    )


def _has_body_evidence(
    page: PageOCR, body: range, blocks: list[SourceBlock],
) -> bool:
    """不能用版面中孤立的文字证明两页正文不同，也不能让模板自己充当正文。"""
    regions = page.layout_regions
    start = body.start + int(regions[0].label == "header")
    stop = body.stop - int(regions[-1].label == "footer")
    remaining = (b.raw for b in blocks[start:stop]
                 if b.independent and b.kind == "paragraph_open")
    raw_pos = 0
    for region in regions:
        if region.label != "text":
            continue
        value = region.content
        if not value.strip() or value not in remaining:
            return False
        at = page.raw_text.find(value, raw_pos)
        if at < 0:
            return False
        raw_pos = at + len(value)
    return raw_pos > 0


def _edge(
    page: PageOCR, hint: Occurrence, body: range, blocks: list[SourceBlock],
) -> int | None:
    header = hint.reason == "header"
    regions = page.layout_regions
    if len(body) < 2 or hint.region != (0 if header else len(regions) - 1):
        return None
    if sum(r.label == hint.reason for r in regions) != 1:
        return None
    item = regions[hint.region]
    i = body[0 if header else -1]
    if item.image_ref or not _eligible(blocks[i], item.content):
        return None
    if header and page.source_overlap_before:
        return None
    for text in (page.raw_text, page.text):
        lines = text.strip("\r\n").splitlines()
        if not lines or lines[0 if header else -1] != item.content:
            return None
    h = page.image_size[1]
    if (item.bbox[3] > h * .1 if header else item.bbox[1] < h * .9):
        return None
    # 不接受包含正文、图或其他区域的框，也不把整页模板当作独立正文页。
    other = [r for j, r in enumerate(regions) if j != hint.region]
    if any(r.bbox[1] < item.bbox[3] if header else r.bbox[3] > item.bbox[1]
           for r in other):
        return None
    if not any(r.label == "text" and r.content.strip()
               and h * .1 <= r.bbox[1] < r.bbox[3] <= h * .9 for r in other):
        return None
    return i if _has_body_evidence(page, body, blocks) else None


def _stable(group: list[Occurrence], pages: Sequence[PageOCR]) -> bool:
    # 直接约束所有位置的跨度。不能用相邻页相近的传递闭包接受逐页漂移。
    if len(group) < 2 or len({pages[x.page].ocr_input_sha256 for x in group}) < 2:
        return False
    positions = []
    bodies = set()
    for item in group:
        page = pages[item.page]
        w, h = page.image_size
        a, b, c, d = page.layout_regions[item.region].bbox
        positions.append((a / w, b / h, c / w, d / h))
        bodies.add(tuple(" ".join(r.content.split()) for r in page.layout_regions
                         if r.label == "text"))
    return len(bodies) > 1 and all(
        max(values) - min(values) <= .02 for values in zip(*positions, strict=True)
    )


def _repeat(
    page: PageOCR, hint: Occurrence, body: range, blocks: list[SourceBlock],
) -> int | None:
    regions = page.layout_regions
    if not page.text_lines or len(body) != len(regions) or page.source_overlap_before:
        return None
    start, end = hint.region - 1, hint.region + hint.count
    box = regions[start].bbox
    value = regions[start].content
    if any(_intersects(box, r.bbox) for j, r in enumerate(regions)
           if not start <= j < end):
        return None
    claims = [line for line in page.text_lines if _intersects(box, line.bbox)]
    if len(claims) != 1 or claims[0].text != value or claims[0].bbox != box:
        return None
    if not all(_eligible(blocks[body[j]], value) for j in range(start, end)):
        return None
    if [blocks[j].raw for j in body] != [r.content for r in regions]:
        return None
    if page.text != page.raw_text or page.text.strip("\r\n") != "\n\n".join(
        r.content for r in regions
    ):
        return None
    return body[hint.region]


def _confirm(
    hints: list[Occurrence], pages: Sequence[PageOCR],
    bodies: list[range], blocks: list[SourceBlock],
) -> tuple[list[Occurrence], list[Occurrence]]:
    remove, review = [], []
    groups: dict[tuple[str, str], list[Occurrence]] = defaultdict(list)
    valid = [_bound(page) for page in pages]
    for hint in hints:
        page, body = pages[hint.page], bodies[hint.page]
        if not valid[hint.page]:
            review.append(hint)
        elif hint.reason == "repeat":
            i = _repeat(page, hint, body, blocks)
            if i is None:
                review.append(hint)
            else:
                remove.append(replace(hint, block=i))
        elif (i := _edge(page, hint, body, blocks)) is not None:
            groups[hint.reason, blocks[i].raw].append(replace(hint, block=i))
        else:
            review.append(hint)
    for group in groups.values():
        (remove if _stable(group, pages) else review).extend(group)
    return remove, review


def _without(text: str, blocks: list[SourceBlock], drop: set[int]) -> str | None:
    """按出现位置删除，保留相邻块的分隔。再次解析以拒绝误改剩余语法的剪接。"""
    if not drop:
        return text
    if 0 in drop:
        return None
    kept = [b for i, b in enumerate(blocks) if i not in drop]
    # 仅删除目标原文及其后的分隔，尾组连同它前面的分隔一起删除。
    parts = [text[:blocks[0].start]]
    for i, block in enumerate(blocks):
        if i not in drop:
            end = block.end if block is kept[-1] else blocks[i + 1].start
            parts.append(text[block.start:end])
    parts.append(text[blocks[-1].end:])
    result = "".join(parts)
    remaining = source_blocks(MarkdownDocument(result))
    if remaining is None or len(kept) != len(remaining):
        return None
    if any((a.kind, a.raw, a.independent) != (b.kind, b.raw, b.independent)
           for a, b in zip(kept, remaining, strict=True)):
        return None
    return result


def _project(
    original: list[SourceBlock], text: str, drop: set[int],
) -> str | None:
    """段回复可能已经省去部分模板。只在能逐块对齐时接受已发生的删除。"""
    proposed = source_blocks(MarkdownDocument(text))
    if proposed is None:
        return None
    remove: set[int] = set()
    j = 0
    for i, old in enumerate(original):
        new = proposed[j] if j < len(proposed) else None
        same = new is not None and (old.kind, old.raw) == (new.kind, new.raw)
        if i in drop:
            if not same:
                continue
            remove.add(j)
        elif new is None or (not same and len(proposed) != len(original)
                             and not change_kind(old, new)):
            return None
        j += 1
    if j != len(proposed):
        return None
    return _without(text, proposed, remove)


def clean_document(
    source: str, proposed: str, pages: Sequence[PageOCR],
) -> Cleanup:
    """先核定清理后的来源，再处理同一位置的段稿。候选无法映射则显式请求回退。"""
    hints = list(_hints(pages))
    if not hints:
        return Cleanup(source, proposed)
    blocks = source_blocks(MarkdownDocument(source))
    if blocks is None or (bodies := _page_ranges(source, blocks, pages)) is None:
        return Cleanup(source, proposed, review=tuple(hints))
    remove, review = _confirm(hints, pages, bodies, blocks)
    drop = {i for item in remove for i in range(item.block, item.block + item.count)}
    if not drop:
        return Cleanup(source, proposed, review=tuple(review))
    original = _without(source, blocks, drop)
    if original is None:
        return Cleanup(source, proposed, review=tuple(hints))
    candidate = (original if proposed == source or proposed == original
                 else _project(blocks, proposed, drop))
    return Cleanup(original, candidate, tuple(remove), tuple(review))
