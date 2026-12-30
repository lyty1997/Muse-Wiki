// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

import { parse, postprocess, preprocess } from "micromark";
import { gfm } from "micromark-extension-gfm";
import { math } from "micromark-extension-math";
import { expect, it, vi } from "vitest";

import { inlineMath } from "../../src/features/task/inlineMath";
import { preprocessMarkdown } from "../../src/features/task/markdown";
import { markdownEvents } from "../../src/features/task/protectedRegions";

vi.mock("micromark", async (importOriginal) => {
  const original = await importOriginal<typeof import("micromark")>();
  return { ...original, parse: vi.fn(original.parse) };
});

const boundary = "<!-- page: p.jpg -->\n";
const run = (text: string): string => preprocessMarkdown(text, "sample", "册", ["p.jpg"]);

const signature = (events: ReturnType<typeof postprocess>): string[] =>
  events.map(([side, token]) => [side, token.type, token.start.offset, token.end.offset].join("/"));

it("精简扩展时事件身份和位置与始终启用的完整语法一致", () => {
  for (const value of [
    "文句", "![图](images/1.png)", "<Select> <img src=images/a.png>", "WWW.site.org",
    "a@b.org", "https://site.org", "a&#64;site.org", "~~文字~~", "[^a]\n\n[^a]: 正文",
    "标题\n-:\n值", "|标题|\n|--|\n|值|", "- [X] 完成", "- [ ] 未完成", "- [\t] 制表符",
    "$x<y$", "$$\nx\n$$", "~~~\n示例\n~~~", "段落 ![图][a]\n\n[a]: images/a.png",
  ]) {
    for (const source of [value, "前🙂\r\n\r\n" + value + "\r\n\r\n尾"]) {
      const extensions = [gfm(), math({ singleDollarTextMath: false }), inlineMath];
      const full = postprocess(parse({ extensions }).document().write(preprocess()(source, undefined, true)));
      expect(signature(markdownEvents(source, { math: true })), source).toEqual(signature(full));
    }
  }
});

it.each([false, true])("简单登记页按需解析，插图 %s", (figures) => {
  const input = boundary + "## 标题\n\n正文" + (figures ? " ![图](images/1.png)" : "");
  for (let pass = 0; pass < 2; pass++) {
    vi.mocked(parse).mockClear();
    const output = run(input);
    expect(output).toContain('data-page="p.jpg"');
    expect(output.includes("/assets/")).toBe(figures);
    expect(parse).toHaveBeenCalledTimes(figures ? 1 : 0);
  }
});

it.each([
  ["列头\n:-\n", "后格"],
  ["列头\n-:\n", "后格"],
  ["|列头|\n|--|\n", "|后格|"],
  ["    开头\n", "    后行"],
  ["\t开头\n", "\t后行"],
  ["~~~\n", "后行\n~~~"],
  ["\u0060跨行\n", "后行\u0060"],
  ["$$\n", "y\n$$"],
  ["<table><tr><td>\n", "后格</td></tr></table>"],
])("保留跨页语法的界限 %s", (head, tail) => {
  const output = run(head + boundary + tail + "\n\n末段");
  const index = output.indexOf('data-page="p.jpg"');
  expect(output).toContain(tail);
  expect(index).toBeGreaterThan(output.indexOf(tail) + tail.length);
  expect(index).toBeLessThan(output.indexOf("末段"));
});
