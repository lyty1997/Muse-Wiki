// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

/** 由 python -m tests.semantics 提供实际工作台响应。只替换传输与对象 URL。 */
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { z } from "zod";

import { Archive } from "../../src/features/library/Archive";
import { StageDetail } from "../../src/features/library/StageDetail";
import type { ReadingTarget } from "../../src/features/library/readingRoute";
import { LanguageProvider } from "../../src/i18n";

declare const __READING_RESPONSES__: unknown;

const ids = z.string().regex(/^[a-f\d]{32}$/u);
const strings = z.array(z.string());
const spans = z.array(z.tuple([z.int().nonnegative(), z.int().positive()]));
const sample = z.strictObject({
  key: z.string(), library: ids, stage: ids, source: z.string(),
  responses: z.record(z.string(), z.unknown()),
  terms: strings.min(3), displayed: z.string().min(1), approximate: strings,
  original: z.record(z.string(), z.string().min(1)),
  target: z.strictObject({ source_id: ids, revision_id: ids }),
  stagePaths: strings, fixedPaths: strings, stageWhole: spans,
  images: z.array(z.strictObject({ alt: z.string(), bytes: z.string() })).min(1),
  windows: z.array(z.strictObject({
    raw: strings, first: ids, titles: strings, whole: z.array(spans),
  })).min(2),
});
type Sample = z.infer<typeof sample>;
const cases = z.array(sample).parse(__READING_RESPONSES__);
const required = [
  "list", "table", "entity", "next", "footnote", "style", "active",
  "mail", "encoded", "boundary", "domain",
  "bare", "named", "symbol", "invalid-symbol",
];
const keys = new Set(cases.map((row) => row.key));
if (keys.size !== cases.length || required.some((key) => !keys.has(key))) {
  throw new Error("阅读组合样本缺失或重复");
}
const encode = (s: string): Uint8Array => new TextEncoder().encode(s);
const decode = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });

export function Fixed({ row }: { readonly row: Sample }): React.JSX.Element {
  const [target, navigate] = useState<ReadingTarget>(row.target);
  return <Archive libraryId={row.library} target={target} removing={[]} navigate={navigate}
    changed={vi.fn()} version={0} backup={{ working: false }} updateBackup={vi.fn()}
    remove={vi.fn()} onAction={vi.fn()} />;
}

function transport(row: Sample, paths: string[]): { assets: string[]; blobs: Map<string, Blob> } {
  const assets: string[] = [];
  const blobs = new Map<string, Blob>();
  vi.stubGlobal("URL", class extends URL {
    static override createObjectURL(value: Blob): string {
      const key = "blob:test-" + String(blobs.size);
      blobs.set(key, value);
      return key;
    }
    static override revokeObjectURL(): void { /* 检查翻页前的原始字节 */ }
  });
  vi.stubGlobal("fetch", (path: string): Promise<Response> => {
    if (Object.hasOwn(row.responses, path)) return Promise.resolve(Response.json(row.responses[path]));
    assets.push(path);
    const image = row.images[paths.indexOf(path)];
    if (!image) throw new Error("意外请求 " + path);
    const bytes = Uint8Array.from(atob(image.bytes), (c) => c.codePointAt(0) ?? 0);
    return Promise.resolve(new Response(bytes));
  });
  return { assets, blobs };
}

interface Excerpt {
  start: number;
  end: number;
  approximate: boolean;
  quote: string;
}

function select(root: HTMLElement, source: string, range: Range): Excerpt[] {
  const selection = document.getSelection();
  if (!selection) throw new Error("缺少选区");
  selection.removeAllRanges();
  selection.addRange(range);
  fireEvent(document, new Event("selectionchange"));
  return [...root.querySelectorAll(".lib-selection > div:not(.lib-row)")].map((hit) => {
    const bounds = /UTF-8 \[(\d+), (\d+)\)/u.exec(hit.querySelector("small")?.textContent ?? "");
    if (!bounds) throw new Error("缺少原文范围");
    const start = Number(bounds[1]);
    const end = Number(bounds[2]);
    const quote = decode.decode(encode(source).slice(start, end));
    expect(hit.querySelector("pre")?.textContent).toBe(quote);
    return { start, end, quote, approximate: Boolean(hit.querySelector(".lib-warning")) };
  });
}

function checkReading(
  root: HTMLElement, row: Sample, whole: z.infer<typeof spans>[], terms: string[],
): string {
  const blocks = [...root.querySelectorAll(".lib-render")];
  expect(blocks).toHaveLength(whole.length);
  const shown = blocks.map((block) => block.textContent).join("");
  for (const [index, block] of blocks.entries()) {
    const expected = whole[index];
    if (!expected) throw new Error("缺少该块的独立选区标注");
    const walker = document.createTreeWalker(block, NodeFilter.SHOW_TEXT);
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      if (!(n instanceof Text)) continue;
      for (const term of row.terms) {
        const offset = n.data.indexOf(term);
        if (offset === -1) continue;
        terms.push(term);
        const range = document.createRange();
        range.setStart(n, offset);
        range.setEnd(n, offset + term.length);
        const hits = select(root, row.source, range);
        const quote = row.original[term] ?? term;
        const offsetInSource = row.source.indexOf(quote);
        expect(offsetInSource).toBeGreaterThanOrEqual(0);
        expect(offsetInSource).toBe(row.source.lastIndexOf(quote));
        const start = encode(row.source.slice(0, offsetInSource)).length;
        const end = start + encode(quote).length;
        if (row.approximate.includes(term)) {
          // 跨段重建或实体内部端点沿用近似。完整实体节点与相邻正文另验精确回读。
          expect(hits.some((hit) => hit.start <= start && end <= hit.end)).toBe(true);
          expect(hits.every((hit) => hit.approximate)).toBe(true);
          expect(hits.map((hit) => [hit.start, hit.end])).toEqual(expected);
        } else {
          expect(hits).toEqual([{ start, end, approximate: false, quote }]);
        }
      }
    }
    // 纯隐藏和纯图片段落没有可摘录的字节。整块需逐段核对原文，含不可见内容两侧。
    if (!block.hasChildNodes()) {
      expect(expected).toEqual([]);
      continue;
    }
    const all = document.createRange();
    all.selectNodeContents(block);
    const full = select(root, row.source, all);
    expect(full.every((hit) => hit.approximate)).toBe(true);
    expect(full.map((hit) => [hit.start, hit.end])).toEqual(expected);
  }
  return shown;
}

afterEach(() => {
  document.getSelection()?.removeAllRanges();
  cleanup();
  vi.unstubAllGlobals();
});

for (const stage of [true, false]) {
  it.each(cases)((stage ? "暂存" : "固定修订") + " $key", async (row) => {
    const paths = stage ? row.stagePaths : row.fixedPaths;
    const { assets, blobs } = transport(row, paths);
    const { container } = render(<LanguageProvider>{stage
      ? <StageDetail id={row.stage} libraryId={row.library} removing={[]} awaitingReceipt={false}
        changed={vi.fn()} submit={vi.fn()} onAction={vi.fn()} download={vi.fn()} />
      : <Fixed row={row} />}</LanguageProvider>);
    const pages = stage ? [{
      first: "0", raw: [row.source], titles: [], whole: [row.stageWhole],
    }] : row.windows;
    const terms: string[] = [];
    const shown: string[] = [];
    const images: { alt: string; bytes: string }[] = [];
    for (const [index, page] of pages.entries()) {
      if (index > 0) {
        document.getSelection()?.removeAllRanges();
        const next = container.querySelector(".lib-next");
        if (!next) throw new Error("缺少下一章");
        fireEvent.click(next);
      }
      await waitFor(() => {
        const block = container.querySelector<HTMLElement>(".lib-render");
        expect(block?.dataset["evidence"]).toBe(page.first);
        expect(container.querySelector(".lib-render .lib-placeholder")).toBeNull();
      });
      expect(container.querySelector(".lib-render .lib-warning, [role=alert]")).toBeNull();
      const raw = [...container.querySelectorAll("details pre.lib-text, details pre.lib-original")];
      expect(raw.map((pre) => pre.textContent)).toEqual(page.raw);
      for (const pre of raw) expect(pre.closest("details")?.open).toBe(false);
      const titles = [...container.querySelectorAll(".lib-controls nav button")];
      expect(titles.map((button) => button.textContent)).toEqual(page.titles);
      shown.push(checkReading(container, row, page.whole, terms));
      for (const image of container.querySelectorAll(".lib-render img")) {
        const blob = blobs.get(image.getAttribute("src") ?? "");
        if (!blob) throw new Error("图片未通过受控附件加载");
        const bytes = btoa(String.fromCodePoint(...new Uint8Array(await blob.arrayBuffer())));
        images.push({ alt: image.getAttribute("alt") ?? "", bytes });
      }
    }
    expect(shown.join("").replaceAll(/[\r\n]/gu, "")).toBe(row.displayed);
    expect(terms.toSorted()).toEqual(row.terms.toSorted());
    expect(images).toEqual(row.images);
    expect(assets).toEqual(paths);
  });
}
