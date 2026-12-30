// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

/** 独立解析对照。仅消费合成用例，不导入阅读器或后端的规则。 */
import { createInterface } from "node:readline";

import type { Nodes } from "hast";
import { parseFragment, serialize } from "parse5";
import rehypeRaw from "rehype-raw";
import remarkGfm from "remark-gfm";
import remarkParse from "remark-parse";
import remarkRehype from "remark-rehype";
import { unified } from "unified";
import { z } from "zod";

const parser = unified().use(remarkParse).use(remarkGfm)
  .use(remarkRehype, { allowDangerousHtml: true }).use(rehypeRaw).freeze();

interface Expected {
  text: string;
  links: string[];
  images: { visible: boolean; path: string; alt: string }[];
  cells: string[];
  html: string;
  ranges: [number, number][];
}

function inspect(source: string, fragment?: string): Expected {
  const result: Expected = { text: "", links: [], images: [], cells: [], html: "", ranges: [] };
  // 只用树核对可见内容。rehype-raw 合并文本后的位置不能作原文偏移。
  function visit(node: Nodes, hidden: boolean): void {
    if (node.type === "text" && !hidden) result.text += node.value;
    if (node.type !== "root" && node.type !== "element") return;
    const cell = node.type === "element" && (node.tagName === "td" || node.tagName === "th");
    const start = result.text.length;
    if (node.type === "element") {
      const { hidden: excluded, src, alt } = node.properties;
      hidden ||= excluded === true;
      // 原生容器没有 href。为网址样本单独记录 GFM 生成的链接文字，含隐藏子树。
      if (node.tagName === "a" && typeof node.properties.href === "string") {
        result.links.push(node.children.map((child) => child.type === "text" ? child.value : "").join(""));
      }
      if (node.tagName === "img") {
        result.images.push({
          visible: !hidden,
          path: z.string().parse(src),
          alt: z.string().parse(alt ?? ""),
        });
      }
    }
    for (const child of node.children) visit(child, hidden);
    if (cell) result.cells.push(result.text.slice(start).trim());
  }
  visit(parser.runSync(parser.parse(source)), false);
  if (fragment !== undefined) {
    // 纯 HTML 片段的物理位置能直接对照原始前缀字节。省略结束标签由 parse5 决定。
    const tree = parseFragment(fragment, { sourceCodeLocationInfo: true });
    const bytes = (offset: number): number => Buffer.byteLength(fragment.slice(0, offset));
    function collect(node: (typeof tree.childNodes)[number]): void {
      if ("attrs" in node && node.attrs.some((a) => a.name === "hidden")) {
        const span = node.sourceCodeLocation;
        if (!span) throw new Error("隐藏标签缺少原文位置");
        result.ranges.push([bytes(span.startOffset), bytes(span.endOffset)]);
      } else if ("childNodes" in node) {
        for (const child of node.childNodes) collect(child);
      }
    }
    for (const child of tree.childNodes) collect(child);
    result.html = serialize(tree);
  }
  return result;
}

const request = z.strictObject({ source: z.string(), fragment: z.string().optional() });
for await (const line of createInterface({ input: process.stdin })) {
  const { source, fragment } = request.parse(JSON.parse(line));
  process.stdout.write(JSON.stringify(inspect(source, fragment)) + "\n");
}
