// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

import { expect, it } from "vitest";

import { preprocessMarkdown } from "../../src/features/task/markdown";

function sample(count: number, figures: boolean): { names: string[]; source: string } {
  const names = Array.from({ length: count }, (_, i) =>
    `frame-${String(i + 1).padStart(3, "0")}.jpg`,
  );
  const pages = names.map((name, index) => {
    const i = index + 1;
    const lines = Array.from({ length: 5 }, (_, j) => {
      const k = j + 1;
      return `步骤 ${String(i)}.${String(k)} 检查单元 ${String(i * 7 + k)} 的累计水量，`
        + `保留约 ${String(i * 11 + k)} mL 并核对阀门和上次的观测值。`;
    });
    const image = figures ? `\n\n![示意图 ${String(i)}](images/item-${String(i)}.png)` : "";
    return `<!-- page: ${name} -->\n\n## 第 ${String(i)} 节\n\n${lines.join("\n")}${image}`;
  });
  return { names, source: pages.join("\n\n") };
}

const timed = import.meta.env["VITE_RECOVERY_BENCH"] === "1";
for (const count of [22, 80]) {
  for (const figures of [false, true]) {
    it(`分册预处理保留 ${String(count)} 个锚点，配图 ${String(figures)}`, () => {
      const { names, source } = sample(count, figures);
      const run = (): string => preprocessMarkdown(source, "synthetic", "book", names);
      const initial = run();
      const samples = [];
      if (timed) {
        for (let i = 0; i < 9; i++) {
          const start = performance.now();
          const value = run();
          samples.push(performance.now() - start);
          expect(value).toBe(initial);
        }
        const ordered = samples.toSorted((a, b) => a - b);
        console.info(JSON.stringify({
          count, figures, samples, p50: ordered[4], p95: ordered[8],
          bytes: new TextEncoder().encode(source).length,
        }));
      }
      const anchors = [...initial.matchAll(/data-page="([^"]+)"/gu)].map((hit) => hit[1]);
      expect(anchors).toEqual(names);
      expect(initial.match(/\/assets\/book\/images\//gu) ?? []).toHaveLength(figures ? count : 0);
      for (const line of source.split("\n").filter((s) => s.startsWith("步骤"))) {
        expect(initial).toContain(line);
      }
    }, 30_000);
  }
}
