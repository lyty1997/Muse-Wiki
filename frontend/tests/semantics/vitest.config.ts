// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

import { readFileSync } from "node:fs";
import process from "node:process";

import { mergeConfig } from "vitest/config";

import viteConfig from "../../vite.config";

const { SEMANTIC_SAMPLES: source } = process.env;
if (!source) throw new Error("缺少临时资料库响应，请使用 python -m tests.semantics");

export default mergeConfig(viteConfig, {
  define: { __READING_RESPONSES__: readFileSync(source, "utf8") },
  test: {
    environment: "jsdom",
    setupFiles: ["./tests/setup.ts"],
    include: ["tests/semantics/reader.contract.tsx"],
    passWithNoTests: false,
  },
});
