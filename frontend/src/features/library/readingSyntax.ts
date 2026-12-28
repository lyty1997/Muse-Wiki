/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: Apache-2.0
 */
import type { Element, ElementContent, Root, Text } from "hast";
import type { FootnoteDefinition, FootnoteReference, Parent as MdParent, Text as MdText } from "mdast";
import { markdownLineEnding } from "micromark-util-character";
import { decodeString } from "micromark-util-decode-string";
import { codes } from "micromark-util-symbol";
import type { Construct, State } from "micromark-util-types";
import type { Options } from "react-markdown";
import type remarkParse from "remark-parse";

import type { Material, Preview } from "../../api/library";
import type { ReadingPage } from "../../api/revisions";
import { htmlAtSourceOffsets } from "../task/imageTargets";
import { HTML_TAG } from "../task/protectedRegions";

declare module "mdast" {
  interface FootnoteDefinitionData {
    markerEnd?: NonNullable<FootnoteDefinition["position"]>["end"];
  }
}

declare module "micromark-util-types" {
  interface TokenTypeMap {
    readingNode: "readingNode";
    readingNodeData: "readingNodeData";
  }
}

export type ReadingBlock = Pick<ReadingPage["blocks"][number],
  "anchors" | "span" | "text" | "kind" | "image_nodes" | "hidden_ranges">;
export type PreviewMarkup = Pick<Preview["units"][number], "hidden_ranges" | "image_alts">;
interface ImageNode { end: number; alt: string; asset: Material | undefined }
interface Span { start: number; end: number }

/** 脚注与引用留在各自的原文位置。默认 GFM 页尾重排会丢掉单块中没有调用方的脚注。 */
export const readingHandlers: NonNullable<Options["remarkRehypeOptions"]> = {
  handlers: {
    footnoteDefinition(state, node: FootnoteDefinition): Element {
      const label: Text = { type: "text", value: "[^" + (node.label ?? node.identifier) + "]:" };
      if (node.position) {
        const end = node.data?.markerEnd;
        if (!end) throw new Error("INVALID_REVISION");
        label.position = { start: node.position.start, end };
      }
      const result: Element = {
        type: "element", tagName: "div", properties: {}, children: [label, ...state.all(node)],
      };
      state.patch(node, result);
      return result;
    },
    footnoteReference(state, node: FootnoteReference): Text {
      const result: Text = { type: "text", value: "[^" + (node.label ?? node.identifier) + "]" };
      state.patch(node, result);
      return result;
    },
  },
};

/** 单元的 UTF-8 区间按序投影到本块 UTF-16，始终按原始文本计算。 */
function positions<T extends Span>(text: string, base: number, ranges: T[]): (Span & { node: T })[] {
  if (ranges.length === 0) return [];
  const data = new TextEncoder().encode(text);
  const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  let byte = 0;
  let offset = 0;
  return ranges.map((node) => {
    const left = node.start - base;
    const right = node.end - base;
    if (left < byte || left >= right || right > data.length) throw new Error("INVALID_REVISION");
    const start = offset + decoder.decode(data.subarray(byte, left)).length;
    offset = start + decoder.decode(data.subarray(left, right)).length;
    byte = right;
    return { start, end: offset, node };
  });
}

/** micromark 在分词前消费文首 BOM。所有语法位置使用同一个原点，登记选区时再还原。 */
export function readingSource(
  text: string, block: ReadingBlock | undefined, preview: PreviewMarkup | undefined, assets: readonly Material[],
): { source: string; origin: number; ranges: Span[]; images: Map<number, ImageNode> } {
  const source = text.replace(/^\uFEFF/u, "");
  const origin = text.length - source.length;
  const base = block?.span.start ?? 0;
  const ranges = positions(text, base, (block ?? preview)?.hidden_ranges ?? [])
    .map(({ start, end }) => ({ start: Math.max(0, start - origin), end: end - origin }));
  const images = new Map<number, ImageNode>();
  const targets = new Map(block?.anchors.filter((a) => a.kind === "attachment")
    .map((a) => [a.anchor_id, a]));
  const materials = assets.filter((a) => a.ref.role === "attachment");
  const retained = new Map(materials.map((a) => [a.name, a]));
  const staged = new Map(materials.filter((a) => a.retainable).map((a) => [a.ref.id, a]));
  const nodes: (Span & { alt: string; anchor_id?: string | undefined; asset_id?: string | undefined })[] =
    block?.image_nodes ?? preview?.image_alts ?? [];
  for (const { start, end, node } of positions(text, base, nodes)) {
    const anchor = node.anchor_id ? targets.get(node.anchor_id) : undefined;
    if (node.anchor_id && (!anchor?.detail.name || anchor.span.start > node.start || node.start >= anchor.span.end)) {
      throw new Error("INVALID_REVISION");
    }
    if (!(text.startsWith("![", start) && ["]", ")"].includes(text.charAt(end - 1))) &&
      !/^<img(?=[\s/>])/iu.test(text.slice(start, end))) {
      throw new Error("INVALID_REVISION");
    }
    const asset = anchor?.detail.name ? retained.get(anchor.detail.name)
      : (node.asset_id ? staged.get(node.asset_id) : undefined);
    images.set(start - origin, { end: end - origin, alt: node.alt, asset });
  }
  return { source, origin, ranges, images };
}

type Projection = ReturnType<typeof readingSource>;

function firstOverlap(ranges: Span[], start: number): number {
  let left = 0;
  let right = ranges.length;
  while (left < right) {
    const mid = Math.floor((left + right) / 2);
    if ((ranges[mid]?.end ?? 0) <= start) left = mid + 1;
    else right = mid;
  }
  return left;
}

/** 分行验证容器前缀及解码。只按原文中的边界切分，不能从解码后长度反推位置。 */
function textSlices(node: MdText, source: string, cuts: number[]): MdText[] {
  const pos = node.position;
  const start = pos?.start.offset;
  const end = pos?.end.offset;
  if (!pos || start === undefined || end === undefined) throw new Error("INVALID_REVISION");
  const raw = source.slice(start, end).split(/(\r\n?|\n)/u);
  const pieces: MdText[] = [];
  let offset = start;
  let index = 0;
  let consumed = 0;
  let line = pos.start.line;
  let column = pos.start.column;
  for (const [i, part] of raw.entries()) {
    const decoded = decodeString(part);
    // 实体本身可以解码成换行。只让原文物理换行推进行号，续行最多剥离实际容器前缀。
    let prefix = 0;
    if (i > 0 && i % 2 === 0 && !node.value.startsWith(decoded, consumed)) {
      const indent = /^[ \t>]+/u.exec(decoded)?.[0].length ?? 0;
      const kept = /^[ \t>]+/u.exec(node.value.slice(consumed, consumed + indent))?.[0].length ?? 0;
      prefix = indent - kept;
      if (!/^[ \t>]+$/u.test(part.slice(0, prefix))) throw new Error("INVALID_REVISION");
    }
    const stop = offset + part.length;
    offset += prefix;
    column += prefix;
    let value = "";
    while (offset < stop) {
      while ((cuts[index] ?? Infinity) <= offset) index++;
      const next = Math.min(stop, cuts[index] ?? stop);
      const text = decodeString(source.slice(offset, next));
      value += text;
      const first = { offset, line, column };
      column += next - offset;
      if (i % 2 === 1) { line++; column = 1; }
      pieces.push({ type: "text", value: text, position: { start: first, end: { offset: next, line, column } } });
      offset = next;
    }
    if (value !== decoded.slice(prefix) || !node.value.startsWith(value, consumed)) throw new Error("INVALID_REVISION");
    consumed += value.length;
  }
  if (consumed !== node.value.length) throw new Error("INVALID_REVISION");
  return pieces;
}

/** GFM 的二次链接转换会同时丢弃链接和前后文字的位置。先隔开并清空隐藏片段。 */
function protectText(parent: MdParent, source: string, ranges: Span[]): void {
  for (let i = parent.children.length - 1; i >= 0; i--) {
    const node = parent.children[i];
    if (!node) continue;
    if ("children" in node) protectText(node, source, ranges);
    if (node.type !== "text") continue;
    const start = node.position?.start.offset;
    const end = node.position?.end.offset;
    if (start === undefined || end === undefined) continue;
    const index = firstOverlap(ranges, start);
    const first = ranges[index];
    if (!first || first.start >= end) continue;
    if (first.start <= start && first.end >= end) {
      node.value = "";
      continue;
    }
    const cuts: number[] = [];
    for (let j = index; j < ranges.length; j++) {
      const span = ranges[j];
      if (!span || span.start >= end) break;
      cuts.push(span.start, span.end);
    }
    const pieces = textSlices(node, source, cuts);
    for (const piece of pieces) {
      const at = piece.position?.start.offset;
      if (at !== undefined && (ranges[firstOverlap(ranges, at)]?.start ?? Infinity) <= at) piece.value = "";
    }
    parent.children.splice(i, 1, ...pieces);
  }
}

/** 在 HTML 重建之前按来源裁剪。空注释隔开不连续的文本，防止 parse5 把它们合成一个选区。 */
export function readingVisibility({ source, ranges }: Projection): (tree: Root) => void {
  function visit(parent: Root | Element): void {
    for (let i = parent.children.length - 1; i >= 0; i--) {
      const node = parent.children[i];
      if (!node) continue;
      const pos = node.position;
      const start = pos?.start.offset;
      const end = pos?.end.offset;
      if (!pos || start === undefined || end === undefined) {
        if (node.type === "element") visit(node);
        continue;
      }
      const index = firstOverlap(ranges, start);
      const first = ranges[index];
      if (first && first.start <= start && first.end >= end) {
        parent.children[i] = { type: "comment", value: "", position: pos };
        continue;
      }
      if (node.type === "element") {
        visit(node);
        continue;
      }
      if (node.type !== "raw" && node.type !== "text") continue;
      const raw = source.slice(start, end);
      if (node.type === "raw") node.value = htmlAtSourceOffsets(raw, node.value);
      if (!first || first.start >= end) continue;
      // raw 已对齐容器。普通文字只有与源串逐字相同才可使用原偏移切开。
      if (node.type === "text" ? node.value !== raw : node.value.length !== raw.length) {
        throw new Error("INVALID_REVISION");
      }
      const pieces: ElementContent[] = [];
      let cursor = start;
      for (let j = index; cursor < end; j++) {
        const range = ranges[j];
        const stop = Math.min(range?.start ?? end, end);
        if (cursor < stop) {
          pieces.push({
            ...node, value: node.value.slice(cursor - start, stop - start),
            position: { start: { ...pos.start, offset: cursor }, end: { ...pos.end, offset: stop } },
          });
        }
        if (!range || stop === end) break;
        pieces.push({ type: "comment", value: "" });
        cursor = range.end;
      }
      parent.children.splice(i, 1, ...pieces);
    }
  }
  return visit;
}

/** 在实体、转义和连续文本合并前，按整篇已确认的位置划分行内边界。 */
export function readingSyntax(
  this: ThisParameterType<typeof remarkParse>, { images, ranges, source }: Projection, kind: string,
): void {
  const data = this.data();
  const extensions = data.micromarkExtensions ??= [];
  if (ranges.length > 0) {
    (data.fromMarkdownExtensions ??= []).unshift({
      transforms: [(tree) => { protectText(tree, source, ranges); }],
    });
  }
  // 脚注标号结束于冒号。后续空行和缩进可能已属于另一个块的排除范围。
  (data.fromMarkdownExtensions ??= []).push({
    exit: {
      definitionMarker(token) {
        const node = this.stack.at(-1);
        if (node?.type !== "footnoteDefinition") return;
        const { line, column, offset } = token.end;
        (node.data ??= {}).markerEnd = { line, column, offset };
      },
    },
  });
  // 列表续段脱离容器后可能保留四格缩进。真实代码块和暂存整篇不改规则。
  if (["paragraph", "heading", "footnote", "markdown_table", "html_block", "html_table"].includes(kind)) {
    extensions.push({ disable: { null: ["codeIndented"] } });
  }
  // HTML 允许未加引号的路径含斜杠，micromark 会把它读成正文。只接管隐藏区间
  // 起点的标签，保留续行、容器和结束标签的原语法。绝不从普通文本推断图片。
  const hiddenTags = new Map<number, number>();
  const tag = new RegExp(HTML_TAG.source, "iuy");
  for (const { start, end } of ranges) {
    if (source[start] !== "<") continue;
    tag.lastIndex = start;
    if (tag.test(source) && tag.lastIndex <= end) hiddenTags.set(start, tag.lastIndex);
  }
  if (images.size === 0 && hiddenTags.size === 0) return;
  const projected: Construct = {
    tokenize(effects, ok, nok) {
      const start = this.now().offset;
      const end = hiddenTags.get(start) ?? images.get(start)?.end;
      if (end === undefined) return nok;
      effects.enter("readingNode");
      effects.enter("readingNodeData");
      const consume: State = (code) => {
        const at = this.now().offset;
        if (at === end) {
          effects.exit("readingNodeData");
          effects.exit("readingNode");
          return ok(code);
        }
        if (code === null || at > end) return nok(code);
        // 换行须单独发出，以便 micromark 拼回列表、引用的行前缀。
        if (markdownLineEnding(code)) {
          effects.exit("readingNodeData");
          effects.enter("lineEnding");
          effects.consume(code);
          effects.exit("lineEnding");
          effects.enter("readingNodeData");
          return consume;
        }
        effects.consume(code);
        return consume;
      };
      return consume;
    },
  };
  extensions.push({ text: { [codes.exclamationMark]: projected, [codes.lessThan]: projected } });
  (data.fromMarkdownExtensions ??= []).push({
    enter: {
      readingNode(token) {
        const node = images.get(token.start.offset);
        if (hiddenTags.has(token.start.offset)) this.enter({ type: "html", value: "" }, token);
        else if (node) this.enter({ type: "image", alt: node.alt, url: "" }, token);
        else throw new Error("INVALID_REVISION");
        this.buffer();
      },
    },
    exit: {
      readingNode(token) {
        this.resume();
        this.exit(token);
      },
    },
  });
}
