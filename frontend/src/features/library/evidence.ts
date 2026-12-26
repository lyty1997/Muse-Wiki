/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: Apache-2.0
 */

import type { Element, Root } from "hast";

/** 语法位置为 UTF-16，展示可发生实体解码。仅在已净化的树上登记位置。 */
export function registerOffsets(): (tree: Root) => void {
  return annotate;
}

function annotate(tree: Root): void {
    function visit(parent: Root | Element): void {
      for (const [i, node] of parent.children.entries()) {
        if (node.type === "text") {
          const start = node.position?.start.offset;
          const end = node.position?.end.offset;
          if (start === undefined || end === undefined || !node.value) continue;
          parent.children[i] = {
            type: "element", tagName: "span", properties: { dataFrom: start, dataTo: end }, children: [node],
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
    visit(tree);
}

export interface EvidenceBlock {
  readonly id: string;
  readonly text: string;
  readonly start: number;
  readonly end: number;
  readonly unit: string;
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
    // 转义、实体、CRLF 等仅采信完整语法节点的端点。
    if (offset !== (end ? node.length : 0)) return;
    position = end ? to : from;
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
    return { ...block, quote: src, approximate: true };
  }
  return { id: block.id, unit: block.unit, start: block.start + encoded(src.slice(0, from)),
    end: block.start + encoded(src.slice(0, to)), quote: src.slice(from, to), approximate: false };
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
    return block && range.intersectsNode(el) ? [interval(range, el, block)] : [];
  });
}
