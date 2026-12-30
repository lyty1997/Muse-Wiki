// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

package com.docrestore.platform

import java.net.SocketTimeoutException
import java.util.concurrent.CompletionException
import java.util.concurrent.ExecutionException
import java.util.concurrent.TimeoutException

internal fun Throwable.isProbeDeadlineExceeded(): Boolean {
  if (this is InterruptedException) {
    Thread.currentThread().interrupt()
    return false
  }

  var failure = this
  while (failure is ExecutionException || failure is CompletionException) {
    failure = failure.cause ?: return false
  }
  return failure is TimeoutException || failure is SocketTimeoutException
}

internal fun classifyProbeBodyFailure(
  failure: Throwable,
  fallback: ProbeCode,
): ProbeCode = if (failure.isProbeDeadlineExceeded()) {
  ProbeCode.TIMEOUT
} else {
  fallback
}

/** 既有中断不应跳过有时限的清理等待。清理过程中再次被中断仍按失败处理。 */
internal inline fun <T> withProbeCleanup(cleanup: () -> T): T {
  val interrupted = Thread.interrupted()
  try {
    return cleanup()
  } finally {
    if (interrupted) Thread.currentThread().interrupt()
  }
}

/** 注册返回即取得回收责任。 */
internal fun observeRegisteredProbe(
  register: () -> Unit,
  observe: () -> ProbeCode,
  unregister: () -> Boolean,
): Pair<ProbeCode, ProbeCleanup> {
  var registered = false
  val code = try {
    register()
    registered = true
    observe()
  } catch (_: SecurityException) {
    ProbeCode.PERMISSION_REQUIRED
  } catch (failure: Exception) {
    classifyProbeBodyFailure(failure, ProbeCode.OPERATION_REJECTED)
  }
  val cleanup = try {
    when {
      !registered -> ProbeCleanup.NOT_APPLICABLE
      withProbeCleanup(unregister) -> ProbeCleanup.COMPLETE
      else -> ProbeCleanup.FAILED
    }
  } catch (failure: Exception) {
    failure.isProbeDeadlineExceeded()
    ProbeCleanup.FAILED
  }
  return if (cleanup == ProbeCleanup.FAILED) ProbeCode.CLEANUP_FAILED to cleanup
  else code to cleanup
}

internal fun confirmProbeExecutorCleanup(
  closeResource: () -> Unit,
  cancelOperation: () -> Unit,
  shutdownExecutor: () -> Unit,
  awaitExecutorTermination: () -> Boolean,
): Boolean = withProbeCleanup {
  var cleanupComplete = runCleanupStep(closeResource)
  cleanupComplete = runCleanupStep(cancelOperation) && cleanupComplete
  cleanupComplete = runCleanupStep(shutdownExecutor) && cleanupComplete
  val terminated = try {
    awaitExecutorTermination()
  } catch (failure: Exception) {
    failure.isProbeDeadlineExceeded()
    false
  }
  cleanupComplete && terminated
}

private fun runCleanupStep(action: () -> Unit): Boolean = try {
  action()
  true
} catch (failure: Exception) {
  failure.isProbeDeadlineExceeded()
  false
}
