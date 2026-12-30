#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

# 在 mobile/ 完成指定 profile 的干净 prebuild 后调用。
set -euo pipefail
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
modules=${GRADLE_USER_HOME:-"$HOME/.gradle"}/caches/modules-2/files-2.1

inventory() {
  if [[ -d "$modules" ]]; then
    find "$modules" -type f \( -name '*.jar' -o -name '*.aar' \) -printf '%P\0' | LC_ALL=C sort -z
  fi
}

inventory > "$work/before"
NODE_ENV=development ./android/gradlew --no-daemon --build-cache --console=plain -p android \
  :docrestore-platform:testDebugUnitTest :docrestore-platform:assembleDebugAndroidTest \
  :docrestore-platform:lintDebug :app:assembleDebug | tee "$work/gradle.log"
npm run verify:manifest:instrumentation
npm run verify:manifest:app
inventory > "$work/after"

# 恢复的文件可能未使用，不能用目录存量推算 Maven 请求命中率。
before=$(tr -cd '\0' < "$work/before" | wc -c)
added=$(LC_ALL=C comm -z -13 "$work/before" "$work/after" | tr -cd '\0' | wc -c)
{
  echo "### Android Gradle"
  echo "- JAR/AAR present before build: $before, added: $added"
  awk '
    /^> Task / {
      if ($4 == "NO-SOURCE" || $4 == "SKIPPED") next
      # 同一任务输出警告时 Gradle 可能重复打印标题。
      state[$3] = $4
    }
    END {
      for (task in state) {
        if (task !~ /:compile[^:]*(Kotlin|JavaWithJavac)$/) continue
        total++
        if (state[task] == "FROM-CACHE") cached++
        if (state[task] == "UP-TO-DATE") current++
      }
      printf "- Kotlin/Java FROM-CACHE: %d/%d, UP-TO-DATE: %d\n", cached, total, current
    }
  ' "$work/gradle.log"
  grep 'actionable tasks:' "$work/gradle.log" || true
} | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
