// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { Element, Nodes, Root, RootContent } from "hast";
import { raw } from "hast-util-raw";
import type { PhrasingContent } from "mdast";
import { toHast } from "mdast-util-to-hast";
import type remarkParse from "remark-parse";

const NON_CONTENT = new Set(["script", "style", "template", "head", "noscript", "title"]);

/** 只在脱离文档的声明对象上解析直接值，不挂载节点或计算外部样式。 */
function hiddenStyle(value: string): boolean {
  const style = document.createElement("span").style;
  style.cssText = value;
  return style.display === "none" || style.visibility === "hidden" || style.visibility === "collapse"
    || (style.opacity !== "" && Number.parseFloat(style.opacity) <= 0);
}

function hidden(node: Element): boolean {
  const props = node.properties;
  return NON_CONTENT.has(node.tagName) || Object.hasOwn(props, "hidden")
    || String(props["ariaHidden"]).trim().toLowerCase() === "true"
    || (typeof props["style"] === "string" && hiddenStyle(props["style"]));
}

/** 保留本轮生成的定位点。隐藏祖先及其文字、样式、图片和任意附加属性都不进入结果。 */
function collectAnchors(parent: Element, pages: ReadonlySet<string>, out: RootContent[]): void {
  const { className, dataPage } = parent.properties;
  if (parent.tagName === "span" && parent.children.length === 0
    && Array.isArray(className) && className.includes("page-anchor")
    && typeof dataPage === "string" && pages.has(dataPage)) {
    out.push({
      type: "element", tagName: "span", properties: { className: ["page-anchor"], dataPage }, children: [],
    });
  }
  for (const child of parent.children) {
    if (child.type === "element") collectAnchors(child, pages, out);
  }
}

/** 成稿预览没有服务端排除范围。在 HTML 构树之后、清理属性和创建图片之前投影。 */
export function visibleTaskContent(pages: ReadonlySet<string>): (tree: Root) => void {
  function visit(nodes: RootContent[]): void {
    const kept: RootContent[] = [];
    for (const node of nodes) {
      if (node.type === "comment") continue;
      if (node.type === "element") {
        if (hidden(node)) {
          if (pages.size > 0) collectAnchors(node, pages, kept);
          continue;
        }
        visit(node.children);
      }
      kept.push(node);
    }
    // 先单独收集再写回，避免多枚页标覆盖尚未检查的同级节点。
    nodes.length = 0;
    for (const node of kept) nodes.push(node);
  }
  return (tree) => { visit(tree.children); };
}

function containsHtml(node: PhrasingContent): boolean {
  return node.type === "html" || ("children" in node && node.children.some((child) => containsHtml(child)));
}

function caption(node: Nodes): string {
  if (node.type === "text") return node.value;
  if (node.type === "element") {
    if (hidden(node)) return "";
    if (node.tagName === "img") return String(node.properties["alt"] ?? "");
  }
  return "children" in node ? node.children.map((child) => caption(child)).join("") : "";
}

/** 图注在 label 结束时会折叠成字符串。只在折叠前处理含 HTML 的真实图片标签，
 * 复用同一构树和显隐规则，保留转义、实体与代码的字面含义。 */
export function visibleCaptions(this: ThisParameterType<typeof remarkParse>): void {
  const data = this.data();
  (data.fromMarkdownExtensions ??= []).push({
    exit: {
      labelMarker() {
        const part = this.stack.at(-1);
        if (part?.type !== "fragment" || this.stack.at(-2)?.type !== "image"
          || !part.children.some((child) => containsHtml(child))) return;
        const tree = toHast({ type: "paragraph", children: part.children }, { allowDangerousHtml: true });
        part.children = [{ type: "text", value: caption(raw(tree)) }];
      },
    },
  });
}
