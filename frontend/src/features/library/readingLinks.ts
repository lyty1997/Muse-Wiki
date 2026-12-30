/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: AGPL-3.0-or-later
 */
import type { Link, Parent, Root, Text } from "mdast";
import { decodeString } from "micromark-util-decode-string";
import type { Token } from "micromark-util-types";

interface Part { node: Text | Link; text: Text }
type Point = NonNullable<Text["position"]>["start"];
interface Unit { end: number; value: string }
export type Origins = ReadonlyMap<number, Unit>;

/** 在当前编译树上登记原文与正文不等宽的事件。字面反斜杠不能与后续空白合成转义。 */
export function textSyntax(source: string) {
  const origins = new WeakMap<object, Map<number, Unit>>();
  const references = new WeakMap<object, number>();
  function record(this: { stack: object[] }, token: Token) {
    const tree = this.stack[0];
    if (!tree) throw new Error("INVALID_REVISION");
    let start = token.start.offset;
    const end = token.end.offset;
    // 实体的首尾标记由同一分词器配对。保留现有编译器对实体值的处理。
    if (token.type === "characterReferenceMarker") {
      if (source[start] === "&") { references.set(tree, start); return; }
      const left = references.get(tree);
      if (left === undefined || source[start] !== ";") throw new Error("INVALID_REVISION");
      references.delete(tree);
      start = left;
    }
    const units = origins.get(tree) ?? new Map<number, Unit>();
    const decoded = token.type === "characterEscape" || token.type === "characterReferenceMarker";
    if (end > (units.get(start)?.end ?? start)) {
      units.set(start, { end, value: decoded ? decodeString(source.slice(start, end)) : "" });
    }
    origins.set(tree, units);
  }
  return {
    origins,
    enter: {
      lineSuffix: record, linePrefix: record, blockQuotePrefix: record,
      listItemIndent: record, gfmFootnoteDefinitionIndent: record,
      characterReferenceMarker: record,
    },
    exit: { characterEscape: record },
  };
}

/** 同一份原文可以按原始端点裁剪，也可以按解码后的节点边界回映。两者都须验证整段。 */
export function textSlices(
  source: string, original: Text, origins: Origins, cuts: { raw: number[] } | { decoded: number[] },
): Text[] | undefined {
  const start = original.position?.start;
  const end = original.position?.end.offset;
  if (start?.offset === undefined || end === undefined) return;
  const result: Text[] = [];
  let from: Point | undefined;
  let to = start;
  let column = start.column;
  let line = start.line;
  let at = start.offset;
  let index = 0;
  let emitted = 0;
  let shown = 0;
  function flush() {
    if (!from) return;
    result.push({ type: "text", value: original.value.slice(emitted, shown), position: { start: from, end: to } });
    emitted = shown;
    from = undefined;
  }

  // 只有物理换行改变行号。实体、转义和省略的前后缀均按实际原文宽度推进。
  while (at < end) {
    const special = origins.get(at);
    const newline = source[at] === "\r" || source[at] === "\n";
    const pair = source.startsWith("\r\n", at) || (source.codePointAt(at) ?? 0) > 0xFF_FF;
    const next = special?.end ?? at + (pair ? 2 : 1);
    if (next > end) return;
    const value = special?.value ?? source.slice(at, next);
    if ("raw" in cuts) {
      while ((cuts.raw[index] ?? Infinity) <= at) { flush(); index++; }
      if (value && (cuts.raw[index] ?? Infinity) < next) return;
      if (!value || newline) flush();
    }
    if (!original.value.startsWith(value, shown)) return;
    if (value) from ??= { offset: at, line, column };
    shown += value.length;
    if (newline) { line++; column = 1; }
    else column += next - at;
    at = next;
    if (!value) continue;
    to = { offset: next, line, column };
    if ("decoded" in cuts) {
      const boundary = cuts.decoded[index] ?? Infinity;
      if (shown > boundary) return;
      if (shown === boundary) { flush(); index++; }
    } else if (newline) flush();
  }
  flush();
  if (shown === original.value.length) return result;
}

/** GFM 转换只替换普通文字。依父节点与同级顺序验证整段，重复文字不能借用别处的位置。 */
function restore(source: string, parent: Parent, before: Parent["children"], origins: Origins): void {
  let index = 0;
  for (const original of before) {
    if (parent.children[index] === original) { index++; continue; }
    if (original.type !== "text") return;
    const parts: Part[] = [];
    const decoded: number[] = [];
    let seen = 0;
    while (seen < original.value.length) {
      const node = parent.children[index++];
      if (!node || node.position || (node.type !== "link" && node.type !== "text")) return;
      const text = node.type === "link" && node.children.length === 1 ? node.children[0] : node;
      if (text?.type !== "text" || !original.value.startsWith(text.value, seen)) return;
      parts.push({ node, text });
      seen += text.value.length;
      decoded.push(seen);
    }
    const slices = textSlices(source, original, origins, { decoded });
    // 不能逐段证明时保留无位置的节点，选区按原有契约标为近似。
    if (slices?.length === parts.length) {
      for (const [i, { node, text }] of parts.entries()) node.position = text.position = slices[i]?.position;
    }
  }
}

/** 在 mdast 转换两侧登记节点身份。每棵树独立，链接身份始终由 GFM 决定。 */
export function readingLinks(source: string, origins: WeakMap<object, Map<number, Unit>>): {
  before: (tree: Root) => void;
  after: (tree: Root) => void;
} {
  const snapshots = new WeakMap<Root, Map<Parent, Parent["children"]>>();
  return {
    before(tree) {
      const parents = new Map<Parent, Parent["children"]>();
      function visit(parent: Parent): void {
        for (const node of parent.children) {
          if ("children" in node) visit(node);
          if (node.type === "text" && /@|www\.|:\/\//iu.test(node.value) && !parents.has(parent)) {
            parents.set(parent, [...parent.children]);
          }
        }
      }
      visit(tree);
      snapshots.set(tree, parents);
    },
    after(tree) {
      const units = origins.get(tree) ?? new Map<number, Unit>();
      for (const [parent, children] of snapshots.get(tree) ?? []) restore(source, parent, children, units);
      origins.delete(tree);
      snapshots.delete(tree);
    },
  };
}
