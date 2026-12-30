// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { clearApiToken, saveApiToken } from "../../src/api/auth";
import { getTaskLayout } from "../../src/api/client";
import type { LayoutPayload, TaskResultResponse } from "../../src/api/schemas";
import { DocCodePreview } from "../../src/components/DocCodePreview";
import { preprocessMarkdown } from "../../src/features/task/markdown";
import { LanguageProvider } from "../../src/i18n";

vi.mock("../../src/features/task/markdown", async (importOriginal) => {
  const original = await importOriginal<typeof import("../../src/features/task/markdown")>();
  return { ...original, preprocessMarkdown: vi.fn(original.preprocessMarkdown) };
});

vi.mock("../../src/api/client", async (importOriginal) => {
  const original = await importOriginal<typeof import("../../src/api/client")>();
  return {
    ...original,
    listSourceImages: vi.fn().mockResolvedValue({ images: ["a/p.jpg", "b/p.jpg"] }),
    getFilesIndex: vi.fn().mockResolvedValue([]),
    getTaskLayout: vi.fn().mockResolvedValue({ pages: [], processed: true }),
  };
});

afterEach(() => {
  cleanup();
  clearApiToken();
  vi.clearAllMocks();
});

const original = "<!-- page: p.jpg -->\n\n正常 ![图](images/1.png)";

function required(parent: HTMLElement, selector: string): HTMLElement {
  const element = parent.querySelector<HTMLElement>(selector);
  if (!element) throw new Error("预览缺少 " + selector);
  return element;
}

function preview(
  markdown = original,
  pages = ["p.jpg"],
  task = "sample",
  path = "out.md",
): React.JSX.Element {
  const results: TaskResultResponse[] = ["a", "b"].map((dir) => ({
    task_id: task, output_path: path, doc_dir: dir, markdown,
    page_names: [...pages], error: "", warnings: [],
  }));
  return (
    <LanguageProvider>
      <DocCodePreview taskId={task} results={results} onResultsChange={vi.fn()} />
    </LanguageProvider>
  );
}

it("仅展示内容或任务上下文变化才重建预览，迟到版面不得串册", async () => {
  const user = userEvent.setup();
  let late!: (layout: LayoutPayload) => void;
  const pending = new Promise<LayoutPayload>((resolve) => { late = resolve; });
  vi.mocked(getTaskLayout).mockReturnValueOnce(pending);
  const view = render(preview());
  const article = (): HTMLElement => required(view.container, ".markdown-preview");
  const src = (): string | null => required(article(), "img").getAttribute("src");
  const initial = article().querySelector("img");
  view.rerender(preview());
  expect(article().querySelector("img")).toBe(initial);
  expect(preprocessMarkdown).toHaveBeenCalledTimes(1);
  await user.click(screen.getByRole("button", { name: /b$/u }));
  await user.click(await screen.findByRole("button", { name: "版面全览" }));
  await act(async () => {
    late({ pages: [], processed: false });
    await pending;
  });
  expect(vi.mocked(getTaskLayout).mock.calls[0]?.[2]?.aborted).toBe(true);
  expect(src()).toContain("/assets/b/images/1.png");
  expect(view.container.querySelector(".source-images-list img")?.getAttribute("src"))
    .toContain("doc_dir=b");
  fireEvent.scroll(article());
  fireEvent.mouseMove(required(article(), "p"));
  await act(async () => { await new Promise((resolve) => { setTimeout(resolve, 100); }); });
  fireEvent.mouseLeave(article());
  expect(preprocessMarkdown).toHaveBeenCalledTimes(2);
  await user.click(screen.getByRole("button", { name: /a$/u }));
  expect(src()).toContain("/assets/a/images/1.png");
  view.rerender(preview(original, []));
  expect(article().querySelector("[data-page]")).toBeNull();
  view.rerender(preview(original + "新正文"));
  expect(article().textContent).toContain("新正文");
  expect(article().querySelector("[data-page]")).not.toBeNull();
  view.rerender(preview(original, ["p.jpg"], "next"));
  expect(src()).toContain("/tasks/next/");
  view.rerender(preview(original, ["p.jpg"], "next", "second.md"));
  expect(preprocessMarkdown).toHaveBeenCalledTimes(7);
  const rebuilt = article().textContent;
  view.unmount();
  const again = render(preview(original, ["p.jpg"], "next", "second.md"));
  await screen.findByRole("button", { name: "版面全览" });
  expect(again.container.querySelector(".markdown-preview")?.textContent).toBe(rebuilt);
  expect(preprocessMarkdown).toHaveBeenCalledTimes(8);
});

it("同页保存、跨标签更换和清空授权后，插图与底图不沿用旧地址", async () => {
  const view = render(preview());
  await screen.findByRole("button", { name: "版面全览" });
  const tokens = (): (string | undefined)[] => [...view.container.querySelectorAll("img")]
    .map((image) => new URL(image.src).searchParams.get("token") ?? undefined);
  expect(tokens()).toEqual([undefined, undefined]);
  act(() => { saveApiToken("synthetic-one"); });
  expect(tokens()).toEqual(["synthetic-one", "synthetic-one"]);
  act(() => { saveApiToken("synthetic-one"); });
  expect(preprocessMarkdown).toHaveBeenCalledTimes(2);
  const key = "docrestore_api_token";
  act(() => {
    localStorage.setItem(key, "synthetic-two");
    globalThis.dispatchEvent(new StorageEvent("storage", { key }));
  });
  expect(tokens()).toEqual(["synthetic-two", "synthetic-two"]);
  act(() => {
    localStorage.clear();
    globalThis.dispatchEvent(new StorageEvent("storage"));
  });
  expect(tokens()).toEqual([undefined, undefined]);
  act(() => { saveApiToken("synthetic-three"); });
  act(() => { clearApiToken(); });
  expect(tokens()).toEqual([undefined, undefined]);
  expect(preprocessMarkdown).toHaveBeenCalledTimes(6);
});

it.each([
  '<span hidden>秘密<img src="images/h.png"></span>尾',
  '<mark aria-hidden="true">秘密<img src="images/h.png"></mark>尾',
  '<span style="display:/**/none">秘密<img src="images/h.png"></span>尾',
  '<div style="opacity:0">秘密<img src="images/h.png"></div>尾',
  '<ul><li hidden>秘密<img src="images/h.png"><li>尾</ul>',
  '<table><tr><td hidden>秘密<img src="images/h.png"><td>尾</table>',
  '<p hidden>秘密<img src="images/h.png"><p>尾',
  '<!--秘密<img src="images/h.png">-->尾',
  '<script>秘密</script>尾',
  '前<a hidden>秘密 /a+b@example.org 尾</a>丁',
  '前<span hidden>秘密 ![图](images/1.png)</span>尾',
])("任务预览在清理属性之前排除隐藏子树并保留可见后缀 %s", async (line) => {
  const { container } = render(preview(line + "\n\n" + original));
  await screen.findByRole("button", { name: "版面全览" });
  const article = required(container, ".markdown-preview");
  expect(article.textContent).not.toContain("秘密");
  expect(article.textContent).toContain("尾");
  expect(article.querySelectorAll("img")).toHaveLength(1);
  expect(article.querySelector("img")?.getAttribute("src")).toContain("/assets/a/images/1.png");
  expect(required(article, ".page-anchor").dataset["page"]).toBe("p.jpg");
});

it("保留可见样式、字面语法和公式，不让隐藏规则修改原稿", async () => {
  const source = [
    original, '<span style="--display:none;display:none;display:block">正文</span>',
    '<span style="visibility:visible">内容</span>', "文字 <Select>",
    "$x<y$", "~~~html\n<span hidden>示例</span>\n~~~",
  ].join("\n\n");
  const { container } = render(preview(source));
  await screen.findByRole("button", { name: "版面全览" });
  const article = required(container, ".markdown-preview");
  for (const literal of ["正文", "内容", "<Select>", "<span hidden>示例</span>"]) {
    expect(article.textContent).toContain(literal);
  }
  expect(article.querySelector("annotation")?.textContent).toBe("x<y");
  expect(vi.mocked(preprocessMarkdown).mock.calls[0]?.[0]).toBe(source);
});

it("跨越隐藏容器的两枚页标仍按序定位，不提升其他隐藏属性和图片", async () => {
  const source = [
    "<!-- page: p.jpg -->", "<div hidden>", "<!-- page: q.jpg -->", "秘密",
    "<!-- page: r.jpg -->", '<span class="page-anchor" data-page="伪造"></span>',
    '<img src="images/h.png">', "</div>", "尾",
  ].join("\n\n");
  const { container } = render(preview(source, ["p.jpg", "q.jpg", "r.jpg"]));
  await screen.findByRole("button", { name: "版面全览" });
  const article = required(container, ".markdown-preview");
  expect(article.textContent.trim()).toBe("尾");
  expect([...article.querySelectorAll<HTMLElement>("[data-page]")].map((n) => n.dataset["page"]))
    .toEqual(["p.jpg", "q.jpg", "r.jpg"]);
  expect(article.querySelector("img")).toBeNull();
});

it("代码中的隐藏属性不影响真实 OCR 文字", async () => {
  const src = "~~~html\n<Select hidden>示例</Select>\n~~~\n\n外部 <Select> 尾";
  const { container } = render(preview(src));
  await screen.findByRole("button", { name: "版面全览" });
  expect(required(container, ".markdown-preview p").textContent).toBe("外部 <Select> 尾");
});

it.each([
  ["图<!--秘密-->尾", "图尾"],
  ["图<mark hidden>秘密</mark>尾", "图尾"],
  ["图<span hidden>秘密</span>尾", "图尾"],
  ["图**甲<span hidden>秘密</span>**尾", "图**甲**尾"],
  ["图**甲<span hidden>秘密</span>乙**尾", "图甲乙尾"],
  ["图`<span hidden>`尾", "图<span hidden>尾"],
  ["图&lt;span hidden&gt;尾", "图<span hidden>尾"],
  [String.raw`图\<span hidden>尾`, "图<span hidden>尾"],
])("直接和引用图片的图注在折叠前区分可见文字和真实标签 %s", async (alt, expected) => {
  const src = `![${alt}](images/1.png) ![${alt}][r]\n\n[r]: images/1.png`;
  const { container } = render(preview(src));
  await screen.findByRole("button", { name: "版面全览" });
  const figures = [...container.querySelectorAll<HTMLImageElement>(".markdown-preview img")];
  expect(figures.map((figure) => figure.alt)).toEqual([expected, expected]);
});

it("比较符与显隐定界符相邻不会吞后文，已结束的显隐容器不改变同名 OCR 示例", async () => {
  const source = "比较 3 < 5 <span hidden>秘密</span>尾\n\n<mark hidden><mark>秘密</mark>秘密</mark>正文 <mark> 示例";
  const { container } = render(preview(source));
  await screen.findByRole("button", { name: "版面全览" });
  const text = required(container, ".markdown-preview").textContent;
  expect(text).not.toContain("秘密");
  expect(text).toContain("比较 3 < 5 尾");
  expect(text).toContain("正文 <mark> 示例");
});
