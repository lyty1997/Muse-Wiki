/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: Apache-2.0
 */

import { cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { Material } from "../../src/api/library";
import { Reader } from "../../src/features/library/Reader";
import { selectionRanges, type EvidenceBlock } from "../../src/features/library/evidence";
import { parseRoute, readingPath } from "../../src/features/library/readingRoute";
import { LanguageProvider } from "../../src/i18n";

const id = "1".repeat(32);
const context = { source_id: "a".repeat(32), revision_id: "b".repeat(32) };
const encoder = new TextEncoder();
const length = (text: string): number => encoder.encode(text).length;

function block(text: string, index = 0): EvidenceBlock {
  const start = 123 + index * 100;
  return { text, id: String(index), unit: id, start, end: start + length(text) };
}

function show(blocks: EvidenceBlock[], assets: Material[] = []): HTMLElement {
  const { container } = render(<LanguageProvider>{blocks.map((item) => (
    <Reader key={item.id} plain={false} context={context} assets={assets}
      text={item.text} evidence={item.id} />
  ))}</LanguageProvider>);
  return container;
}

function textOf(parent: HTMLElement, selector: string): Text {
  const element = parent.querySelector(selector);
  if (!element) throw new Error(selector);
  const text = document.createTreeWalker(element, NodeFilter.SHOW_TEXT).nextNode();
  if (!(text instanceof Text)) throw new TypeError(selector);
  return text;
}

function select(node: Text, start = 0, end = node.length): Range {
  const range = document.createRange();
  range.setStart(node, start);
  range.setEnd(node, end);
  return range;
}

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("固定版链接完整校验库、来源、修订与块，残缺链接不回退到首项", () => {
  const target = { ...context, block: "e".repeat(32) };
  const path = readingPath(id, target);
  if (!path) throw new Error("path");
  const location = new URL(path, "https://example.invalid");
  expect(parseRoute(id, location)).toEqual(target);
  expect(parseRoute(target.block, location)).toBe("invalid");
  location.hash = location.hash.slice(0, -1);
  expect(parseRoute(id, location)).toBe("invalid");
  location.hash = "";
  expect(parseRoute(id, location)).toEqual(context);
});

it("重复段落和重复词的选区按语法位置回读，字素拆分时只能核对整块", () => {
  const marked = "e\u0301与👩‍💻";
  const text = marked + " **" + marked + "**";
  const blocks = [block(text), block(text, 1)];
  const root = show(blocks);
  const node = textOf(root, "[data-evidence='1'] strong");
  const start = 223 + length(marked + " **");
  expect(selectionRanges(root, select(node), blocks)).toEqual([
    { id: "1", start, end: start + length(marked), unit: id, quote: marked, approximate: false },
  ]);
  for (const offset of [1, 4, 5]) {
    expect(selectionRanges(root, select(node, offset), blocks)[0]).toMatchObject({
      approximate: true, quote: text,
    });
  }
});

it("跨块选区按文档顺序分别保留两处原文字节", () => {
  const blocks = [block("甲乙"), block("丙丁", 1)];
  const root = show(blocks);
  const range = select(textOf(root, "[data-evidence='0']"), 1);
  range.setEnd(textOf(root, "[data-evidence='1']"), 1);
  expect(selectionRanges(root, range, blocks).map(({ start, end }) => [start, end])).toEqual([
    [123 + length("甲"), 123 + length("甲乙")], [223, 223 + length("丙")],
  ]);
});

it("多对一实体只读完整端点，数学公式和合并表格展示全块", () => {
  const blocks = [block("甲 &amp; 乙"), block("$x^2$", 1),
    block("<table><tr><td colspan='2'>丙</td></tr></table>", 2)];
  const root = show(blocks);
  const entity = textOf(root, "p");
  expect(selectionRanges(root, select(entity), blocks)[0]?.quote).toBe(blocks[0]?.text);
  expect(selectionRanges(root, select(entity, 1), blocks)[0]?.approximate).toBe(true);
  for (const selector of [".katex", "td"]) {
    expect(selectionRanges(root, select(textOf(root, selector)), blocks)[0]?.approximate).toBe(true);
  }
});

it("移除外站资源与伪造的位置标记，不向远端或任意本地路径请求", () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const remote = "https://example.invalid/remote.png";
  const root = show([block("<picture><source srcset='" + remote + "'><img src='" + remote +
    "'></picture>\n\n![x](/private)\n\n<span class='lib-block' data-from='202'>甲</span>")]);
  expect(root.querySelector("img,source,[srcset],[href],.lib-block,[data-from='202']")).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});

it("只按已保留的附件 ID 取图，卸载时释放本地 URL", async () => {
  const content = "abc";
  const fetch = vi.fn().mockResolvedValue(new Response(content));
  vi.stubGlobal("fetch", fetch);
  const revoke = vi.fn();
  vi.stubGlobal("URL", class extends URL {
    static override createObjectURL(): string { return "blob:local"; }
    static override revokeObjectURL = revoke;
  });
  // 角色和可空字段与服务响应一致。
  // eslint-disable-next-line unicorn/no-null
  const none = null;
  const asset: Material = {
    name: "images/甲 图.png", media_type: "image/png", requires_original: none, retainable: true,
    comparison_kind: none, ref: { role: "attachment", id, sha256: "0".repeat(64), size: length(content) },
  };
  const root = show([block("![x](<" + asset.name + ">)")], [asset]);
  await waitFor(() => { expect(root.querySelector("img")?.getAttribute("src")).toBe("blob:local"); });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/assets/" + id + "?role=attachment"),
    expect.objectContaining({ cache: "no-store" }));
  cleanup();
  expect(revoke).toHaveBeenCalledWith("blob:local");
});
