"""Receiver readiness gate used by the updater and the soak test (no SDR needed)."""
from copy import deepcopy
import unittest

from netradar.metrics import FunnelMetrics
from tools.receiver_ready import instant_problems, wait_ready, window_problems

COMMIT = "0123456789abcdef0123456789abcdef01234567"


def report(*, samples=2_000_000, elapsed=1.0, dropped=0, state="receiving", source="rf",
           capture_id="cap-1", run_status="running", supervisor="running", commit=COMMIT, age=0.5):
    metrics = FunnelMetrics("synthetic" if source == "synthetic" else "rf", capture_id=capture_id,
                            sample_rate_hz=2_000_000)
    metrics.observe("acquisition", counters={"rf_bytes": 2 * samples, "complex_samples": samples,
                                             "queue_dropped_samples": dropped,
                                             "queue_dropped_chunks": int(bool(dropped)),
                                             "queue_drop_events": int(bool(dropped))})
    capture = metrics.snapshot()
    capture.update(elapsed_seconds=elapsed, run_status=run_status, source=source)
    return {
        "receiver_state": state, "heartbeat_age_seconds": age, "capture": capture,
        "build": {"commit": commit, "ref": "stable", "dirty": False},
        "supervisor": None if supervisor is None else {"state": supervisor},
    }


def with_delivery(value, counters):
    delivery = value["capture"]["stages"]["delivery"]
    delivery["status"] = "measured"
    delivery["counters"].update(counters)
    return value


class InstantTest(unittest.TestCase):
    def test_live_receiver_is_ready(self):
        self.assertEqual(instant_problems(report(), expect_commit=COMMIT), [])
        self.assertEqual(instant_problems(report(state="no_valid_traffic", supervisor=None)), [])

    def test_each_failure_has_a_reason(self):
        cases = {
            "unreachable": (None, "unreachable"),
            "wrong commit": (report(commit="f" * 40), "expected"),
            "backoff": (report(supervisor="backoff"), "backoff"),
            "silent": (report(state="receiver_silent"), "receiver_silent"),
            "stale": (report(age=9.0), "stale"),
            "replay": (report(source="replay"), "not rf"),
            "failed": (report(run_status="failed"), "failed"),
        }
        for name, (value, reason) in cases.items():
            with self.subTest(name):
                problems = instant_problems(value, expect_commit=COMMIT)
                self.assertTrue(any(reason in p for p in problems), problems)

    def test_full_delivery_queue_is_not_ready(self):
        value = with_delivery(report(), {})
        value["capture"]["stages"]["delivery"]["queue"] = {"depth": 256, "capacity": 256, "high_water": 256}
        self.assertIn("full", instant_problems(value)[0])

    def test_old_drops_and_delivery_failures_do_not_block_readiness(self):
        # A long-running capture that once dropped IQ and lost one event is ready if
        # nothing new happens during the settle window.
        old = with_delivery(report(dropped=8192), {"unconfirmed": 1})
        self.assertEqual(instant_problems(old), [])
        first = with_delivery(report(samples=2_000_000, elapsed=1.0, dropped=8192), {"unconfirmed": 1})
        last = with_delivery(report(samples=42_000_000, elapsed=21.0, dropped=8192), {"unconfirmed": 1})
        self.assertEqual(window_problems(first, last, min_rate_fraction=0.95), [])

    def test_new_drops_or_delivery_failures_in_the_window_are_not_ready(self):
        first = with_delivery(report(samples=2_000_000, elapsed=1.0, dropped=0), {})
        last = with_delivery(report(samples=42_000_000, elapsed=21.0, dropped=16384), {"undelivered": 2})
        problems = window_problems(first, last, min_rate_fraction=0.95)
        self.assertTrue(any("16384 IQ samples dropped" in p for p in problems), problems)
        self.assertTrue(any("undelivered=2" in p for p in problems), problems)

    def test_backend_only_ignores_receiver_state(self):
        self.assertEqual(instant_problems(report(state="receiver_down", supervisor="backoff"),
                                          expect_commit=COMMIT, backend_only=True), [])
        self.assertTrue(instant_problems(report(commit=None), expect_commit=COMMIT, backend_only=True))

    def test_missing_capture(self):
        value = report()
        value["capture"] = None
        self.assertIn("no producer capture yet", instant_problems(value))


class WindowTest(unittest.TestCase):
    def test_full_rate_passes_and_shortfall_fails(self):
        first = report(samples=2_000_000, elapsed=1.0)
        self.assertEqual(window_problems(first, report(samples=42_000_000, elapsed=21.0),
                                         min_rate_fraction=0.95), [])
        problems = window_problems(first, report(samples=22_000_000, elapsed=21.0), min_rate_fraction=0.95)
        self.assertIn("below 95%", problems[0])

    def test_capture_restart_or_frozen_clock_fails(self):
        first = report()
        self.assertIn("restarted", window_problems(first, report(capture_id="cap-2", elapsed=5),
                                                   min_rate_fraction=0.95)[0])
        self.assertIn("did not advance", window_problems(first, deepcopy(first), min_rate_fraction=0.95)[0])


class WaitTest(unittest.TestCase):
    def run_sequence(self, reports, **kwargs):
        clock = [0.0]
        sequence = iter(reports)

        def sleep(seconds):
            clock[0] += seconds

        return wait_ready("http://test", fetch_report=lambda _url: next(sequence), clock=lambda: clock[0],
                          sleep=sleep, **kwargs)

    def test_becomes_ready_after_startup(self):
        ready, problems = self.run_sequence(
            [None, report(state="starting"), report(samples=2_000_000, elapsed=1.0),
             report(samples=42_000_000, elapsed=21.0)],
            timeout=60, settle=20, expect_commit=COMMIT,
        )
        self.assertTrue(ready, problems)

    def test_times_out_with_last_reason(self):
        ready, problems = self.run_sequence([report(supervisor="backoff")] * 10, timeout=3, settle=1)
        self.assertFalse(ready)
        self.assertIn("SDR supervisor is backoff", problems)

    def test_drops_during_settle_window_fail(self):
        ready, problems = self.run_sequence(
            [report(), report(samples=42_000_000, elapsed=21.0, dropped=16384)] * 3, timeout=1, settle=20,
        )
        self.assertFalse(ready)
        self.assertTrue(any("dropped" in p for p in problems))


if __name__ == "__main__":
    unittest.main()
