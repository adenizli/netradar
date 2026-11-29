"""The optional journal stage on the metrics wire, backend validation and /metrics."""
from copy import deepcopy
from importlib.util import find_spec
import unittest

from netradar.metrics import FunnelMetrics, OPTIONAL_STAGES, STAGE_COUNTERS

HAS_BACKEND = find_spec("fastapi") is not None and find_spec("httpx") is not None
if HAS_BACKEND:
    from fastapi.testclient import TestClient
    from netradar.backend.diagnostics import Diagnostics, prometheus, validate_capture
    from netradar.backend.server import create_app


def journal_metrics():
    metrics = FunnelMetrics("rf", capture_id="cap", clock_ns=lambda: 10**9, wall_clock_ns=lambda: 10**12)
    metrics.observe("journal", counters={"eligible": 10, "enqueued": 8, "dropped_queue_full": 2})
    metrics.observe("journal", counters={"persisted": 7}, duration_ns=2_000_000)
    metrics.observe_queue(stage="journal", depth=1, capacity=4096)
    metrics.observe_journal_storage(state="healthy", disk_bytes=1234, segments=2,
                                    max_bytes=200 * 2**20, max_age_seconds=86400)
    return metrics


class JournalStageTests(unittest.TestCase):
    def test_disabled_journal_is_an_unavailable_zero_stage(self):
        stage = FunnelMetrics("rf").snapshot()["stages"]["journal"]
        self.assertEqual(stage["status"], "unavailable")
        self.assertEqual(stage["counters"], dict.fromkeys(STAGE_COUNTERS["journal"], 0))
        self.assertNotIn("queue", stage)
        self.assertNotIn("storage", stage)
        self.assertEqual(OPTIONAL_STAGES, {"journal"})

    def test_snapshot_reports_queue_storage_and_rates(self):
        stage = journal_metrics().snapshot()["stages"]["journal"]
        self.assertEqual(stage["status"], "measured")
        self.assertEqual(stage["queue"], {"depth": 1, "high_water": 1, "capacity": 4096})
        self.assertEqual(stage["storage"]["state"], "healthy")
        self.assertEqual(stage["storage"]["disk_bytes"], 1234)
        self.assertEqual(stage["latency"]["sample_count"], 1)
        self.assertIsNotNone(stage["last_activity_unix_ms"])

    def test_storage_gauges_are_validated(self):
        metrics = FunnelMetrics("rf")
        for kwargs in ({"state": "ok"}, {"disk_bytes": -1}, {"max_bytes": 0}):
            values = dict(state="healthy", disk_bytes=0, segments=0, max_bytes=1, max_age_seconds=1)
            values.update(kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                metrics.observe_journal_storage(**values)


@unittest.skipUnless(HAS_BACKEND, "Install requirements-dev.txt")
class JournalBackendTests(unittest.TestCase):
    def test_backend_accepts_producers_with_and_without_journal(self):
        capture = journal_metrics().snapshot()
        validate_capture(capture)
        legacy = deepcopy(capture)
        del legacy["stages"]["journal"]
        validate_capture(legacy)
        missing_required = deepcopy(capture)
        del missing_required["stages"]["display"]
        with self.assertRaises(ValueError):
            validate_capture(missing_required)

    def test_backend_rejects_unbalanced_journal_accounting(self):
        capture = journal_metrics().snapshot()
        broken = deepcopy(capture)
        broken["stages"]["journal"]["counters"]["eligible"] += 1
        with self.assertRaises(ValueError):
            validate_capture(broken)
        overpersisted = deepcopy(capture)
        overpersisted["stages"]["journal"]["counters"]["persisted"] = 9
        with self.assertRaises(ValueError):
            validate_capture(overpersisted)
        misplaced = deepcopy(capture)
        misplaced["stages"]["dsp"]["storage"] = capture["stages"]["journal"]["storage"]
        with self.assertRaises(ValueError):
            validate_capture(misplaced)

    def test_wire_schema_and_prometheus_export(self):
        metrics = journal_metrics()
        app = create_app(diagnostics=Diagnostics(expected_producer=True), allowed_origins=("*",))
        payload = {"sequence": 1, "capture": metrics.snapshot(),
                   "resources": {"cpu_seconds": 1.0, "peak_rss_bytes": 1, "temperature_celsius": None,
                                 "throttling_mask": None}}
        with TestClient(app, client=("127.0.0.1", 1)) as client:
            self.assertEqual(client.post("/api/diagnostics", json=payload).status_code, 204)
            text = client.get("/metrics").text
        for line in (
            'netradar_journal_persisted_total{source="rf"} 7',
            'netradar_journal_dropped_queue_full_total{source="rf"} 2',
            'netradar_journal_queue_high_water{source="rf"} 1',
            'netradar_journal_disk_bytes{source="rf"} 1234',
            'netradar_journal_writer_state{source="rf",state="healthy"} 1',
            "netradar_journal_latency_seconds_count",
        ):
            self.assertIn(line, text)
        self.assertNotIn("icao=", text)

    def test_prometheus_without_journal_has_no_journal_series(self):
        report_capture = FunnelMetrics("rf").snapshot()
        report = {
            "backend": {"accepted": 0, "rejected": 0, "subscriber_count": 0},
            "heartbeat_age_seconds": None, "resources": {}, "receiver_state": "receiving",
            "capture": report_capture, "queue": {}, "last_iq_at_unix_ms": None,
            "last_valid_crc_at_unix_ms": None,
        }
        self.assertNotIn("netradar_journal", prometheus(report))


if __name__ == "__main__":
    unittest.main()
