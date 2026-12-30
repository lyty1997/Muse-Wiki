/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: AGPL-3.0-or-later
 *
 * This file contains material from the public DocRestore baseline at
 * 19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
 * DocRestore Pro modified this file after 2026-07-03.
 */

/**
 * 文件上传 hook：管理上传会话、分批上传、进度追踪
 */

import { useCallback, useEffect, useRef, useState } from "react";

import {
  completeUpload,
  createUploadSession,
  deleteUploadSessionFile,
  getUploadSessionFiles,
  uploadFiles,
} from "../../api/client";
import type { UploadFileItem } from "../../api/schemas";
import { fromUnknown, localized, type LocalizedError } from "../../i18n";

/** 上传阶段 */
type UploadStage = "idle" | "uploading" | "completed" | "error";

interface UploadState {
  /** 当前阶段 */
  stage: UploadStage;
  /** 已上传文件数 */
  uploadedCount: number;
  /** 总文件数 */
  totalCount: number;
  /** 上传失败的文件名 */
  failedFiles: string[];
  /** 当前上传会话 ID */
  sessionId: string | undefined;
  /** 上传完成后的文件列表 */
  uploadedFiles: UploadFileItem[];
  /** 正在删除的文件 ID */
  deletingFileIds: string[];
  confirming: boolean;
  /** 最终确认后的 image_dir（用于创建任务） */
  imageDir: string | undefined;
  /** 错误信息（i18n key + 占位符）；组件用 ``renderLocalized`` 渲染 */
  error: LocalizedError | undefined;
}

interface UseFileUploadReturn extends UploadState {
  /** 开始上传（relativePaths 用于保留目录结构） */
  startUpload: (files: File[], relativePaths?: readonly string[]) => void;
  /** 确认使用当前上传结果 */
  finalizeUpload: () => Promise<void>;
  /** 删除单个已上传文件 */
  deleteUploadedFile: (fileId: string) => Promise<void>;
  /** 取消正在进行的上传 */
  cancelUpload: () => void;
  /** 重置状态 */
  reset: () => void;
}

/** 每批上传的文件数 */
const BATCH_SIZE = 3;

const EMPTY: UploadState = {
  stage: "idle", uploadedCount: 0, totalCount: 0, failedFiles: [],
  sessionId: undefined, uploadedFiles: [], deletingFileIds: [],
  confirming: false, imageDir: undefined, error: undefined,
};

class UploadError extends Error {
  readonly localized: LocalizedError;

  constructor(localized: LocalizedError) {
    super(localized.fallback ?? localized.key);
    this.name = "UploadError";
    this.localized = localized;
  }
}

function checkReceipt(matches: boolean): void {
  if (!matches) throw new UploadError(localized("errors.upload.receiptMismatch"));
}

export function useFileUpload(): UseFileUploadReturn {
  // 每轮选择持有独立信号，直到重置或卸载。即使接口不接收信号，也能拒绝迟到的回执。
  const [state, setState] = useState(EMPTY);
  const snapshot = useRef(EMPTY);
  const active = useRef<AbortController | undefined>(undefined);
  const publish = useCallback((patch: Partial<UploadState>): void => {
    // 事件和并发回执可能早于 React 下一次渲染，始终从最新快照合并。
    snapshot.current = { ...snapshot.current, ...patch };
    setState(snapshot.current);
  }, []);

  const invalidate = useCallback((): void => {
    active.current?.abort();
    active.current = undefined;
  }, []);
  useEffect(() => invalidate, [invalidate]);

  const reset = useCallback((): void => {
    invalidate();
    publish(EMPTY);
  }, [invalidate, publish]);

  const { sessionId, uploadedFiles } = state;
  const finalizeUpload = useCallback(async (): Promise<void> => {
    const run = active.current;
    const latest = snapshot.current;
    if (run === undefined || sessionId === undefined || latest.sessionId !== sessionId ||
        latest.uploadedFiles !== uploadedFiles || uploadedFiles.length === 0 ||
        latest.confirming || latest.imageDir !== undefined || latest.deletingFileIds.length > 0) return;

    publish({ confirming: true, error: undefined });
    try {
      const complete = await completeUpload(sessionId);
      if (run.signal.aborted) return;
      checkReceipt(complete.session_id === sessionId && complete.file_count === uploadedFiles.length);
      publish({ imageDir: complete.image_dir });
    } catch (error_: unknown) {
      if (!run.signal.aborted) {
        publish({ error: error_ instanceof UploadError
          ? error_.localized : fromUnknown(error_, "errors.upload.confirmFailed") });
      }
    } finally {
      if (!run.signal.aborted) publish({ confirming: false });
    }
  }, [publish, sessionId, uploadedFiles]);

  const deleteUploadedFile = useCallback(
    async (fileId: string): Promise<void> => {
      const run = active.current;
      const latest = snapshot.current;
      if (run === undefined || sessionId === undefined || latest.sessionId !== sessionId ||
          latest.confirming || latest.imageDir !== undefined || latest.deletingFileIds.includes(fileId) ||
          !latest.uploadedFiles.some(file => file.file_id === fileId)) return;
      publish({ deletingFileIds: [...latest.deletingFileIds, fileId], error: undefined });
      try {
        const receipt = await deleteUploadSessionFile(sessionId, fileId);
        if (run.signal.aborted) return;
        checkReceipt(receipt.session_id === sessionId && receipt.file_id === fileId);
        const files = snapshot.current.uploadedFiles.filter(file => file.file_id !== fileId);
        publish({ uploadedFiles: files, uploadedCount: files.length });
      } catch (error_: unknown) {
        if (!run.signal.aborted) {
          publish({ error: error_ instanceof UploadError
            ? error_.localized : fromUnknown(error_, "errors.upload.deleteFailed") });
        }
      } finally {
        if (!run.signal.aborted) {
          publish({ deletingFileIds: snapshot.current.deletingFileIds.filter(id => id !== fileId) });
        }
      }
    },
    [publish, sessionId],
  );

  const startUpload = useCallback(
    (files: File[], relativePaths?: readonly string[]): void => {
      if (files.length === 0) return;

      invalidate();
      const controller = new AbortController();
      const cancelled = (): boolean => controller.signal.aborted;
      active.current = controller;
      publish({ ...EMPTY, stage: "uploading", totalCount: files.length });

      void (async () => {
        try {
          const session = await createUploadSession();
          if (cancelled()) return;
          publish({ sessionId: session.session_id });

          const allFailed: string[] = [];
          let uploaded = 0;

          const totalBatches = Math.ceil(files.length / BATCH_SIZE);
          for (let i = 0; i < files.length; i += BATCH_SIZE) {
            const batch = files.slice(i, i + BATCH_SIZE);
            const batchPaths = relativePaths?.slice(i, i + BATCH_SIZE);
            const batchIdx = Math.floor(i / BATCH_SIZE) + 1;
            try {
              const resp = await uploadFiles(
                session.session_id,
                batch,
                batchPaths,
                controller.signal,
              );
              if (cancelled()) return;
              checkReceipt(resp.session_id === session.session_id);
              uploaded += resp.uploaded.length;
              allFailed.push(...resp.failed);
              publish({ uploadedCount: uploaded, failedFiles: [...allFailed] });
            } catch (error_: unknown) {
              if (cancelled()) return;
              if (error_ instanceof UploadError) throw error_;
              const cause = fromUnknown(error_, "errors.unknown");
              const causeMsg = cause.fallback ?? cause.key;
              throw new UploadError({
                key: "errors.upload.batchFailed",
                params: {
                  batch: batchIdx,
                  total: totalBatches,
                  uploaded,
                  count: files.length,
                  cause: causeMsg,
                },
                fallback:
                  `第 ${batchIdx.toString()}/${totalBatches.toString()} 批失败` +
                  `（已成功 ${uploaded.toString()}/${files.length.toString()}）：\n${causeMsg}`,
              });
            }
          }

          if (uploaded === 0) {
            publish({ stage: "error", error: localized("errors.upload.noneSucceeded") });
            return;
          }

          const filesResp = await getUploadSessionFiles(session.session_id);
          if (cancelled()) return;
          checkReceipt(filesResp.session_id === session.session_id &&
            filesResp.files.every(file => file.session_id === session.session_id));
          publish({ stage: "completed", uploadedFiles: filesResp.files, uploadedCount: filesResp.files.length });
        } catch (error_: unknown) {
          if (cancelled()) return;
          publish({ stage: "error", error: error_ instanceof UploadError
            ? error_.localized : fromUnknown(error_, "errors.upload.confirmFailed") });
        }
      })();
    },
    [invalidate, publish],
  );

  return {
    ...state,
    startUpload,
    cancelUpload: reset,
    finalizeUpload,
    deleteUploadedFile,
    reset,
  };
}
