/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: AGPL-3.0-or-later
 */

import { cleanup, render, waitFor } from "@testing-library/react";
import { StrictMode, useLayoutEffect, useRef } from "react";
import { afterEach, expect, it, vi } from "vitest";

import type { Material } from "../../src/api/library";
import { readPage } from "../../src/api/revisions";
import { Reader, SelectionPanel } from "../../src/features/library/Reader";
import { selectionRanges, type EvidenceBlock } from "../../src/features/library/evidence";
import { parseRoute, readingPath } from "../../src/features/library/readingRoute";
import type { ReadingBlock } from "../../src/features/library/readingSyntax";
import { LanguageProvider } from "../../src/i18n";

const id = "1".repeat(32);
const context = { source_id: "a".repeat(32), revision_id: "b".repeat(32) };
const encoder = new TextEncoder();
const length = (text: string): number => encoder.encode(text).length;

function block(text: string, index = 0): EvidenceBlock {
  const start = 123 + index * 100;
  return { text, id: String(index), unit: id, start, end: start + length(text) };
}

function show(blocks: EvidenceBlock[], assets: Material[] = [], fixed?: ReadingBlock): HTMLElement {
  const { container } = render(<LanguageProvider>{blocks.map((item) => (
    <Reader key={item.id} plain={false} context={context} assets={assets}
      text={item.text} evidence={item.id} block={fixed} />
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

/** 在正文提交后立即选择，固定首帧之前的事件顺序。 */
function SelectOnCommit({ item, active }: {
  readonly item: EvidenceBlock;
  readonly active: boolean;
}): React.JSX.Element {
  const root = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    if (!active) return;
    const selection = document.getSelection();
    if (!root.current || !selection) throw new Error("缺少选区");
    selection.removeAllRanges();
    selection.addRange(select(textOf(root.current, ".lib-render [data-from]")));
    document.dispatchEvent(new Event("selectionchange"));
    return () => { selection.removeAllRanges(); };
  }, [active, item]);
  return <article ref={root}>
    <SelectionPanel root={root} blocks={[item]} />
    <Reader plain={false} context={context} assets={[]} text={item.text} evidence={item.id} />
  </article>;
}

it.each([false, true])("首次选区使用当前文稿的字节范围，切换正文 %s", (switching) => {
  const view = (item: EvidenceBlock, active: boolean): React.JSX.Element =>
    <LanguageProvider><SelectOnCommit item={item} active={active} /></LanguageProvider>;
  const current = block("开篇😀", 1);
  const { container, rerender } = render(switching ? view(block("旧文"), false) : view(current, true));
  if (switching) rerender(view(current, true));
  const panel = container.querySelector(".lib-selection");
  expect(panel?.querySelector("pre")?.textContent).toBe(current.text);
  expect(panel?.querySelector("small")?.textContent).toContain("UTF-8 [223, 233)");
  expect(panel?.querySelector(".lib-warning")).toBeNull();
});

it("换文后只保留当前选区监听，卸载时解除所有阅读监听", () => {
  // 先创建空根，排除 React 自身的文档级订阅。
  const { rerender, unmount } = render(<></>);
  const add = vi.spyOn(document, "addEventListener");
  const remove = vi.spyOn(document, "removeEventListener");
  function remaining(): number {
    const listeners = add.mock.calls.filter(([name]) => name === "selectionchange").map(([, fn]) => fn);
    for (const [name, fn] of remove.mock.calls) {
      if (name !== "selectionchange") continue;
      const index = listeners.indexOf(fn);
      if (index !== -1) listeners.splice(index, 1);
    }
    return listeners.length;
  }
  try {
    for (const item of [block("旧文"), block("开篇😀")]) {
      rerender(<StrictMode><LanguageProvider>
        <SelectOnCommit item={item} active={false} />
      </LanguageProvider></StrictMode>);
      expect(remaining()).toBe(1);
    }
    unmount();
    expect(remaining()).toBe(0);
  } finally {
    remove.mockRestore();
    add.mockRestore();
  }
});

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

function material(name: string, key = id): Material {
  // eslint-disable-next-line unicorn/no-null
  const none = null;
  return {
    name, media_type: "image/png", requires_original: none, retainable: true,
    comparison_kind: none, ref: { role: "attachment", id: key, sha256: "0".repeat(64), size: 3 },
  };
}

function fixedBlock(item: EvidenceBlock, assets: Material[]): ReadingBlock {
  const span = { start: item.start, end: item.end, first_line: 1, last_line: 1 };
  return {
    text: item.text, kind: "paragraph", span,
    anchors: assets.map((asset) => ({
      anchor_id: asset.ref.id, span, kind: "attachment", detail: { name: asset.name },
    })),
  };
}

it.each(["", "![x][图]", "![图][]", "![图]", "![x][图　例]", "![x][图\u00A0例]", "![x][^图]",
  "![x][图\r\n例]"])("列表续段 %s 只按保留的附件 ID 取图，选区保持原位置", async (ref) => {
  const fetch = vi.fn().mockResolvedValue(new Response("abc"));
  vi.stubGlobal("fetch", fetch);
  const revoke = vi.fn();
  vi.stubGlobal("URL", class extends URL {
    static override createObjectURL(): string { return "blob:local"; }
    static override revokeObjectURL = revoke;
  });
  const asset = material("images/甲 图.png");
  const prefix = "    ";
  const syntax = ref || "![x](<" + asset.name + ">)";
  const suffix = " 后文";
  const item = block(prefix + syntax + suffix);
  const start = item.start + length(prefix);
  const node = { start, end: start + length(syntax), alt: syntax.slice(2, syntax.indexOf("]")) };
  const denied = show([item], [], {
    ...fixedBlock(item, []), image_nodes: [node],
  });
  expect(denied.querySelector(".lib-placeholder")).toBeTruthy();
  expect(denied.textContent).not.toContain(syntax);
  expect(fetch).not.toHaveBeenCalled();
  cleanup();
  const root = show([item], [asset], {
    ...fixedBlock(item, [asset]), image_nodes: [{ ...node, anchor_id: id }],
  });
  await waitFor(() => { expect(root.querySelector("img")?.getAttribute("src")).toBe("blob:local"); });
  expect(fetch).toHaveBeenCalledTimes(1);
  const hit = selectionRanges(root, select(textOf(root, "[data-from]")), [item])[0];
  expect(hit).toMatchObject({ quote: suffix, start: node.end, approximate: false });
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/assets/" + id + "?role=attachment"),
    expect.objectContaining({ cache: "no-store" }));
  cleanup();
  expect(revoke).toHaveBeenCalledWith("blob:local");
});

it("同块引用、直接图片和缺件经真实响应解析后各取自己的附件，不二次解码实体", async () => {
  const a = material("images/a&amp;.png");
  const b = material("images/a&.png", "2".repeat(32));
  const before = "😀 ";
  const first = "![x][图]";
  const direct = " ![y](" + b.name + ") ";
  const last = "![z][缺]";
  const item = block(before + first + direct + last);
  const start = item.start + length(before);
  const missing = start + length(first + direct);
  // eslint-disable-next-line unicorn/no-null
  const none = null;
  const assets = [a, b];
  const page = {
    ...context, current: true, next_cursor: none,
    metadata: { name: "测试", format: "markdown", quality: {}, decision: {
      origin: "unknown", check: "unknown", signals: [], private_task: false, policy: { version: 1, local_only: true },
    } },
    units: [{ unit_id: id, ordinal: 0, name: "测试", missing: [], assets, evidence: {} }],
    blocks: [{
      ...fixedBlock(item, assets), block_id: id, unit_id: id, parent_id: none, position: 0, reason: none, table: none,
      image_nodes: [{ start, end: start + length(first), anchor_id: id, alt: "x" },
        { start: start + length(first + " "), end: missing - 1, anchor_id: b.ref.id, alt: "y" },
        { start: missing, end: item.end, alt: "z" }],
    }],
  };
  const fetch = vi.fn().mockResolvedValueOnce(Response.json(page))
    .mockImplementation(() => Promise.resolve(new Response("abc")));
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("URL", class extends URL {
    static override createObjectURL(): string { return "blob:local"; }
    static override revokeObjectURL(): void { /* 模拟本地 URL */ }
  });
  const response = await readPage(context);
  const root = show([item], assets, response.blocks[0]);
  await waitFor(() => { expect(root.querySelectorAll("img")).toHaveLength(2); });
  expect(fetch).toHaveBeenCalledTimes(3);
  for (const [i, asset] of assets.entries()) {
    expect(fetch.mock.calls[i + 1]?.[0]).toContain("/assets/" + asset.ref.id + "?role=attachment");
  }
  expect(root.querySelector(".lib-placeholder")?.textContent).toContain(last[2]);
});

it.each(["html_block", "html_table"])("列表续段的 %s 保留插图", async (kind) => {
  const fetch = vi.fn().mockResolvedValue(new Response("abc"));
  vi.stubGlobal("fetch", fetch);
  const asset = material("images/y.png");
  const image = '<img alt="y" src="' + asset.name + '">';
  const item = block("    " + (kind === "html_block" ? image : "<table><tr><td>" + image + "</td></tr></table>"));
  const start = item.start + length(item.text.slice(0, item.text.indexOf(image)));
  const root = show([item], [asset], {
    ...fixedBlock(item, [asset]), kind, image_nodes: [{ start, end: start + length(image), alt: "y", anchor_id: id }],
  });
  expect(root.querySelector("pre code")).toBeNull();
  await waitFor(() => { expect(fetch).toHaveBeenCalledTimes(1); });
  expect(fetch.mock.calls[0]?.[0]).toContain("/assets/" + id + "?role=attachment");
});

it.each(["hidden", 'aria-hidden="true"', 'style="display:none"'])(
  "引用内跨行 %s 隐藏引用、直接图片和 HTML 图片，保留后文原始位置", async (attr) => {
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(new Response("abc")));
    vi.stubGlobal("fetch", fetch);
    const asset = material("images/a.png");
    const prefix = "> 😀首";
    const hidden = "<span\n> " + attr + '>![x][图] ![内](images/a.png)<img src="images/a.png"></span>';
    const tail = "尾";
    const ref = "![y][图]";
    const item = block(prefix + hidden + tail + ref);
    const start = item.start + length(prefix);
    const end = start + length(hidden);
    const fixed = {
      ...fixedBlock(item, [asset]), hidden_ranges: [{ start, end }],
      image_nodes: [{ start: end + length(tail), end: item.end, anchor_id: id, alt: "y" }],
    };
    const root = show([item], [asset], fixed);
    await waitFor(() => { expect(fetch).toHaveBeenCalledTimes(1); });
    expect(root.textContent).not.toContain("![x]");
    const suffix = textOf(root, '[data-from="' + String((prefix + hidden).length) + '"]');
    const hit = selectionRanges(root, select(suffix), [item])[0];
    expect(hit).toMatchObject({ quote: tail, start: end, approximate: false });
  },
);

it.each([
  "![内][图] ![直](images/a.png)",
  '<img hidden alt="x" src="images/a.png">',
  '> <img\n> hidden alt="x" src="images/a.png">',
])("单块回读不请求隐藏图片 %s", (text) => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const asset = material("images/a.png");
  const item = block(text);
  const root = show([item], [asset], {
    ...fixedBlock(item, [asset]), kind: text.includes("<img") ? "html_block" : "paragraph",
    hidden_ranges: [{ start: item.start + (text.startsWith("> ") ? 2 : 0), end: item.end }],
  });
  expect(fetch).not.toHaveBeenCalled();
  expect(root.querySelector("img,.lib-placeholder")).toBeNull();
  expect(root.textContent.trim()).toBe("");
});

it("暂存整篇同样隐藏跨行引用图片，并只显示可见图注", () => {
  const fetch = vi.fn().mockResolvedValue(new Response("abc"));
  vi.stubGlobal("fetch", fetch);
  const hidden = "<span\n> hidden>![x][图]</span>";
  const visible = "![可见<!--备注--><span hidden>隐藏</span>][缺]";
  const prefix = "> 😀首";
  const start = length(prefix);
  const end = start + length(hidden);
  const text = prefix + hidden + visible + "\n\n[图]: images/a.png\n[缺]: images/b.png";
  const preview = {
    hidden_ranges: [{ start, end }],
    image_alts: [{ start: end, end: end + length(visible), alt: "可见" }],
  };
  const { container } = render(<LanguageProvider>
    <Reader plain={false} text={text} context={{ stage_id: id }} assets={[material("images/a.png")]}
      evidence="0" preview={preview} />
  </LanguageProvider>);
  expect(fetch).not.toHaveBeenCalled();
  expect(container.querySelector(".lib-placeholder")?.textContent).toContain("可见");
  expect(container.textContent).not.toMatch(/隐藏|备注/u);
});

it.each(["()", "(<>)", "[空]"])("空目标 %s 的图片占位只显示可见替代文字", (suffix) => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const item = block("![可见<!--备注--><span hidden>隐藏</span>]" + suffix);
  const root = show([item], [], {
    ...fixedBlock(item, []), image_nodes: [{ start: item.start, end: item.end, alt: "可见" }],
  });
  expect(root.querySelector(".lib-placeholder")?.textContent).toContain("可见");
  expect(root.textContent).not.toMatch(/隐藏|备注/u);
  expect(fetch).not.toHaveBeenCalled();
});

it("真实缩进代码和暂存整篇中的代码不请求图片", () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const asset = material("images/a.png");
  const item = block("    ![x](" + asset.name + ")");
  for (const fixed of [undefined, { ...fixedBlock(item, [asset]), kind: "code_block" }]) {
    const root = show([item], [asset], fixed);
    expect(root.querySelector("pre code")).toBeTruthy();
  }
  expect(fetch).not.toHaveBeenCalled();
});

function selected(root: HTMLElement, item: EvidenceBlock, tail: string): void {
  const span = [...root.querySelectorAll("[data-from]")].find((s) => s.textContent.includes(tail));
  const node = span?.firstChild;
  if (!(node instanceof Text)) throw new TypeError(root.textContent);
  const at = node.data.indexOf(tail);
  const start = item.start + length(item.text.slice(0, item.text.indexOf(tail)));
  expect(selectionRanges(root, select(node, at, at + tail.length), [item])).toMatchObject([
    { start, end: start + length(tail), quote: tail, approximate: false },
  ]);
}

it("转义后文与其中的标点各自回读原始字节", () => {
  const prefix = String.raw`\<span hidden>`;
  const tail = "转义后文";
  const item = block(prefix + tail);
  const root = show([item], [], fixedBlock(item, []));
  selected(root, item, tail);
  const hit = selectionRanges(root, select(textOf(root, "[data-from]"), 0, 1), [item])[0];
  expect(hit).toMatchObject({ quote: prefix.slice(0, 2), start: item.start, approximate: false });
});

it("含缺件图片的整块核对不会把图注内的备注带回选区", () => {
  const before = "前😀";
  const image = "![可见<!--秘密-->]()";
  const after = "尾";
  const item = block(before + image + after);
  const start = item.start + length(before);
  const images = [{ start, end: start + length(image), alt: "可见" }];
  const root = show([item], [], { ...fixedBlock(item, []), image_nodes: images });
  const range = select(textOf(root, "[data-from]"));
  range.setEnd(textOf(root, '[data-from="' + String((before + image).length) + '"]'), after.length);
  const hits = selectionRanges(root, range, [{ ...item, images }]);
  expect(hits.map((hit) => hit.quote)).toEqual([before, after]);
  expect(hits.every((hit) => hit.approximate)).toBe(true);
});

it.each([
  ["[^n]:", "\n", "    "],
  ["[^注😀]:", "\r\n\r\n", "\t"],
  ["[^a&amp;b]:", "\n", "    "],
])("脚注标号 %s 与独立缩进行的定义各自保留原文坐标", (label, gap, indent) => {
  const title = "秘密定义";
  const definition = indent + '[r]: images/a.png "' + title + '"';
  const tail = "尾😀";
  const image = "![图][r]";
  const before = label + gap;
  const prefix = before + definition + "\n\n" + tail;
  const text = prefix + image;
  const hidden = [{ start: length(before), end: length(before + definition) }];
  const item = { ...block(text), start: 0, end: length(text), hidden };
  const root = render(<LanguageProvider>
    <Reader plain={false} text={text} context={{ stage_id: id }} assets={[]} evidence={item.id}
      preview={{ hidden_ranges: hidden, image_alts: [{ start: length(prefix), end: item.end, alt: "图" }] }} />
  </LanguageProvider>).container;
  expect(root.querySelector(".lib-warning")).toBeNull();
  expect(root.textContent).toContain(label.replace("&amp;", "&"));
  expect(root.textContent).not.toContain(title);
  expect(root.querySelector(".lib-placeholder")).not.toBeNull();
  selected(root, item, tail);
  const marker = textOf(root, "[data-from]");
  expect(selectionRanges(root, select(marker), [item])).toMatchObject([
    { start: 0, end: length(label), quote: label, approximate: false },
  ]);
});

it("跨块隐藏结束于脚注正文中，隐藏的脚注标记和文字一起排除", () => {
  const hidden = "[^隐藏]: 秘密</div>";
  const tail = "尾😀";
  const item = block(hidden + tail);
  const root = show([item], [], {
    ...fixedBlock(item, []), kind: "footnote",
    hidden_ranges: [{ start: item.start, end: item.start + length(hidden) }],
  });
  expect(root.textContent.trim()).toBe(tail);
  selected(root, item, tail);
});

const containers = [
  ["paragraph", "\uFEFF首😀", ""],
  ["paragraph", "> 首😀", ""],
  ["paragraph", "1. 首😀", ""],
  ["markdown_table", "| 表头 |\r\n|---|\r\n| 首😀", " |"],
  ["footnote", "[^n]: ", ""],
];

it.each(["\n", "\r\n", "\r"])("容器内多行正文和原生 HTML 用原始换行 %j 回读", (newline) => {
  const tail = "无图尾😀";
  for (const first of ["<div>", "开头"]) {
    const item = block("\uFEFF> " + [first, tail, first === "<div>" ? "</div>" : "结束"].join(newline + "> "));
    const root = show([item], [], fixedBlock(item, []));
    selected(root, item, tail);
    cleanup();
  }
});

const combinations = containers.flatMap(([kind, before, after]) =>
  ["direct", "reference", "html"].map((syntax) => [kind, before, after, syntax]));

it.each([
  ...combinations,
  ["html_block", "> <div>\n> ", "\n> </div>", "html"],
  ["html_block", "\uFEFF> <div>\r\n> ", "\r\n> </div>", "html"],
  ["html_table", "- <table>\r\n  <tr><td>", "</td></tr>\r\n  </table>", "html"],
  ["paragraph", "\uFEFF", "", "html"],
  ["paragraph", "正文&amp; ", "", "unquoted"],
  ["paragraph", "> 正文&#x4E2D; ", "", "unquoted"],
  ["paragraph", String.raw`- 正文\* `, "", "unquoted"],
  ["paragraph", "\uFEFF> - 😀正文&amp; ", "", "unquoted"],
  ["markdown_table", "| 表头 |\r\n|---|\r\n| 正文\\* ", " |", "unquoted"],
  ["footnote", "[^n]: 首\r\n\r\n    正文&amp; ", "", "unquoted"],
  ["footnote", "[^n]: 首\r\n\r\n\t正文\\* ", "", "reference"],
])("暂存和固定 %s / %s / %s / %s 按位置过滤相同图片，保留精确选区", async (kind, before, after, syntax) => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(new Response("abc")));
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("URL", class extends URL {
    static override createObjectURL(): string { return "blob:local"; }
    static override revokeObjectURL(): void { /* 模拟本地 URL */ }
  });
  const asset = material("images/a.png");
  const secret = "秘密";
  const caption = "可见图";
  const tail = "尾😀";
  const html = syntax === "html" || syntax === "unquoted";
  const url = syntax === "unquoted" ? asset.name : '"' + asset.name + '"';
  const visible = html ? '<img alt="' + caption + '" src=' + url + ">"
    : "![" + caption + "<!--" + secret + "-->]" + (syntax === "reference" ? "[图　例]" : "(" + asset.name + ")");
  const hidden = html ? '<img hidden src=' + url + ' alt="' + secret + '">'
    : "<span hidden>" + visible + "</span>";
  const prefix = String(before);
  const text = prefix + hidden + tail + visible + String(after);
  for (const stage of [true, false]) {
    const body = text + (stage ? "\r\n\r\n[图　例]: " + asset.name + "\r\n\r\n引用[^n]" : "");
    const item = stage ? { ...block(body), start: 0, end: length(body) } : block(body);
    const begin = item.start + length(prefix);
    const end = begin + length(hidden);
    const start = end + length(tail);
    const image = { start, end: start + length(visible), alt: caption };
    const ranges = [{ start: begin, end }];
    const root = stage ? render(<LanguageProvider>
      <Reader plain={false} text={body} context={{ stage_id: id }} assets={[asset]} evidence="0"
        preview={{ hidden_ranges: ranges, image_alts: [{ ...image, asset_id: id }] }} />
    </LanguageProvider>).container : show([item], [asset], {
      ...fixedBlock(item, [asset]), kind: String(kind), hidden_ranges: ranges, image_nodes: [{ ...image, anchor_id: id }],
    });
    await waitFor(() => { expect(root.querySelector("img")?.alt).toBe(caption); });
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.calls[0]?.[0]).toContain("/assets/" + id);
    expect(root.textContent).not.toContain(secret);
    expect(root.querySelector(".lib-placeholder,.lib-warning")).toBeNull();
    selected(root, item, tail);
    cleanup();
    fetch.mockClear();
  }
});

it.each(["[r]: images/a.png \"备注\"", "> [r]: images/a.png\r\n>   \"备注\"", "- [r]: images/a.png"])(
  "普通选区与整块回读都不能带出引用定义 %s", (definition) => {
    const before = "\uFEFF前😀\r\n\r\n";
    const after = "\r\n\r\n尾😀";
    const text = before + definition + after;
    const hidden = [{ start: length(before), end: length(before + definition) }];
    const item = { ...block(text), start: 0, end: length(text), hidden };
    const root = render(<LanguageProvider>
      <Reader plain={false} text={text} context={{ stage_id: id }} assets={[]} evidence={item.id}
        preview={{ hidden_ranges: hidden }} />
    </LanguageProvider>).container;
    expect(root.textContent).not.toContain("images/");
    const range = select(textOf(root, "p"));
    const last = textOf(root, "p:last-child");
    range.setEnd(last, last.length);
    for (const approximate of [false, true]) {
      if (approximate) range.setStart(textOf(root, "p"), 2);
      const hits = selectionRanges(root, range, [item]);
      expect(hits.map((hit) => hit.quote)).toEqual([approximate ? before : before.slice(1), after]);
      for (const hit of hits) {
        const raw = new TextDecoder("utf-8", { ignoreBOM: true }).decode(encoder.encode(text).slice(hit.start, hit.end));
        expect(hit).toMatchObject({ quote: raw, approximate });
      }
    }
  },
);

it.each([
  ["\uFEFF> 甲&#32; \r\n>  ", false],
  ["- 甲\t\n  ", false],
  ["> - 甲  \n>   ", true],
  ["[^n]: 甲 \n    ", false],
] as const)("可见续行按实际语法保留硬换行和链接原文 %j", (prefix, hard) => {
  const raw = "b&#64;example.org";
  const item = block(prefix + raw + " 丙");
  const root = show([item], [], fixedBlock(item, []));
  expect(Boolean(root.querySelector("br"))).toBe(hard);
  const link = textOf(root, "a [data-from]");
  expect(link.data).toBe("b@example.org");
  const start = item.start + length(prefix);
  expect(selectionRanges(root, select(link), [item])).toMatchObject([
    { start, end: start + length(raw), quote: raw, approximate: false },
  ]);
  selected(root, item, "丙");
});

it.each([
  ["<a hidden>甲 /a+", "b@example.org 丙", "</a>"],
  ["<a hidden>甲 \n/a+", "b@example.org 丙", "</a>"],
  ["<a hidden>甲 \r\n> /a+", "b&#64;example.org 丙", "</a>"],
  ["<a hidden>甲\t\n>  /a+", "b@example.org 丙", "</a>"],
  ["<a hidden>甲\\ \n> /a+", "b@example.org 丙", "</a>"],
  ["<a hidden>甲\\\t\r\n> /a+", "b&#64;example.org 丙", "</a>"],
  ["<a hidden>甲\\\\ \n> /a+", "b@example.org 丙", "</a>"],
  ["<a hidden>甲\\  \n> /a+", "b@example.org 丙", "</a>"],
  ["<a hidden>甲&#32; \t\r\n> &#47;a+", "b&#64;example.org 丙", "</a>"],
  ["<a hidden>甲  \n> /a+", "b@example.org 丙", "</a>"],
  ["<a hidden>甲\\\r\n> /a+", "b@example.org 丙", "</a>"],
  ["<a hidden>甲 \n> /ab@example.org 丙</a>", "", ""],
  ["<a hidden>甲 /a&#43;", "b&#64;example.org 丙", "</a>"],
  ["<a hidden>乙 /a+", "b@example.org 丙 b@example.org", "</a>"],
  ["<a hidden>甲 ", "https&#58;//example.org 丙", "</a>"],
  [String.raw`<a hidden>甲 &amp; \* `, String.raw`a\@example.org 丙`, "</a>"],
  ["<a hidden>甲\r\n> 次段 &amp; ", "https&#58;//example.org 丙", "</a>"],
  ["<a hidden>甲 &#10; ", "https&#58;//example.org 丙", "</a>"],
  ["<a hidden>甲 &#13; ", "https&#58;//example.org 丙", "</a>"],
  ["<a hidden>甲 &NewLine; ", "https&#58;//example.org 丙", "</a>"],
  ["<a hidden>甲 &#32; ", "https&#58;//example.org 丙", "</a>"],
  ["<a hidden>甲 &#10;\r\n> 次段 &#13; ", "https&#58;//example.org 丙", "</a>"],
  ["<a hidden>甲 https&#58;//localhost 丙</a>", "", ""],
  ["<span hidden>甲 https&#58;//example.org 丙</span>", "", ""],
  ["<span hidden>甲 <span>文</span>www.example.org 丙</span>", "", ""],
])("GFM 解码后拆出链接前按原文裁剪 %s", async (hidden, link, endTag) => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(new Response("abc")));
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("URL", class extends URL {
    static override createObjectURL(): string { return "blob:local"; }
    static override revokeObjectURL(): void { /* 模拟本地 URL */ }
  });
  const asset = material("images/a.png");
  const prefix = "\uFEFF> 前😀";
  const image = "![图](images/a.png)";
  const before = prefix + hidden + link + endTag + "丁";
  const text = before + image;
  for (const stage of [true, false]) {
    fetch.mockClear();
    const item = stage ? { ...block(text), start: 0, end: length(text) } : block(text);
    const ranges = [{ start: item.start + length(prefix), end: item.start + length(prefix + hidden) }];
    const pos = { start: item.start + length(before), end: item.end, alt: "图" };
    const root = stage ? render(<LanguageProvider>
      <Reader plain={false} text={text} context={{ stage_id: id }} assets={[asset]} evidence="0"
        preview={{ hidden_ranges: ranges, image_alts: [{ ...pos, asset_id: id }] }} />
    </LanguageProvider>).container : show([item], [asset], {
      ...fixedBlock(item, [asset]), hidden_ranges: ranges, image_nodes: [{ ...pos, anchor_id: id }],
    });
    await waitFor(() => { expect(root.querySelector("img")?.alt).toBe("图"); });
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(root.querySelector(".lib-placeholder,.lib-warning")).toBeNull();
    const visible = link.replace("&#58;", ":").replace("&#64;", "@").replace(String.raw`\@`, "@");
    expect(root.textContent.trim()).toBe("前😀" + visible + "丁");
    expect(root.querySelector("br")).toBeNull();
    selected(root, item, "前😀");
    selected(root, item, "丁");
    if (link) {
      selected(root, item, "丙");
      const spans = [...root.querySelectorAll("a [data-from]")];
      const parts = link.split(" 丙");
      let cursor = item.start + length(prefix + hidden);
      expect(spans).toHaveLength(parts.length === 2 && parts[1] ? 2 : 1);
      for (const [index, span] of spans.entries()) {
        const text = span.firstChild;
        if (!(text instanceof Text)) throw new Error("NO_LINK_TEXT");
        const quote = parts[index]?.trim() ?? "";
        expect(selectionRanges(root, select(text), [item])).toMatchObject([
          { start: cursor, end: cursor + length(quote), quote, approximate: false },
        ]);
        cursor += length(quote + " 丙 ");
      }
    }
    // 跨图片的选区只能整块核对，必须剔除隐藏范围和图片原文。
    const range = document.createRange();
    const wrapper = root.querySelector("[data-evidence]");
    if (!wrapper) throw new Error("NO_EVIDENCE");
    range.selectNodeContents(wrapper);
    const hits = selectionRanges(root, range, [{ ...item, hidden: ranges, images: [pos] }]);
    expect(hits.map((hit) => hit.quote)).toEqual([prefix, link + endTag + "丁"]);
    expect(hits.every((hit) => hit.approximate)).toBe(true);
    cleanup();
  }
});

it.each(["秘密</div>", "秘密<!--备注--></div>", "秘密😀</span>"])(
  "跨块隐藏前缀 %s 与可见后文在 HTML 重建前分离", (hidden) => {
    const tail = "尾😀";
    const item = block(hidden + tail);
    const start = item.start;
    const end = start + length(hidden);
    const root = show([item], [], { ...fixedBlock(item, []), hidden_ranges: [{ start, end }] });
    expect(root.textContent).toBe(tail);
    selected(root, item, tail);
  },
);

it.each(["footnote", "text"])("完全隐藏的 %s 不输出原文", (kind) => {
  const item = block((kind === "footnote" ? "[^n]" : "[n]") + ": 秘密");
  const root = show([item], [], { ...fixedBlock(item, []), kind, hidden_ranges: [item] });
  expect(root.textContent.trim()).toBe("");
});

it("原生块同一行多段可见文本的选区分开回读，不带回中间隐藏内容", () => {
  const before = "<div>前😀";
  const hidden = "<span hidden>秘密</span>";
  const tail = "尾😀";
  const item = block(before + hidden + tail + "</div>");
  const start = item.start + length(before);
  const ranges = [{ start, end: start + length(hidden) }];
  const root = show([item], [], { ...fixedBlock(item, []), kind: "html_block", hidden_ranges: ranges });
  selected(root, item, tail);
  const range = select(textOf(root, "[data-from]"));
  range.setEnd(textOf(root, '[data-from="' + String((before + hidden).length) + '"]'), tail.length);
  const hits = selectionRanges(root, range, [{ ...item, hidden: ranges }]);
  expect(hits.map((hit) => hit.quote)).toEqual([before.slice(5), tail]);
  expect(hits.every((hit) => !hit.approximate)).toBe(true);
});
