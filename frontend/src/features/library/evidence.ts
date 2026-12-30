/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: AGPL-3.0-or-later
 */

import type { Element, Root } from "hast";
import { asciiPunctuation } from "micromark-util-character";

/** 语法位置为 UTF-16，展示可发生实体解码。仅在已净化的树上登记位置。 */
export function registerOffsets(origin: number): (tree: Root) => void {
  function visit(parent: Root | Element): void {
    for (const [i, node] of parent.children.entries()) {
      if (node.type === "text") {
        const start = node.position?.start.offset;
        const end = node.position?.end.offset;
        if (start === undefined || end === undefined || !node.value) continue;
        parent.children[i] = {
          type: "element", tagName: "span",
          properties: { dataFrom: start + origin, dataTo: end + origin }, children: [node],
        };
      } else if (node.type === "element") {
        // 外链、媒体候选及用户提供的类名不得改变工作台或触发资源请求。
        const props = node.properties;
        delete props["srcSet"];
        delete props["href"];
        delete props["id"];
        if (node.tagName === "img") continue;
        if (!node.position && node.tagName === "span") continue;
        delete props["className"];
        visit(node);
      }
    }
  }
  return visit;
}

export interface EvidenceBlock {
  readonly id: string;
  readonly text: string;
  readonly start: number;
  readonly end: number;
  readonly unit: string;
  readonly hidden?: readonly { start: number; end: number }[] | undefined;
  readonly images?: readonly { start: number; end: number }[] | undefined;
}

export interface Hit {
  readonly id: string;
  readonly start: number;
  readonly end: number;
  readonly quote: string;
  readonly unit: string;
  readonly approximate: boolean;
}

function encoded(text: string): number {
  return new TextEncoder().encode(text).length;
}

function boundary(text: string, position: number): boolean {
  return position === 0 || position === text.length ||
    new Intl.Segmenter().segment(text).containing(position)?.index === position;
}

/** 只在同一语法节点、同一行上对齐。续行容器前缀可能已剥离或等长填空，CRLF 可能变为 LF。 */
function lineOffset(original: string, rendered: string, offset: number): number | undefined {
  const raw = original.split(/(\r\n?|\n)/u);
  const view = rendered.split(/(\r\n?|\n)/u);
  if (raw.length < 3 || raw.length !== view.length) return;
  let at = 0;
  let shown = 0;
  for (const [i, line] of view.entries()) {
    const source = raw[i];
    if (source === undefined) return;
    if (i % 2 === 0 && shown <= offset && offset <= shown + line.length) {
      const body = source.endsWith(line) ? line : line.replace(/^[ \t]+/u, "");
      if (!source.endsWith(body) || offset - shown < line.length - body.length) return;
      return at + source.length - line.length + offset - shown;
    }
    at += source.length;
    shown += line.length;
  }
  return;
}

/** 仅当整个文本节点能逐字符验证为 CommonMark 标点转义时，才接受内部端点。 */
function escapeOffset(original: string, rendered: string, offset: number): number | undefined {
  if (!original.includes("\\")) return;
  let raw = 0;
  let shown = 0;
  let result = offset === 0 ? 0 : undefined;
  for (const ch of rendered) {
    if (original[raw] === "\\" && asciiPunctuation(original.codePointAt(raw + 1) ?? 0)) raw++;
    if (!original.startsWith(ch, raw)) return;
    raw += ch.length;
    shown += ch.length;
    if (offset === shown) result = raw;
  }
  return raw === original.length ? result : undefined;
}

function point(
  block: EvidenceBlock, node: Node, offset: number, end: boolean,
): number | undefined {
  if (!(node instanceof Text)) return;
  const wrapper = node.parentElement;
  if (!(wrapper instanceof HTMLElement)) return;
  const from = Number(wrapper.dataset["from"]);
  const to = Number(wrapper.dataset["to"]);
  if (!Number.isSafeInteger(from) || !Number.isSafeInteger(to) ||
    from < 0 || from > to || to > block.text.length) return;
  const original = block.text.slice(from, to);
  let position = from + offset;
  if (original !== node.data) {
    const mapped = lineOffset(original, node.data, offset) ?? escapeOffset(original, node.data, offset);
    if (mapped !== undefined) position = from + mapped;
    // 未能逐字符核实的实体等仅采信完整语法节点的端点。
    else if (offset === (end ? node.length : 0)) position = end ? to : from;
    else return;
  }
  return boundary(block.text, position) ? position : undefined;
}

function interval(range: Range, element: HTMLElement, block: EvidenceBlock): Hit {
  const src = block.text;
  const from = element.contains(range.startContainer)
    ? point(block, range.startContainer, range.startOffset, false) : 0;
  const to = element.contains(range.endContainer)
    ? point(block, range.endContainer, range.endOffset, true) : src.length;
  const reordered = [...element.querySelectorAll(".katex, img, [data-footnotes], [colspan], [rowspan], .lib-placeholder")]
    .some((item) => range.intersectsNode(item));
  if (reordered || from === undefined || to === undefined || to <= from ||
    encoded(src) !== block.end - block.start) {
    return { id: block.id, unit: block.unit, start: block.start, end: block.end, quote: src, approximate: true };
  }
  return { id: block.id, unit: block.unit, start: block.start + encoded(src.slice(0, from)),
    end: block.start + encoded(src.slice(0, to)), quote: src.slice(from, to), approximate: false };
}

/** 跨不可见区间的选区分段回读。即使需要整块核对，也不把隐藏正文带回普通展示。 */
function visibleHits(hit: Hit, block: EvidenceBlock): Hit[] {
  // 图片的原始 alt 可能带有展示时已排除的注释。核对整块也只能摘录正文。
  const ranges = [...(block.hidden ?? []), ...(block.images ?? [])];
  if (ranges.length === 0) return [hit];
  const bytes = new TextEncoder().encode(block.text);
  const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  const result: Hit[] = [];
  let start = hit.start;
  const emit = (end: number): void => {
    if (end <= start) return;
    const quote = decoder.decode(bytes.subarray(start - block.start, end - block.start));
    result.push({ ...hit, start, end, quote });
  };
  for (const span of ranges.toSorted((a, b) => a.start - b.start)) {
    if (span.start >= hit.end) break;
    emit(span.start);
    start = Math.max(start, span.end);
  }
  emit(hit.end);
  return result;
}

/** 只认本阅读上下文的 DOM 和块序，不以展示文本搜索相同内容。 */
export function selectionRanges(root: HTMLElement, range: Range, blocks: EvidenceBlock[]): Hit[] {
  if (range.collapsed || !root.contains(range.commonAncestorContainer)) return [];
  const rendered = [...root.querySelectorAll<HTMLElement>("[data-evidence]")];
  if (!rendered.some((el) => el.contains(range.startContainer)) ||
      !rendered.some((el) => el.contains(range.endContainer))) return [];
  const byId = new Map(blocks.map((item) => [item.id, item]));
  return rendered.flatMap((el) => {
    const block = byId.get(el.dataset["evidence"] ?? "");
    if (!block || !range.intersectsNode(el) || !el.hasChildNodes()) return [];
    return visibleHits(interval(range, el, block), block);
  });
}
