// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

import { NativeModule, requireNativeModule } from 'expo';

import {
  platformCapabilitySchema,
  probeEnvironmentSchema,
  probeResultSchema,
  type PlatformCapability,
  type ProbeEnvironment,
  type ProbeResult,
} from './contracts';

type DocRestorePlatformEvents = Record<never, never>;

declare class NativeDocRestorePlatformModule extends NativeModule<DocRestorePlatformEvents> {
  getProbeEnvironment(): Promise<unknown>;
  runPlatformProbe(capability: string): Promise<unknown>;
}

const nativeModule = requireNativeModule<NativeDocRestorePlatformModule>(
  'DocRestorePlatform',
);

export async function getProbeEnvironment(): Promise<ProbeEnvironment> {
  const payload: unknown = await nativeModule.getProbeEnvironment();
  return probeEnvironmentSchema.parse(payload);
}

export async function runPlatformProbe(
  capability: PlatformCapability,
): Promise<ProbeResult> {
  const validatedCapability = platformCapabilitySchema.parse(capability);
  const payload: unknown = await nativeModule.runPlatformProbe(
    validatedCapability,
  );
  const result = probeResultSchema.parse(payload);
  if (result.capability !== validatedCapability) {
    throw new Error('原生探针回包与请求能力不一致');
  }
  return result;
}
