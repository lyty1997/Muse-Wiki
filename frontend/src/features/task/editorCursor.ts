/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: AGPL-3.0-or-later
 *
 * This file contains material from the public DocRestore baseline at
 * 19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
 * DocRestore Pro modified this file after 2026-07-03.
 */

import { Node as TiptapNode, mergeAttributes, type Editor } from "@tiptap/core";
import type { Node as ProseMirrorNode } from "@tiptap/pm/model";

import { type CursorBlock, extractImageRef } from "./blockHighlight";

/**
 * 自定义 PageAnchor 节点：把 ``<!-- page: X -->`` 锚点渲染为一行小灰条，
 * 用户能看到位置但无法误编辑（``atom: true`` 让它一整块选中删除）。
 */
export const PageAnchor = TiptapNode.create({
  name: "pageAnchor",
  group: "block",
  atom: true,
  selectable: true,

  addAttributes() {
    return {
      page: {
        default: "",
        parseHTML: (el: HTMLElement): string => el.dataset["page"] ?? "",
        renderHTML: (attrs: { page?: unknown }): Record<string, string> => {
          const v = attrs.page;
          return {
            "data-page": typeof v === "string" ? v : "",
          };
        },
      },
    };
  },

  parseHTML() {
    return [{ tag: "div[data-page-anchor]" }];
  },

  renderHTML({ HTMLAttributes }) {
    const page = String(HTMLAttributes["data-page"] ?? "");
    return [
      "div",
      mergeAttributes(HTMLAttributes, {
        "data-page-anchor": "",
        class: "wysiwyg-page-anchor",
      }),
      ["span", { class: "wysiwyg-page-anchor-icon" }, "📄"],
      ["span", { class: "wysiwyg-page-anchor-label" }, page],
    ];
  },
});


/**
 * 当前光标所在页（最近的前置 PageAnchor 的原图文件名）。
 *
 * 用于「插入截图」时把源图自动锚定到光标所在页：从文档开头扫到光标位置，
 * 记录途中最后一个 ``pageAnchor`` 节点的 ``page`` 属性（即 ``<!-- page: X -->``
 * 里的原图基名）。光标在首个页标记之前 → 返回 ``undefined``（由调用方回退）。
 */
export function pageAtCursor(editor: Editor): string | undefined {
  const { from } = editor.state.selection;
  let page: string | undefined;
  editor.state.doc.nodesBetween(0, from, (node) => {
    if (node.type.name === "pageAnchor") {
      const value: unknown = node.attrs["page"];
      if (typeof value === "string" && value !== "") {
        page = value;
      }
    }
    return true;
  });
  return page;
}


/** 顶层块（含自身）里第一个 image 节点的 ``images/xxx`` 引用，无则 undefined。 */
function firstImageRef(node: ProseMirrorNode): string | undefined {
  let ref: string | undefined;
  const take = (n: ProseMirrorNode): boolean => {
    if (ref !== undefined) return false;
    if (n.type.name === "image") {
      const src: unknown = n.attrs["src"];
      if (typeof src === "string") ref = extractImageRef(src);
    }
    return ref === undefined;
  };
  if (!take(node)) return ref;
  node.descendants((child) => take(child));
  return ref;
}

/**
 * 光标所在顶层块（页 + 纯文本 / 图片引用），供 Epic E 高亮匹配。
 *
 * 页沿用 ``pageAtCursor``（最近前置 pageAnchor）；文本取光标所在**顶层块节点**
 * （depth 1，doc 的直接子节点）的 ``textContent``——段落/标题即该段，表格/列表即
 * 整块，配合外层 §8 归一化前缀匹配足够。无文字块（图片/图表）→ 取块内 image 节点
 * 的 ``images/xxx`` 引用按引用匹配。无页标记 / 既无文字又无图 → undefined（外层不高亮）。
 */
export function blockAtCursor(editor: Editor): CursorBlock | undefined {
  const page = pageAtCursor(editor);
  if (page === undefined) return undefined;
  const { $from } = editor.state.selection;
  if ($from.depth < 1) return undefined;
  const node = $from.node(1);
  const text = node.textContent.trim();
  if (text !== "") return { page, text };
  const imageRef = firstImageRef(node);
  if (imageRef !== undefined) return { page, text: "", imageRef };
  return undefined;
}
