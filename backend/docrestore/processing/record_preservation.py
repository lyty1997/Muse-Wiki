# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""比较精修前后的正文段落和冲突字段，保留来源次数与顺序。"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import zip_longest
from urllib.parse import unquote

from docrestore.output.html_visibility import Exclusion
from docrestore.output.markdown_refs import (
    DocumentReader, MarkdownDocument, RecordText, html_image_attributes,
    local_image_reference, markdown_lines, page_marker_sections, rendered_inline_text,
)
from docrestore.processing.cleaner import ui_button_lines
from docrestore.processing.table_dedup import HTMLTableRecords

_FIELD = re.compile(r"^\s*([^:：|<>]{1,32})\s*[:：]\s*(\S.{0,200})\s*$")
# 连在读数之后的量纲也占据原记录的位置，不能用另一个段落的同值掩盖变更。
_READING = re.compile(
    r"(?<![\d.])[+−-]?(?:\d+(?:[.,]\d+)?|\.\d+)[ \t]*"
    r"(?:[^\W\d_]|[°℃℉%‰])[\w/°℃℉%‰·⁻^-]*"
)
_Section = tuple[str, int] | None
_Asset = tuple[_Section, str, str]
_GRID = frozenset({"table", "tr", "td", "th"})


_Run = tuple[tuple[Exclusion, ...], str]
_Identity = tuple[bool, tuple[_Run, ...]]


@dataclass(frozen=True, slots=True)
class _Paragraph:
    line: int
    lines: str
    runs: tuple[_Run, ...]
    formula: bool = False

    @property
    def visible(self) -> str:
        text = " ".join(self.lines.split())
        if field := _FIELD.fullmatch(text):
            return f"{field[1].strip().casefold()}: {field[2].strip()}"
        return text

    @property
    def identity(self) -> _Identity:
        # 普通精修允许规范化字段名和冒号。代码或隐藏片段仍须占原来的位置。
        if not self.formula and len(self.runs) == 1 and not self.runs[0][0]:
            return False, (((), self.visible),)
        return self.formula, self.runs

    @property
    def excluded(self) -> tuple[_Run, ...]:
        return tuple(run for run in self.runs if run[0])


class _ParagraphText(RecordText):
    """只对段落保留各段文字的原有资格。整篇解析，不能在换行处重置状态。"""

    def __init__(self) -> None:
        super().__init__()
        self.runs: list[tuple[tuple[Exclusion, ...], list[str]]] = []

    def hidden_tag(self, tag: str, attributes: dict[str, str | None]) -> bool:
        # 精修不能用代码、折叠或未核实的样式替代普通正文。
        return (
            super().hidden_tag(tag, attributes) or tag in {"code", "details"}
            or "style" in attributes or "class" in attributes
        )

    def _text(self, data: str) -> None:
        if self.in_table_record:
            return
        context = self.exclusions()
        # 同一打开事件的多次回调才能合并。相邻同属性标签是两次出现。
        if not self.runs or any(
            left is not right for left, right in zip_longest(self.runs[-1][0], context)
        ):
            self.runs.append((context, []))
        self.runs[-1][1].append(data)

    def paragraph(self, line: int) -> _Paragraph:
        parts = [(context, "".join(values)) for context, values in self.runs]
        # 保留可见文字中的实际换行。不能把上一行隐藏的字段值拿来补下一行。
        lines = "".join(data for context, data in parts if not context)
        runs: list[_Run] = []
        for index, (context, data) in enumerate(parts):
            if not context:
                # 只去整段两端的空白。排除片段两侧的空白仍能分隔数字。
                data = re.sub(r"\s+", " ", data)
                if not index:
                    data = data.lstrip()
                if index == len(parts) - 1:
                    data = data.rstrip()
            if data:
                runs.append((context, data))
        return _Paragraph(line, lines, tuple(runs))


def _paragraphs(document: MarkdownDocument) -> list[_Paragraph]:
    """读取真实段落和展示公式，标题、表格和代码块不能冒充正文。"""
    tokens = document.blocks
    result: list[_Paragraph] = []
    parser = _ParagraphText()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        parser.feed(document.render(token))
        if token.type == "math_flow" and token.map and not parser.in_table_record:
            # 完整公式算一条记录。内部图片或标题写法不能再作为独立证据。
            raw = f"$$\n{token.content}$$"
            context = parser.exclusions()
            result.append(_Paragraph(
                token.map[0], "" if context else raw, ((context, raw),), formula=True,
            ))
        elif (token.type == "paragraph_open" and index + 1 < len(tokens)
              and tokens[index + 1].type == "inline"):
            index += 1
            parser.runs.clear()
            parser.feed(document.render(tokens[index]))
            item = parser.paragraph((tokens[index].map or [0])[0])
            if item.runs:
                result.append(item)
        index += 1
    parser.close()
    return result


def preserves_prose_paragraphs(
    source: str, output: str, *, read: DocumentReader = MarkdownDocument,
) -> bool:
    """每个来源段落须由原所属标题下的不同输出段落按序承接。"""
    if source == output:
        return True
    original, proposed = read(source), read(output)
    source_lines, source_titles = _sections(original, h2_only=False)
    titles = {title for title, _ in source_titles}
    lines, sections = _sections(proposed, h2_only=False, titles=titles)
    remaining = iter(_paragraphs(proposed))
    for record in _paragraphs(original):
        pos = bisect_right(source_lines, record.line) - 1
        section = source_titles[pos] if pos >= 0 else None
        for candidate in remaining:
            index = bisect_right(lines, candidate.line) - 1
            actual = sections[index] if index >= 0 else None
            if (section == actual and candidate.formula == record.formula
                    and candidate.runs == record.runs):
                break
        else:
            return False
    return True


def _sections(
    document: MarkdownDocument, *, h2_only: bool, titles: set[str] | None = None,
) -> tuple[list[int], list[tuple[str, int]]]:
    """同名标题按出现次序区分，只接受可见标题作为位置依据。"""
    counts: Counter[str] = Counter()
    lines: list[int] = []
    sections: list[tuple[str, int]] = []
    for line, level, title in document.visible_headings():
        if h2_only and level != 2:
            continue
        if titles is not None and title not in titles:
            continue
        counts[title] += 1
        lines.append(line)
        sections.append((title, counts[title]))
    return lines, sections


class _ReadingOrder(RecordText):
    """在一次渲染中读取标题、段落、表和插图，保留同一行和表内的先后关系。"""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[_Asset] = []
        self.titles: Counter[str] = Counter()
        self.section: _Section = None
        self.table: HTMLTableRecords | None = None

    def opened(self, tag: str, attrs: list[tuple[str, str | None]], /) -> None:
        super().opened(tag, attrs)
        if tag == "table" and self.table is None and not self.hidden:
            self.table = HTMLTableRecords()
        # 直接复用外层已经配对的开闭事件。隐藏内容不参与比较，行格仍须占位。
        if self.table is not None and (not self.hidden or tag in _GRID):
            self.table.opened(tag, attrs)
        if tag == "img" and not self.hidden and self.table is None:
            attributes = html_image_attributes(attrs)
            src = attributes.get("src") or ""
            if local_image_reference(src, include_ocr=True):
                self.records.append((self.section, "image", unquote(src)))

    def closing(self, tag: str, _explicit: bool, /) -> None:
        if self.table is not None:
            if self.hidden and tag not in _GRID:
                return
            self.table.closing(tag, _explicit)
            if self.table.depth == 0:
                # 图和行格必须由同一张表承接，不能跨表分别匹配。
                self.records.append((self.section, "table", self.table.signature()))
                self.table = None
        # 只在接收文字时排除隐藏内容。段尾进入活动格式时，前缀仍属于本段。
        elif tag in self.headings and (title := self.text()):
            self.titles[title] += 1
            self.section = title, self.titles[title]
        elif tag == "p" and (paragraph := self.text()):
            self.records.append((self.section, "paragraph", paragraph))

    def handle_data(self, data: str) -> None:
        super().handle_data(data)
        if self.table is not None and not self.hidden:
            self.table.handle_data(data)

    @classmethod
    def read(cls, document: MarkdownDocument) -> list[_Asset]:
        parser = cls()
        for checked, html in document.records():
            if checked is None or parser.hidden:
                parser.feed(html)
            elif parser.table is not None:
                parser.table.feed_task(parser, checked, html)
            else:
                section = parser.section
                # 两端界定首段内的图位，文字和状态不能与相邻普通项交换。
                kind = "checked" if checked else "unchecked"
                parser.records.append((section, kind, ""))
                parser.parts.clear()
                parser.feed(html)
                parser.records.append((section, "/task", parser.text()))
        parser.close()
        # 截断的识别稿也要提交整张表，包括末格及其图片。
        while parser.is_open("table"):
            parser.handle_endtag("table")
        parser.finish_optional()
        return parser.records


def preserves_tables_and_images(
    source: str, output: str, *, read: DocumentReader = MarkdownDocument,
) -> bool:
    """表、插图及任务首段在原来的标题下按序出现，同形记录分次匹配。"""
    if source == output:
        return True
    has_task = any(MarkdownDocument.may_have_task(text) for text in (source, output))
    if (not has_task and "|" not in source and "images/" not in source
            and "<table" not in source.lower()):
        return True
    records = _ReadingOrder.read(read(source))
    if not has_task and not any(kind != "paragraph" for _, kind, _ in records):
        return True
    proposed = _ReadingOrder.read(read(output))
    if has_task:
        states = {"checked", "unchecked", "/task"}
        if ([r for r in records if r[1] in states]
                != [r for r in proposed if r[1] in states]):
            return False
    anchors = {r for r in proposed if r[1] == "paragraph"}
    remaining = iter(proposed)
    return all(r in remaining for r in records if r[1] != "paragraph" or r in anchors)


_Paragraphs = dict[_Section, list[_Paragraph]]


def _section_paragraphs(
    document: MarkdownDocument, *, titles: set[str] | None = None,
) -> _Paragraphs:
    headings, sections = _sections(document, h2_only=titles is None, titles=titles)
    paragraphs: _Paragraphs = {section: [] for section in sections}
    paragraphs[None] = []
    for paragraph in _paragraphs(document):
        section_index = bisect_right(headings, paragraph.line) - 1
        section = sections[section_index] if section_index >= 0 else None
        paragraphs[section].append(paragraph)
    return paragraphs


def _field_lines(visible: str) -> list[str]:
    """同一段落中，独占一行的字段标签可与下一行的值配对。"""
    lines = [" ".join(line.split()) for line in markdown_lines(visible)]
    return [
        f"{line} {lines[index + 1]}"
        if line.endswith((":", "：")) and index + 1 < len(lines)
        and not _FIELD.fullmatch(lines[index + 1]) else line
        for index, line in enumerate(lines)
    ]


def _record_fields(paragraphs: _Paragraphs) -> list[tuple[_Section, str, str]]:
    fields: list[tuple[_Section, str, str]] = []
    for section, blocks in paragraphs.items():
        for line in (value for p in blocks if not p.formula
                     and (":" in p.lines or "：" in p.lines)
                     for value in _field_lines(p.lines)):
            match = _FIELD.fullmatch(line)
            if match is None:
                continue
            key = " ".join(match.group(1).split()).casefold()
            value = match.group(2).strip()
            if any(char.isalpha() for char in key) and not value.startswith("//"):
                fields.append((section, key, value))
    return fields


def _keeps_different_rows(
    source: _Paragraphs, output: _Paragraphs, sections: list[tuple[str, int]],
) -> bool:
    """只有尾段能区分记录时保留其值；已各自定位的记录允许改写附加说明。"""
    remaining = [(p.identity for p in output.get(key, [])) for key in sections]
    identified = False
    for row in zip_longest(*(source[key] for key in sections)):
        values = {p.identity if p is not None else None for p in row}
        if len(values) == 1 or (identified and None in values):
            continue
        for paragraph, candidates in zip(row, remaining, strict=True):
            if paragraph is not None and paragraph.identity not in candidates:
                return False
        identified = identified or (None not in values and len(values) == len(sections))
    return True


def _keeps_paragraph_order(source: list[_Paragraph], output: list[_Paragraph]) -> bool:
    """可见差异必须仍在正文。排除片段只能承接来源中已有的相应记录。"""
    visible = Counter(v for p in source if (v := p.visible))
    proposed = Counter(v for p in output if (v := p.visible))
    if proposed.total() < visible.total() or len(proposed) < len(visible):
        return False
    records = {p.identity for p in output}
    if len(records) < len({p.identity for p in source}):
        return False
    # 普通说明允许精修，仍完整出现的正文可以定位原段。相同前缀有一处改写时，
    # 用原记录及代码等排除片段定位。各项条件必须在同一输出段同时成立。
    anchors = {v for v, count in visible.items() if proposed[v] >= count}
    remaining = iter(output)
    for p in source:
        value, excluded, identity = p.visible, p.excluded, p.identity
        for candidate in remaining:
            other = candidate.visible
            if value and (not other or value in anchors and value != other):
                continue
            if excluded and excluded != candidate.excluded:
                continue
            if _READING.findall(p.lines) != _READING.findall(candidate.lines):
                continue
            if identity in records and identity != candidate.identity:
                continue
            break
        else:
            return False
    return True


def _preserves_repeated_sections(source: _Paragraphs, output: _Paragraphs) -> bool:
    """对照同名 H2 的对应段落；差异值可跨行或没有字段标签。"""
    groups: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for section in source:
        if section is not None:
            groups[section[0]].append(section)
    return all(_keeps_different_rows(source, output, group)
               for group in groups.values() if len(group) > 1)


def preserves_distinct_record_fields(
    source: str, output: str, *, read: DocumentReader = MarkdownDocument,
) -> bool:
    """同名异值字段须在原 H2 和顺序中保留；普通正文仍可精修。"""
    if source == output:
        return True
    original = _section_paragraphs(read(source))
    proposed = _section_paragraphs(
        read(output), titles={s[0] for s in original if s is not None},
    )
    if any(section not in proposed
           or not _keeps_paragraph_order(blocks, proposed[section])
           for section, blocks in original.items()):
        return False
    if not _preserves_repeated_sections(original, proposed):
        return False
    source_fields = _record_fields(original)
    values: dict[str, set[str]] = defaultdict(set)
    for _, key, value in source_fields:
        values[key].add(value)
    conflicting = {key for key, seen in values.items() if len(seen) > 1}
    if not conflicting:
        return True
    by_section: dict[_Section, list[tuple[str, str]]] = defaultdict(list)
    for section, key, value in _record_fields(proposed):
        by_section[section].append((key, value))
    remaining = {section: iter(fields) for section, fields in by_section.items()}
    for section, key, value in source_fields:
        if key not in conflicting:
            continue
        candidates = remaining.get(section)
        if candidates is None or not any(pair == (key, value) for pair in candidates):
            return False
    return True


def _line_pages(parts: list[str], known: dict[str, str]) -> dict[str, set[int]]:
    """保留同形行的全部来源位置。行内加粗、链接等格式变化也能核对可见内容。"""
    positions: dict[str, set[int]] = defaultdict(set)
    for index, part in enumerate(parts):
        for raw in markdown_lines(part):
            line = raw.strip()
            if not any(c.isalnum() for c in line):
                continue
            if any(mark in line for mark in "*_~`[<&\\"):
                value = known[line] if line in known else rendered_inline_text(line)
                line = value or line
            positions[" ".join(line.split())].add(index)
    return positions


def preserves_page_positions(
    source: str, output: str, *, read: DocumentReader = MarkdownDocument,
) -> bool:
    """核对完整页标序列和能在两份稿件中对照的正文行，允许同页内编辑。"""
    if source == output:
        return True
    names, original = page_marker_sections(source)
    proposed, revised = page_marker_sections(output)
    if names != proposed:
        return False
    if not names:
        return True
    def lines(text: str, parts: list[str]) -> dict[str, set[int]]:
        known = {} if read is MarkdownDocument else dict(read(text).independent_lines())
        return _line_pages(parts, known)

    before = lines(source, original)
    return all(
        text not in before or pages <= before[text]
        for text, pages in lines(output, revised).items()
    )


def preserves_ui_examples(source: str, output: str) -> bool:
    """保留结构内复制按钮示例的次数和顺序，独立的同名按钮不能顶替示例。"""
    if source == output or "复制代码" not in source:
        return True
    remaining = (
        m[0].strip() for _, m, protected in ui_button_lines(output) if protected
    )
    return all(
        m[0].strip() in remaining
        for _, m, protected in ui_button_lines(source) if protected
    )


def preserves_plain_records(
    source: str, output: str, *, read: DocumentReader = MarkdownDocument,
) -> bool:
    """普通精修保留来源表格及冲突记录，允许改写其他说明。"""
    return (
        preserves_page_positions(source, output, read=read)
        and preserves_ui_examples(source, output)
        and preserves_tables_and_images(source, output, read=read)
        and preserves_distinct_record_fields(source, output, read=read)
    )
