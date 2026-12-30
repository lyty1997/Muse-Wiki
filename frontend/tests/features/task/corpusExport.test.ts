// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

import { afterEach, expect, it, vi } from "vitest";
import { canPickFolder, pickFolder, saveCorpus } from "../../../src/features/task/corpusExport";

afterEach(() => { vi.unstubAllGlobals(); });

it("未支持目录授权时可判断能力，取消选择与授权失败分别处理", async () => {
  expect(canPickFolder()).toBe(false);
  const picker = vi.fn().mockRejectedValueOnce(new DOMException("", "AbortError"))
    .mockRejectedValueOnce(new DOMException("", "NotAllowedError"));
  vi.stubGlobal("showDirectoryPicker", picker);
  expect(canPickFolder()).toBe(true);
  expect(await pickFolder()).toBeUndefined();
  await expect(pickFolder()).rejects.toMatchObject({ name: "NotAllowedError" });
  expect(picker).toHaveBeenCalledWith({ mode: "readwrite" });
});

it("拒绝部分下载，目标重名时不打开写入", async () => {
  const getDirectoryHandle = vi.fn().mockResolvedValue({});
  const parent = { getDirectoryHandle } as unknown as FileSystemDirectoryHandle;
  const request = vi.fn().mockResolvedValueOnce({ ok: false })
    .mockResolvedValueOnce(new Response("zip", { headers: { "Content-Type": "application/zip" } }));
  vi.stubGlobal("fetch", request);
  await expect(saveCorpus("id", parent, "both")).rejects.toThrow("无法下载");
  expect(getDirectoryHandle).not.toHaveBeenCalled();
  await expect(saveCorpus("id", parent, "zip")).rejects.toThrow("已存在");
  expect(getDirectoryHandle).toHaveBeenCalledTimes(1);
  expect(request.mock.calls[0]?.[0]).toBe("/api/v1/tasks/id/download?complete=true");
});
