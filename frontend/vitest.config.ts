// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// This file contains material from the public DocRestore baseline at
// 19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
// DocRestore Pro modified this file after 2026-07-03.

import { configDefaults, mergeConfig } from "vitest/config";

import viteConfig from "./vite.config";

// 只把无 DOM 依赖的计算用例移到 Node。新增用例默认仍在原浏览器环境中执行。
const pureTests = [
  "tests/errors.test.ts",
  "tests/i18n/{interpolate,license}.test.ts",
  "tests/features/{blockHighlight,blockMatch,codeLineMagnifier,cropFit,layoutCategory}.test.ts",
  "tests/features/task/{fileKind,lineWindow,progressPhase,protectedRegions,wsConnectionGuard}.test.ts",
];

export default mergeConfig(viteConfig, {
  test: {
    globals: false,
    projects: [
      {
        extends: true,
        test: { name: "node", environment: "node", include: pureTests },
      },
      {
        extends: true,
        test: {
          name: "dom",
          environment: "jsdom",
          setupFiles: ["./tests/setup.ts"],
          exclude: [...configDefaults.exclude, ...pureTests],
        },
      },
    ],
  },
});
