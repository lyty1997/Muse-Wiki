/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: AGPL-3.0-or-later
 */

import { useCallback, useEffect, useState } from "react";

import { libraryId, reason } from "../../api/library";
import type { AuthStatus } from "../../hooks/useAuthStatus";
import { isLibrary } from "./readingRoute";

interface Access {
  readonly id: string | undefined;
  readonly error: string | undefined;
  readonly open: boolean;
  readonly navigate: (open: boolean) => void;
}

/** 仅在已认证实例探测模块。固定版本和工作台共用同一认证入口。 */
export function useLibrary(auth: AuthStatus): Access {
  const [id, setId] = useState<string>();
  const [error, setError] = useState<string>();
  const [selected, setSelected] = useState(isLibrary);
  const available = !auth.loading && auth.authRequired === true && auth.hasToken;
  useEffect(() => {
    if (!available) return;
    let closed = false;
    void libraryId().then((value) => {
      if (!closed) {
        setId(value);
        setError(undefined);
      }
    }).catch((error_: unknown) => {
      if (!closed) {
        setId(undefined);
        setError(reason(error_));
      }
    });
    return () => {
      closed = true;
      setId(undefined);
      setError(undefined);
    };
  }, [available]);
  useEffect(() => {
    function change(): void { setSelected(isLibrary()); }
    globalThis.addEventListener("hashchange", change);
    globalThis.addEventListener("popstate", change);
    return () => {
      globalThis.removeEventListener("hashchange", change);
      globalThis.removeEventListener("popstate", change);
    };
  }, []);
  const navigate = useCallback((open: boolean) => {
    setSelected(open);
    if (open && !isLibrary()) location.hash = "library";
    else if (!open && isLibrary()) history.pushState({}, "", "/");
  }, []);
  return {
    id: available ? id : undefined, error: available ? error : undefined,
    open: available && id !== undefined && selected, navigate,
  };
}
