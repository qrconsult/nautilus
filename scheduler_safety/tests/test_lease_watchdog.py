from __future__ import annotations

import threading
import time
import unittest

from scheduler_safety.lease import PostgresAdvisoryLeaseBackend


class _FakeConn:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class PostgresWatchdogTests(unittest.TestCase):
    def test_callback_exception_releases_capacity_slot(self):
        backend = PostgresAdvisoryLeaseBackend(
            'postgresql://127.0.0.1:1/unused',
            statement_timeout_ms=50,
            query_timeout_sec=0.05,
            max_blocking_threads=1,
        )
        with self.assertRaises(ValueError):
            backend._run_with_timeout(_FakeConn(), lambda: (_ for _ in ()).throw(ValueError('boom')))
        self.assertEqual(backend._run_with_timeout(_FakeConn(), lambda: 'ok'), 'ok')
        self.assertEqual(backend.max_blocking_threads, 1)
        zero = PostgresAdvisoryLeaseBackend('postgresql://127.0.0.1:1/unused', max_blocking_threads=0)
        self.assertEqual(zero.max_blocking_threads, 1)

    def test_watchdog_capacity_is_bounded_and_fails_fast(self):
        backend = PostgresAdvisoryLeaseBackend(
            'postgresql://127.0.0.1:1/unused',
            statement_timeout_ms=50,
            query_timeout_sec=0.05,
            max_blocking_threads=1,
        )
        conn = _FakeConn()
        release_worker = threading.Event()
        entered = threading.Event()

        def slow():
            entered.set()
            release_worker.wait(5.0)
            return 'slow'

        with self.assertRaises(TimeoutError):
            backend._run_with_timeout(conn, slow)
        self.assertTrue(entered.is_set())
        self.assertTrue(conn.closed)

        started = time.monotonic()
        with self.assertRaises(TimeoutError) as ctx:
            backend._run_with_timeout(conn, lambda: 'fast')
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertIn('capacity', str(ctx.exception).lower())

        release_worker.set()
        deadline = time.monotonic() + 2.0
        result = None
        while time.monotonic() < deadline:
            try:
                result = backend._run_with_timeout(_FakeConn(), lambda: 'ok')
                break
            except TimeoutError:
                time.sleep(0.01)
        self.assertEqual(result, 'ok')

    def test_late_success_after_timeout_is_discarded_fail_closed(self):
        backend = PostgresAdvisoryLeaseBackend(
            'postgresql://127.0.0.1:1/unused',
            statement_timeout_ms=50,
            query_timeout_sec=0.05,
            max_blocking_threads=1,
        )
        conn = _FakeConn()
        finished = threading.Event()

        def slow_then_success():
            time.sleep(0.15)
            finished.set()
            return 'late-success'

        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            backend._run_with_timeout(conn, slow_then_success)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertTrue(conn.closed)
        self.assertTrue(finished.wait(1.0))
        # The worker completed late, but the caller got fail-closed timeout.
        self.assertEqual(conn.closed, True)


if __name__ == '__main__':
    unittest.main()
