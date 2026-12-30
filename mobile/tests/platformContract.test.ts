// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

import { describe, expect, it, vi } from 'vitest';

import { runPlatformProbe } from '../modules/docrestore-platform/src/DocRestorePlatformModule';

import {
  platformCapabilitySchema,
  probeEnvironmentSchema,
  probeResultSchema,
} from '../modules/docrestore-platform/src/contracts';

const probe = vi.hoisted(() => vi.fn());

vi.mock('expo', () => ({
  requireNativeModule: () => ({ runPlatformProbe: probe }),
}));

describe('native probe contract', () => {
  it('binds concurrent replies to the requested capabilities', async () => {
    const payload = {
      schemaVersion: 1,
      capability: 'nsd',
      status: 'supported',
      code: 'ok',
      apiLevel: 36,
      targetSdk: 36,
      cleanup: 'complete',
    };
    probe.mockResolvedValue(payload);
    await Promise.all([
      expect(runPlatformProbe('nsd')).resolves.toEqual(payload),
      expect(runPlatformProbe('wifi_network')).rejects.toThrow('请求能力'),
    ]);
  });

  it('accepts the complete frozen capability set', () => {
    expect(platformCapabilitySchema.options).toHaveLength(12);
    expect(platformCapabilitySchema.options).toContain('tls13_mtls');
    expect(platformCapabilitySchema.options).toContain('foreground_service');
  });

  it('accepts a redacted structured result', () => {
    expect(
      probeResultSchema.parse({
        schemaVersion: 1,
        capability: 'keystore_aes',
        status: 'supported',
        code: 'ok',
        apiLevel: 36,
        targetSdk: 36,
        cleanup: 'complete',
      }),
    ).toMatchObject({ status: 'supported', code: 'ok' });
  });

  it('rejects extra device identifiers and raw diagnostic fields', () => {
    expect(() =>
      probeEnvironmentSchema.parse({
        schemaVersion: 1,
        apiLevel: 36,
        targetSdk: 36,
        deviceKind: 'physical',
        serial: 'forbidden',
      }),
    ).toThrow();
    expect(() =>
      probeResultSchema.parse({
        schemaVersion: 1,
        capability: 'nsd',
        status: 'failed',
        code: 'internal_error',
        apiLevel: 36,
        targetSdk: 36,
        cleanup: 'complete',
        exceptionMessage: 'forbidden',
      }),
    ).toThrow();
  });

  it('rejects contradictory success and cleanup states', () => {
    const baseResult = {
      schemaVersion: 1 as const,
      capability: 'nsd' as const,
      apiLevel: 36,
      targetSdk: 36,
    };

    expect(() =>
      probeResultSchema.parse({
        ...baseResult,
        status: 'blocked',
        code: 'cleanup_failed',
        cleanup: 'complete',
      }),
    ).toThrow();
    expect(() =>
      probeResultSchema.parse({
        ...baseResult,
        status: 'supported',
        code: 'internal_error',
        cleanup: 'not_applicable',
      }),
    ).toThrow();
    expect(() =>
      probeResultSchema.parse({
        ...baseResult,
        status: 'failed',
        code: 'cleanup_failed',
        cleanup: 'complete',
      }),
    ).toThrow();
  });
});
