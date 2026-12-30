/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: AGPL-3.0-or-later
 */

import { describe, expect, it } from "vitest";

import { lookupTranslation, type Language } from "../../src/i18n/config";

describe("sidebar license", () => {
  it.each<Language>(["zh-CN", "zh-TW", "en"])(
    "shows the AGPL version choice and source label in %s",
    (language) => {
      expect(lookupTranslation(language, "sidebar.licenseSummary")).toBe(
        "AGPL-3.0-or-later",
      );
      expect(lookupTranslation(language, "sidebar.projectSource")).toBeTruthy();
    },
  );
});
