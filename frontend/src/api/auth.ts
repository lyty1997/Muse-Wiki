/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: AGPL-3.0-or-later
 *
 * This file contains material from the public DocRestore baseline at
 * 19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
 * DocRestore Pro modified this file after 2026-07-03.
 */

/**
 * API Token 管理（localStorage 持久化）
 *
 * 对应服务端环境变量 DOCRESTORE_API_TOKEN。
 * 未配置 token 时，所有函数返回空值，不影响无认证模式。
 */

const TOKEN_KEY = "docrestore_api_token";
const listeners = new Set<() => void>();

/** storage 只通知其他标签页。同页写入后也要让资源使用方重读当前值。 */
export function subscribeApiToken(notify: () => void): () => void {
  const onStorage = (event: StorageEvent): void => {
    if (event.key === TOKEN_KEY || event.key === null) notify();
  };
  listeners.add(notify);
  globalThis.addEventListener("storage", onStorage);
  return () => {
    listeners.delete(notify);
    globalThis.removeEventListener("storage", onStorage);
  };
}

/** 从 localStorage 加载 token */
export function loadApiToken(): string {
  return localStorage.getItem(TOKEN_KEY) ?? "";
}

/** 保存 token 到 localStorage */
export function saveApiToken(token: string): void {
  const trimmed = token.trim();
  if (trimmed) {
    localStorage.setItem(TOKEN_KEY, trimmed);
  } else {
    localStorage.removeItem(TOKEN_KEY);
  }
  for (const notify of listeners) notify();
}

/** 清除已保存的 token */
export function clearApiToken(): void {
  saveApiToken("");
}

/** 构建 Authorization header（token 为空时返回空对象） */
export function getAuthHeaders(): Record<string, string> {
  const token = loadApiToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/** 为 URL 附加 ?token= 参数（用于 <img src> / <a href> / WS 等无法设置 Header 的场景） */
export function appendTokenToUrl(url: string): string {
  const token = loadApiToken();
  if (!token) return url;
  const separator = url.includes("?") ? "&" : "?";
  return `${url}${separator}token=${encodeURIComponent(token)}`;
}
