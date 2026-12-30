#!/usr/bin/env bash

# Copyright 2026 @lyty1997
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file contains material from the public DocRestore baseline at
# 19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
# DocRestore Pro modified this file after 2026-07-03.

# 扫描 docs/ 下所有含 ```plantuml``` 代码块的 Markdown 文件，按文档并行、逐图编译校验。
#
# 复用 .agents/skills/plantuml-in-markdown/scripts/extract_and_compile.sh 的提取
# /编译逻辑，本脚本只做"发现文件 + 汇总结果"这层薄封装。仓库里一个 plantuml 块
# 都没有时直接 exit 0（没有东西要校验，不是失败）。
#
# 用法：
#   bash scripts/check_diagrams.sh
#   PUML_JAR=/path/to/plantuml.jar bash scripts/check_diagrams.sh

set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXTRACT_SCRIPT="$ROOT/.agents/skills/plantuml-in-markdown/scripts/extract_and_compile.sh"
if [[ -v DOCRESTORE_DIAGRAM_WORKERS ]]; then
  workers=$DOCRESTORE_DIAGRAM_WORKERS
elif command -v nproc >/dev/null; then
  # 图表按文档分发，每个工作进程至多启动一个 JVM。
  workers=$(nproc) || exit 2
  (( workers <= 8 )) || workers=8
else
  workers=2
fi
case "$workers" in
  [1-8]) ;;
  *) echo "DOCRESTORE_DIAGRAM_WORKERS must be 1..8" >&2; exit 2 ;;
esac
echo "diagram workers=$workers"
OUT_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/docrestore-puml.XXXXXXXX") || exit 2

if [ ! -f "$EXTRACT_SCRIPT" ]; then
  echo "check_diagrams: 找不到 $EXTRACT_SCRIPT" >&2
  exit 2
fi

grep -rlZ '^```plantuml$' "$ROOT/docs" > "$OUT_ROOT/paths"
if (( $? > 1 )); then
  echo "check_diagrams: 扫描文档失败" >&2
  exit 2
fi
mapfile -d '' -t md_files < "$OUT_ROOT/paths" || exit 2

if [ "${#md_files[@]}" -eq 0 ]; then
  echo "check_diagrams: docs/ 下没有 plantuml 代码块，跳过。"
  exit 0
fi

fail=0
# 只传入固定命令和独立的路径参数。不同调用和同名文档不会触碰彼此的输出。
for i in "${!md_files[@]}"; do
  printf '%s\0%s\0' "${md_files[$i]}" "$OUT_ROOT/$i"
done > "$OUT_ROOT/jobs" || exit 2
xargs -0 -n 2 -P "$workers" bash -c '
  bash "$1" "$2" "$3" > "$3.log" 2>&1
' _ "$EXTRACT_SCRIPT" < "$OUT_ROOT/jobs" || fail=1

for i in "${!md_files[@]}"; do
  md=${md_files[$i]}
  rel="${md#"$ROOT"/}"
  echo
  echo "==> $rel"
  log="$OUT_ROOT/$i.log"
  cat "$log" || fail=1
  expected=$(grep -c '^```plantuml$' "$md") || expected=0
  compiled=$(grep -cE '^OK +g[0-9]+ +\([0-9]+ x [0-9]+\)$' "$log") || compiled=0
  if (( expected == 0 || compiled != expected )); then
    echo "FAILED: $rel" >&2
    fail=1
  fi
done

echo
if [ "$fail" -ne 0 ]; then
  echo "check_diagrams: 存在编译失败的 PlantUML 图，见上方日志。" >&2
else
  echo "check_diagrams: 全部通过。"
fi

exit "$fail"
