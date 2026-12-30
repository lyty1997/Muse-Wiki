#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file contains material from the public DocRestore baseline at
# 19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
# DocRestore Pro modified this file after 2026-07-03.

# 本地无参数跑全量。CI 传入三项路由，检查清单和进程回收逻辑共用。
set -eu

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
for candidate in \
  "/usr/local/bin/typos" \
  "/home/lyty/work/ai/env/anaconda3/envs/docrestore/bin" \
  "$ROOT/venv/bin" \
  "$ROOT/.venv/bin"
do
  if [ -d "$candidate" ]; then
    PATH="$candidate:$PATH"
  fi
done
export PATH
exec python3 scripts/check_quality.py "$@"
