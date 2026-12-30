// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

import { getAuthHeaders } from "../../api/auth";

export type ExportFormat = "markdown" | "zip" | "both";
export interface ExportOptions {
  server: string;
  local: FileSystemDirectoryHandle | undefined;
  format: ExportFormat;
}

interface PickerWindow {
  showDirectoryPicker?: (options: { mode: "readwrite" }) => Promise<FileSystemDirectoryHandle>;
}

export function canPickFolder(): boolean {
  return typeof (globalThis as PickerWindow).showDirectoryPicker === "function";
}

export async function pickFolder(): Promise<FileSystemDirectoryHandle | undefined> {
  try {
    return await (globalThis as PickerWindow).showDirectoryPicker?.({ mode: "readwrite" });
  } catch (error: unknown) {
    if (error instanceof DOMException && error.name === "AbortError") return;
    throw error;
  }
}

async function requireAbsent(lookup: Promise<unknown>): Promise<void> {
  try {
    await lookup;
  } catch (error: unknown) {
    if (error instanceof DOMException && error.name === "NotFoundError") return;
    throw error;
  }
  throw new Error("导出目标已存在");
}

async function saveFile(
  root: FileSystemDirectoryHandle, path: string, data: Blob,
): Promise<void> {
  const parts = path.split("/");
  if (parts.some(part => !part || part === "." || part === ".." || part.includes("\\"))) {
    throw new Error("无效导出路径");
  }
  const file = parts.pop();
  if (!file) throw new Error("缺少文件名");
  let folder = root;
  for (const part of parts) {
    folder = await folder.getDirectoryHandle(part, { create: true });
  }
  await requireAbsent(folder.getFileHandle(file));
  const handle = await folder.getFileHandle(file, { create: true });
  const stream = await handle.createWritable();
  await data.stream().pipeTo(stream);
}

export async function saveCorpus(
  id: string, parent: FileSystemDirectoryHandle, format: ExportFormat,
): Promise<void> {
  const response = await fetch(`/api/v1/tasks/${encodeURIComponent(id)}/download?complete=true`, {
    headers: getAuthHeaders(),
  });
  if (!response.ok || !response.headers.get("Content-Type")?.startsWith("application/zip")) {
    throw new Error("无法下载语料");
  }
  const archive = await response.blob();
  // 独立随机目录避免重复导出覆盖用户已编辑的副本。
  const name = `docrestore_${id}_${crypto.randomUUID()}`;
  await requireAbsent(parent.getDirectoryHandle(name));
  const root = await parent.getDirectoryHandle(name, { create: true });
  if (format !== "markdown") await saveFile(root, `docrestore_${id}.zip`, archive);
  if (format === "zip") return;
  const { unzip } = await import("fflate");
  const bytes = new Uint8Array(await archive.arrayBuffer());
  const files = await new Promise<Record<string, Uint8Array>>((resolve, reject) => {
    unzip(bytes, (error, entries) => {
      if (error) reject(error);
      else resolve(entries);
    });
  });
  if (!Object.keys(files).some(path => /(?:^|\/)document\.md$/u.test(path))) {
    throw new Error("归档缺少正文");
  }
  for (const [path, content] of Object.entries(files)) {
    await saveFile(root, path, new Blob([new Uint8Array(content)]));
  }
}
