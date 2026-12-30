/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: AGPL-3.0-or-later
 */

import { z } from "zod";

import { libraryKey } from "../../api/library";
import type { Target } from "../../api/revisions";

export type ReadingTarget = Target & { readonly block?: string };
const pathParts = z.tuple([z.literal(""), z.literal("library"), libraryKey, z.literal("sources"),
  libraryKey, z.literal("revisions"), libraryKey]);

export function isLibrary(): boolean {
  return location.hash === "#library" || location.pathname.startsWith("/library/");
}

export function parseRoute(library: string, url: Pick<Location, "pathname" | "hash"> = location):
ReadingTarget | "invalid" | undefined {
  if (!url.pathname.startsWith("/library/")) return;
  const parsed = pathParts.safeParse(url.pathname.split("/"));
  if (!parsed.success || parsed.data[2] !== library) return "invalid";
  const target = { source_id: parsed.data[4], revision_id: parsed.data[6] };
  if (!url.hash) return target;
  const block = libraryKey.safeParse(url.hash.replace(/^#block-/u, ""));
  return url.hash.startsWith("#block-") && block.success ? { ...target, block: block.data } : "invalid";
}

export function readingPath(library: string, target: ReadingTarget): string | undefined {
  const path = "/library/" + library + "/sources/" + target.source_id + "/revisions/" + target.revision_id;
  const hash = target.block ? "#block-" + target.block : "";
  return parseRoute(library, { pathname: path, hash }) === "invalid" ? undefined : path + hash;
}

const scroll = z.object({ block: libraryKey, offset: z.number() });
export function navigateReader(library: string, target?: ReadingTarget): void {
  const path = target ? readingPath(library, target) : "/#library";
  if (!path || location.pathname + location.hash === path) return;
  // 只保存位置，不把正文、标注或凭据写进浏览器历史。
  const current = document.querySelector<HTMLElement>(".lib-revision .lib-block:target");
  const visible = current ?? [...document.querySelectorAll<HTMLElement>(".lib-revision .lib-block")]
    .find((element) => element.getBoundingClientRect().bottom > 0);
  if (visible && location.pathname.startsWith("/library/")) {
    history.replaceState({ block: visible.id.slice(6), offset: visible.getBoundingClientRect().top }, "");
  }
  history.pushState({}, "", path);
}

export function restoreBlock(block: string | undefined): void {
  const saved = scroll.safeParse(history.state);
  const anchor = block ?? (saved.success ? saved.data.block : undefined);
  if (!anchor) return;
  const element = document.querySelector<HTMLElement>("#block-" + anchor);
  if (!element) return;
  element.focus({ preventScroll: true });
  element.scrollIntoView({ block: "start" });
  if (saved.success && saved.data.block === anchor) {
    const difference = element.getBoundingClientRect().top - saved.data.offset;
    globalThis.scrollBy({ top: difference });
  }
}
