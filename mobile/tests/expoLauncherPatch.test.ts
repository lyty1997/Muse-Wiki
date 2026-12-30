// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

import { execFileSync } from 'node:child_process';
import {
  copyFileSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';

import { expect, it } from 'vitest';

const mobile = join(import.meta.dirname, '..');
const script = 'scripts/patch-expo-launcher.mjs';
const launcher = 'node_modules/expo-dev-launcher';
const debug = `${launcher}/android/src/debug`;
const kotlin = `${debug}/java/expo/modules/devlauncher`;
const files = [
  `${debug}/graphql/GetBranches.graphql`,
  `${debug}/graphql/GetUpdates.graphql`,
  `${kotlin}/services/ApolloClientService.kt`,
  `${kotlin}/compose/models/BranchViewModel.kt`,
] as const;

it('保留平台和运行时过滤，补丁可重复应用、撤销，源码漂移时拒绝部分写入', () => {
  const cwd = mkdtempSync(join(tmpdir(), 'expo-launcher-'));
  const read = (file: string): string => readFileSync(join(cwd, file), 'utf8');
  const patch = (...args: string[]): void => {
    execFileSync(process.execPath, [script, ...args], { cwd, stdio: 'pipe' });
  };
  try {
    for (const file of [script, `${launcher}/package.json`, ...files]) {
      mkdirSync(dirname(join(cwd, file)), { recursive: true });
      copyFileSync(join(mobile, file), join(cwd, file));
    }
    const installed = files.map(read);
    expect(read(files[0])).toContain('runtimeVersions: [$runtimeVersion], platform: $platform');
    expect(read(files[0]).split('query getBranches(')[1]).not.toContain('$platform');
    expect(read(files[1])).toContain('platform: $platform');
    expect(read(files[1])).toContain('runtime { version }');
    expect(read(files[2]).match(/platform = AppPlatform\.ANDROID/g)).toHaveLength(2);
    expect(read(files[3])).toContain('update.runtime.version == runtimeVersion');
    patch();
    expect(files.map(read)).toEqual(installed);
    patch('--reverse');
    const original = files.map(read);
    expect(original.every((text, index) => text !== installed[index])).toBe(true);
    patch('--reverse');
    expect(files.map(read)).toEqual(original);
    patch();
    expect(files.map(read)).toEqual(installed);
    patch('--reverse');
    writeFileSync(join(cwd, files[3]), 'changed upstream');
    expect(() => { patch(); }).toThrow(/BranchViewModel\.kt/);
    expect(files.slice(0, 3).map(read)).toEqual(original.slice(0, 3));
    writeFileSync(join(cwd, launcher, 'package.json'), '{"version":"58.0.0"}');
    expect(() => { patch(); }).toThrow(/58\.0\.0/);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});
