/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: AGPL-3.0-or-later
 */

import { act, cleanup, render, renderHook, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { FileUploader } from "../../src/components/FileUploader";
import { SourcePicker } from "../../src/components/SourcePicker";
import { TaskForm } from "../../src/components/TaskForm";
import { useFileUpload } from "../../src/features/task/useFileUpload";
import { LanguageProvider } from "../../src/i18n";
import { zhCN } from "../../src/i18n/zh-CN";

// 仅替换 HTTP 传输，保留请求构造、响应校验、业务码翻译和真实组件。
const http = vi.fn<typeof fetch>();
beforeEach(() => {
  vi.stubGlobal("fetch", http);
});
afterEach(() => {
  cleanup();
  http.mockReset();
  vi.unstubAllGlobals();
});

it.each(["a.jpg", "a.pdf", "a.PPTX"])("服务器选取 %s 仅照片请求原图", async name => {
  http.mockResolvedValueOnce(Response.json({
    path: "/synthetic", entries: [{ name, is_dir: false }],
  }));
  const user = userEvent.setup();
  render(<LanguageProvider>
    <SourcePicker confirmedDir="" onReset={vi.fn()} onComplete={vi.fn()} disabled={false} />
  </LanguageProvider>);
  await user.click(screen.getByText(zhCN["sourcePicker.serverTab"]));
  await user.click(await screen.findByRole("checkbox"));
  expect(screen.queryAllByRole("img")).toHaveLength(name.endsWith(".jpg") ? 1 : 0);
  expect(screen.getByText(name)).toBeTruthy();
});

async function dispatch(action: () => void): Promise<void> {
  await act(() => {
    action();
    return Promise.resolve();
  });
}

function delay(): (response: Response) => Promise<void> {
  let send!: (value: Response) => void;
  http.mockReturnValueOnce(new Promise<Response>(resolve => { send = resolve; }));
  return response => dispatch(() => { send(response); });
}

const create = (session_id: string): Response =>
  Response.json({ session_id, max_file_size_mb: 50, allowed_extensions: [".pdf"] });
const batch = (session_id: string, uploaded: string[], failed: string[] = []): Response =>
  Response.json({ session_id, uploaded, failed, total_uploaded: uploaded.length });
const list = (session_id: string, paths: string[], owner = session_id): Response =>
  Response.json({ session_id, files: paths.map(relative_path => ({
    session_id: owner, relative_path, file_id: relative_path.split("/").at(-1),
    filename: relative_path.split("/").at(-1), size_bytes: 1, created_at: "2026-01-01",
  })) });
const removed = (session_id: string, file_id: string, remaining_count: number): Response =>
  Response.json({ session_id, file_id, remaining_count });
const complete = (session_id: string, file_count = 1): Response =>
  Response.json({ session_id, file_count, image_dir: "/" + session_id, total_size_bytes: file_count });
const file = (name: string): File => new File(["a"], name, { type: "application/pdf" });
const failure = (code: string): Response => Response.json({ code }, { status: 400 });

function enqueue(session: string, paths: string[]): void {
  http.mockResolvedValueOnce(create(session)).mockResolvedValueOnce(batch(session, paths))
    .mockResolvedValueOnce(list(session, paths));
}

it.each(["create", "batch", "list", "error"])("取消 A 时在等待 %s，B 完成后仅 B 可见且可确认", async phase => {
  const { result } = renderHook(useFileUpload);
  const files = ["a.pdf", "b.pdf", "c.pdf", "d.pdf"];
  const first = files.slice(0, 3);
  const pending = [create("A"), batch("A", first), batch("A", files.slice(3)), list("A", files)];
  const count = phase === "create" ? 0 : (phase === "batch" ? 1 : 3);
  for (const response of pending.slice(0, count)) http.mockResolvedValueOnce(response);
  const release = delay();
  await dispatch(() => { result.current.startUpload(files.map(name => file(name))); });
  expect(http).toHaveBeenCalledTimes(count + 1);
  act(() => { result.current.cancelUpload(); });
  enqueue("B", ["B.pdf"]);
  await dispatch(() => { result.current.startUpload([file("B.pdf")]); });
  expect(result.current.stage).toBe("completed");
  const reply = pending[count];
  if (reply === undefined) throw new Error("缺少旧会话响应");
  await release(phase === "error" ? failure("UPLOAD_SESSION_NOT_FOUND") : reply);
  expect(http).toHaveBeenCalledTimes(count + 4);
  expect(result.current).toMatchObject({
    stage: "completed", sessionId: "B", uploadedCount: 1, totalCount: 1,
    uploadedFiles: [{ filename: "B.pdf" }], error: undefined,
  });
  http.mockResolvedValueOnce(complete("B"));
  await act(() => result.current.finalizeUpload());
  expect(http.mock.lastCall?.[0]).toBe("/api/v1/uploads/B/complete");
  expect(result.current.imageDir).toBe("/B");
});

it("旧轮清理不能断开新轮的取消信号，卸载后不再发出下一批请求", async () => {
  const { result, unmount } = renderHook(useFileUpload);
  const releaseA = delay();
  act(() => { result.current.startUpload([file("A.pdf")]); });
  http.mockResolvedValueOnce(create("B"));
  const releaseB = delay();
  await dispatch(() => { result.current.startUpload([file("B.pdf")]); });
  const signal = http.mock.lastCall?.[1]?.signal;
  await releaseA(failure("UPLOAD_SESSION_NOT_FOUND"));
  expect(signal?.aborted).toBe(false);
  unmount();
  expect(signal?.aborted).toBe(true);
  await releaseB(batch("B", ["B.pdf"]));
  expect(http).toHaveBeenCalledTimes(3);
});

it.each([false, true])("并发删除按文件合并，逆序回执 %s", async reverse => {
  const { result } = renderHook(useFileUpload);
  const files = ["a.pdf", "b.pdf", "c.pdf"];
  enqueue("A", files);
  await dispatch(() => { result.current.startUpload(files.map(name => file(name))); });
  const a = delay();
  const b = delay();
  act(() => {
    void result.current.deleteUploadedFile("a.pdf");
    void result.current.deleteUploadedFile("b.pdf");
  });
  const releaseA = (): Promise<void> => a(removed("A", "a.pdf", 2));
  const releaseB = (): Promise<void> => b(removed("A", "b.pdf", 1));
  await (reverse ? releaseB : releaseA)();
  expect(result.current.uploadedCount).toBe(2);
  await (reverse ? releaseA : releaseB)();
  expect(result.current).toMatchObject({
    uploadedFiles: [{ filename: "c.pdf" }], uploadedCount: 1, deletingFileIds: [],
  });
  http.mockResolvedValueOnce(removed("A", "c.pdf", 0));
  await act(() => result.current.deleteUploadedFile("c.pdf"));
  await act(() => result.current.finalizeUpload());
  expect(result.current.uploadedFiles).toEqual([]);
  expect(http).toHaveBeenCalledTimes(6);
});

it.each(["delete", "complete"])("重选后旧 %s 回执不能改变同名文件或解除当前请求占用", async operation => {
  const { result } = renderHook(useFileUpload);
  const name = "x.pdf";
  const start = async (id: string): Promise<void> => {
    enqueue(id, [name]);
    await dispatch(() => { result.current.startUpload([file(name)]); });
  };
  const submit = (): void => {
    if (operation === "delete") void result.current.deleteUploadedFile(name);
    else void result.current.finalizeUpload();
  };
  await start("A");
  const a = delay();
  act(submit);
  act(() => { result.current.reset(); });
  await start("B");
  const b = delay();
  act(submit);
  await a(operation === "delete" ? removed("A", name, 0) : complete("A"));
  expect(result.current).toMatchObject({
    sessionId: "B", uploadedFiles: [{ session_id: "B" }], imageDir: undefined,
    deletingFileIds: operation === "delete" ? [name] : [], confirming: operation === "complete",
  });
  act(() => { submit(); void result.current.finalizeUpload(); void result.current.deleteUploadedFile(name); });
  expect(http).toHaveBeenCalledTimes(8);
  await b(operation === "delete" ? removed("B", name, 0) : complete("B"));
  expect(result.current.imageDir).toBe(operation === "delete" ? undefined : "/B");
});

it("拒绝错会话、错文件和与清单数量不符的回执", async () => {
  const { result } = renderHook(useFileUpload);
  const files = ["a.pdf"];
  const start = async (): Promise<void> => {
    await dispatch(() => { result.current.startUpload([file("a.pdf")]); });
  };
  for (const response of [list("B", files), list("A", files, "B")]) {
    http.mockResolvedValueOnce(create("A")).mockResolvedValueOnce(batch("A", files)).mockResolvedValueOnce(response);
    await start();
    expect(result.current.stage).toBe("error");
    expect(result.current.uploadedFiles).toEqual([]);
  }
  enqueue("A", files);
  await start();
  http.mockResolvedValueOnce(removed("A", "b.pdf", 0));
  await act(() => result.current.deleteUploadedFile("a.pdf"));
  expect(result.current.uploadedCount).toBe(1);
  for (const response of [complete("B"), complete("A", 2)]) {
    http.mockResolvedValueOnce(response);
    await act(() => result.current.finalizeUpload());
    expect(result.current.imageDir).toBeUndefined();
    expect(result.current.error?.key).toBe("errors.upload.receiptMismatch");
  }
});

function input(): HTMLInputElement {
  const element = document.querySelector<HTMLInputElement>('input[type="file"]');
  if (!element) throw new Error("缺少文件选择器");
  return element;
}

it("待删除的图片可查看，删除失败时保留预览，成功后关闭大图", async () => {
  const user = userEvent.setup();
  enqueue("A", ["a.jpg", "b.jpg"]);
  render(<LanguageProvider><FileUploader onComplete={vi.fn()} disabled={false} /></LanguageProvider>);
  await user.upload(input(), ["a.jpg", "b.jpg"].map(name => new File(["a"], name, { type: "image/jpeg" })));
  await user.click(screen.getByText(zhCN["uploadPreview.title"]));
  await user.click(screen.getByText(zhCN["uploadPreview.ungrouped"]));
  const remove = screen.getAllByText(zhCN["common.delete"]).at(0);
  if (!remove) throw new Error("缺少删除按钮");
  http.mockResolvedValueOnce(failure("UPLOAD_FILE_NOT_FOUND"));
  await user.click(remove);
  expect(screen.getByRole("alert").textContent).toBe(zhCN["errors.api.upload_file_not_found"]);
  const deleted = delay();
  await user.click(remove);
  await user.click(screen.getByAltText("a.jpg"));
  expect(screen.getByAltText(zhCN["sourceImages.lightboxAlt"])).toBeTruthy();
  await deleted(removed("A", "a.jpg", 1));
  expect(screen.queryByAltText(zhCN["sourceImages.lightboxAlt"])).toBeNull();
  expect(screen.getByAltText("b.jpg")).toBeTruthy();
});

it("部分成功后布局冲突可见，删除冲突项后按剩余清单确认一次", async () => {
  const user = userEvent.setup();
  const onComplete = vi.fn();
  const paths = ["a.pdf", "ROOT/b.pdf"];
  http.mockResolvedValueOnce(create("A")).mockResolvedValueOnce(batch("A", paths, ["x.pdf"]))
    .mockResolvedValueOnce(list("A", paths));
  render(<LanguageProvider><FileUploader onComplete={onComplete} disabled={false} /></LanguageProvider>);
  await user.upload(input(), ["a.pdf", "b.pdf", "x.pdf"].map(name => file(name)));
  expect(screen.getByText(zhCN["fileUploader.skippedFiles"].replace("{count}", "1"))).toBeTruthy();
  const confirm = screen.getByText(zhCN["fileUploader.useUploaded"]);
  http.mockResolvedValueOnce(failure("UPLOAD_LAYOUT_CONFLICT"));
  await user.click(confirm);
  expect(screen.getByRole("alert").textContent).toBe(zhCN["errors.api.upload_layout_conflict"]);
  expect(onComplete).not.toHaveBeenCalled();
  await user.click(screen.getByText(zhCN["uploadPreview.title"]));
  expect(screen.getByText(zhCN["uploadPreview.ungrouped"])).toBeTruthy();
  await user.click(screen.getByText("ROOT"));
  const remove = screen.getByText(zhCN["common.delete"]);
  const deleted = delay();
  await user.click(remove);
  expect(confirm.hasAttribute("disabled")).toBe(true);
  expect(http.mock.lastCall?.[0]).toBe("/api/v1/uploads/A/files/b.pdf");
  expect(http.mock.lastCall?.[1]?.method).toBe("DELETE");
  await deleted(removed("A", "b.pdf", 1));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByText("ROOT")).toBeNull();
  await user.click(screen.getByText(zhCN["uploadPreview.ungrouped"]));
  const done = delay();
  await user.click(confirm);
  expect(confirm.hasAttribute("disabled")).toBe(true);
  expect(screen.getByText(zhCN["common.delete"]).hasAttribute("disabled")).toBe(true);
  await done(complete("A"));
  expect(onComplete).toHaveBeenCalledExactlyOnceWith("/A", "pdf");
});

it("重选后旧确认成功不得回调，重试只通知当前目录和文件类型", async () => {
  const user = userEvent.setup();
  const onComplete = vi.fn();
  enqueue("A", ["a.pdf"]);
  render(<LanguageProvider><FileUploader onComplete={onComplete} disabled={false} /></LanguageProvider>);
  await user.upload(input(), file("a.pdf"));
  const late = delay();
  await user.click(screen.getByText(zhCN["fileUploader.useUploaded"]));
  await user.click(screen.getByText(zhCN["fileUploader.reselect"]));
  enqueue("B", ["b.jpg"]);
  await user.upload(input(), new File(["b"], "b.jpg", { type: "image/jpeg" }));
  await late(complete("A"));
  expect(onComplete).not.toHaveBeenCalled();
  http.mockResolvedValueOnce(complete("B"));
  await user.click(screen.getByText(zhCN["fileUploader.useUploaded"]));
  expect(onComplete).toHaveBeenCalledExactlyOnceWith("/B", "image");
});

it.each([true, false])("重选撤回旧目录，重新确认后才可提交，服务器迟到回执 %s", async lateRegistration => {
  const user = userEvent.setup();
  const onSubmit = vi.fn();
  http.mockImplementation(url => {
    if (typeof url !== "string") throw new Error("预期字符串 URL");
    if (url.endsWith("/gpus")) return Promise.resolve(Response.json({ gpus: [] }));
    if (url.endsWith("/ocr/status")) return Promise.resolve(Response.json({
      current_model: "paddle-ocr/basic", default_model: "paddle-ocr/basic",
      available_providers: ["paddle-ocr"], current_gpu: "", is_ready: true, is_switching: false,
    }));
    if (!url.includes("/filesystem/dirs")) throw new Error("意外请求");
    return Promise.resolve(Response.json({ path: "/server", entries: [{ name: "a.pdf", is_dir: false }] }));
  });
  render(<LanguageProvider><TaskForm onSubmit={onSubmit} disabled={false} /></LanguageProvider>);
  const start = screen.getByText(zhCN["taskForm.startProcessing"]);
  let late: ReturnType<typeof delay> | undefined;
  if (lateRegistration) {
    await user.click(screen.getByText(zhCN["sourcePicker.serverTab"]));
    await user.click(await screen.findByRole("checkbox", { name: zhCN["sourcePicker.fileCheckboxAria"].replace("{name}", "a.pdf") }));
    const register = screen.getByText(zhCN["sourcePicker.useSelectedFiles"].replace("{count}", "1"));
    late = delay();
    await user.click(register);
    await user.click(screen.getByText(zhCN["sourcePicker.localTab"]));
  }
  enqueue("B", ["b.pdf"]);
  await user.upload(input(), file("b.pdf"));
  http.mockResolvedValueOnce(complete("B"));
  await user.click(screen.getByText(zhCN["fileUploader.useUploaded"]));
  await late?.(Response.json({ image_dir: "/A", file_count: 1 }));
  await waitFor(() => { expect(start.hasAttribute("disabled")).toBe(false); });
  await user.click(start);
  expect(onSubmit.mock.calls[0]?.[0]).toBe("/B");
  await user.click(screen.getByText(zhCN["sourcePicker.reset"]));
  expect(start.hasAttribute("disabled")).toBe(true);
  await user.click(start);
  expect(onSubmit).toHaveBeenCalledTimes(1);
  await user.click(screen.getByText(zhCN["sourcePicker.serverTab"]));
  await user.click(screen.getByText(zhCN["sourcePicker.useThisDir"]));
  await user.click(start);
  expect(onSubmit.mock.calls[1]?.[0]).toBe("/server");
});
