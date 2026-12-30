// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

// Expo SDK 57 临时补丁。上游 expo/expo#53410 在 SDK 58 改读 runtime.version。
import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

const root = join(import.meta.dirname, '../node_modules/expo-dev-launcher');
const { version } = JSON.parse(readFileSync(join(root, 'package.json'), 'utf8'));
if (version !== '57.0.15') {
  throw new Error(`expo-dev-launcher 已变为 ${version}，请复核并更新或撤销 SDK 57 补丁`);
}

const reverse = process.argv[2] === '--reverse';
if (process.argv.length !== (reverse ? 3 : 2)) {
  throw new Error('仅支持无参数应用补丁或 --reverse 撤销补丁');
}

const kotlin = 'java/expo/modules/devlauncher';
const branches = `GetBranchesQuery(
        appId = appId,
        offset = offset,
        limit = limit`;
const edits = new Map([
  ['graphql/GetBranches.graphql', [
    // 兼容分支已按运行时和平台过滤，调用方不读取返回的版本。
    ['          message\n          runtimeVersion\n          createdAt',
     '          message\n          createdAt'],
    ['$limit: Int!\n  $platform: AppPlatform!\n) {', '$limit: Int!\n) {'],
  ]],
  ['graphql/GetUpdates.graphql', [
    ['          runtimeVersion\n', '          runtime { version }\n'],
  ]],
  [`${kotlin}/services/ApolloClientService.kt`, [
    [`${branches},\n        platform = AppPlatform.ANDROID\n`, `${branches}\n`],
  ]],
  [`${kotlin}/compose/models/BranchViewModel.kt`, [
    ['update.runtimeVersion == runtimeVersion', 'update.runtime.version == runtimeVersion'],
  ]],
]);

// 所有替换都必须唯一匹配原文或已应用的结果，先检查整组，再写回。
const changes = new Map();
for (const [name, pairs] of edits) {
  const path = join(root, 'android/src/debug', name);
  const original = readFileSync(path, 'utf8');
  let source = original;
  for (const pair of pairs) {
    const [from, to] = reverse ? pair.toReversed() : pair;
    const count = (text) => source.split(text).length - 1;
    if (count(from) + count(to) !== 1) {
      throw new Error(`expo-dev-launcher 补丁与 ${name} 不匹配，请核对依赖源码`);
    }
    source = source.replace(from, () => to);
  }
  if (source !== original) changes.set(path, source);
}
for (const [path, source] of changes) writeFileSync(path, source);
