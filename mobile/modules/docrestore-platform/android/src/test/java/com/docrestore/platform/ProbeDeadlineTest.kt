// SPDX-FileCopyrightText: 2026 lyty1997
// SPDX-License-Identifier: AGPL-3.0-or-later

package com.docrestore.platform

import java.net.SocketTimeoutException
import java.util.concurrent.CompletionException
import java.util.concurrent.ExecutionException
import java.util.concurrent.TimeoutException
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ProbeDeadlineTest {
  @Test
  fun `body interruption does not preempt executor termination`() {
    try {
      Thread.currentThread().interrupt()
      assertTrue(confirmProbeExecutorCleanup({}, {}, {}, {
        Thread.sleep(1)
        true
      }))
      assertTrue(Thread.currentThread().isInterrupted)
    } finally {
      Thread.interrupted()
    }
  }

  @Test
  fun `interrupted observation releases registration before restoring interrupt`() {
    Thread.interrupted()
    try {
      var released = false
      val result = observeRegisteredProbe(
        register = {},
        observe = {
          Thread.currentThread().interrupt()
          java.util.concurrent.CountDownLatch(1).await()
          ProbeCode.OK
        },
        unregister = {
          assertFalse(Thread.currentThread().isInterrupted)
          released = true
          true
        },
      )
      assertTrue(released)
      assertEquals(ProbeCode.OPERATION_REJECTED to ProbeCleanup.COMPLETE, result)
      assertTrue(Thread.currentThread().isInterrupted)
    } finally {
      Thread.interrupted()
    }
  }

  @Test
  fun `registration failure has no cleanup and cleanup failure takes precedence`() {
    assertEquals(
      ProbeCode.PERMISSION_REQUIRED to ProbeCleanup.NOT_APPLICABLE,
      observeRegisteredProbe({ throw SecurityException() }, { error("observe") }, { error("stop") }),
    )
    for (code in listOf(ProbeCode.OK, ProbeCode.TIMEOUT, ProbeCode.NO_WIFI_NETWORK)) {
      assertEquals(
        code to ProbeCleanup.COMPLETE,
        observeRegisteredProbe({}, { code }, { true }),
      )
      assertEquals(
        ProbeCode.CLEANUP_FAILED to ProbeCleanup.FAILED,
        observeRegisteredProbe({}, { code }, { false }),
      )
    }
  }

  @Test
  fun `direct and standard wrapped deadline failures are recognized`() {
    val failures = listOf(
      TimeoutException(),
      SocketTimeoutException(),
      ExecutionException(TimeoutException()),
      ExecutionException(SocketTimeoutException()),
      CompletionException(TimeoutException()),
      CompletionException(SocketTimeoutException()),
    )

    failures.forEach { failure ->
      assertTrue(failure.isProbeDeadlineExceeded())
      assertEquals(
        ProbeCode.TIMEOUT,
        classifyProbeBodyFailure(failure, ProbeCode.INTERNAL_ERROR),
      )
    }
  }

  @Test
  fun `unrelated failures keep the caller fallback`() {
    val failure = ExecutionException(IllegalStateException("failed"))

    assertFalse(failure.isProbeDeadlineExceeded())
    assertEquals(
      ProbeCode.OPERATION_REJECTED,
      classifyProbeBodyFailure(failure, ProbeCode.OPERATION_REJECTED),
    )
  }

  @Test
  fun `direct interruption restores the interrupt flag and is not a timeout`() {
    Thread.interrupted()
    try {
      val failure = InterruptedException("interrupted")

      assertFalse(failure.isProbeDeadlineExceeded())
      assertTrue(Thread.currentThread().isInterrupted)
    } finally {
      Thread.interrupted()
    }
  }

  @Test
  fun `wrapped interruption does not claim the caller thread was interrupted`() {
    Thread.interrupted()
    val failure = ExecutionException(InterruptedException("worker interrupted"))

    assertFalse(failure.isProbeDeadlineExceeded())
    assertFalse(Thread.currentThread().isInterrupted)
  }

  @Test
  fun `executor termination timeout makes cleanup incomplete`() {
    val calls = mutableListOf<String>()

    val cleanupComplete = confirmProbeExecutorCleanup(
      closeResource = { calls += "close" },
      cancelOperation = { calls += "cancel" },
      shutdownExecutor = { calls += "shutdown" },
      awaitExecutorTermination = {
        calls += "await"
        false
      },
    )

    assertFalse(cleanupComplete)
    assertEquals(listOf("close", "cancel", "shutdown", "await"), calls)
  }

  @Test
  fun `cleanup continues after an earlier cleanup step fails`() {
    val calls = mutableListOf<String>()

    val cleanupComplete = confirmProbeExecutorCleanup(
      closeResource = {
        calls += "close"
        throw IllegalStateException("close failed")
      },
      cancelOperation = { calls += "cancel" },
      shutdownExecutor = { calls += "shutdown" },
      awaitExecutorTermination = {
        calls += "await"
        true
      },
    )

    assertFalse(cleanupComplete)
    assertEquals(listOf("close", "cancel", "shutdown", "await"), calls)
  }
}
