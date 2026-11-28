"""Persistent, bounded metrics history kept by the station monitor (no SDR, no network)."""
import json
from pathlib import Path
import tempfile
import unittest

from netradar.backend.diagnostics import Diagnostics
from netradar.metrics import FunnelMetrics
from tools.metrics_history import (
    MAX_AIRCRAFT_PER_SNAPSHOT, SCHEMA, HostSampler, MetricsRecorder, compact_diagnostics, load_snapshots,
)
from tools.station_monitor import StationMonitor

DAY = 86_400.0
START = 1_764_000_000.0  # 2025-11-24T16:00:00Z


def diagnostics_report(samples=2_000_000):
    metrics = FunnelMetrics("rf", capture_id="cap-1", sample_rate_hz=2_000_000)
    metrics.observe("acquisition", counters={"rf_bytes": 2 * samples, "complex_samples": samples},
                    duration_ns=1000)
    metrics.observe("decoder", counters={"frames": 5, "crc_clean": 4, "crc_rejected": 1},
                    valid_icao="ABC123", icao_sample_index=10)
    metrics.observe_queue(depth=1, capacity=64)
    report = Diagnostics(clock=lambda: 1.0).report(None, 0, {"tracked": 2, "evicted": 0})
    report["capture"] = metrics.snapshot()
    return report


def aircraft(icao, sequence, *, lat=None, age_ms=None, stream="s1"):
    return {"icao": icao, "stream_id": stream, "stream_sequence": sequence, "latitude": lat,
            "longitude": None if lat is None else 29.0, "altitude_ft": 30000, "position_age_ms": age_ms,
            "position_source": "barometric" if lat is not None else None}


class FakeHost:
    def sample(self):
        return {"cpu_percent": 12.5}


class Clock:
    def __init__(self, now=START):
        self.now = now
        self.mono = 100.0

    def wall(self):
        return self.now

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.now += seconds
        self.mono += seconds


class RecorderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "metrics"
        self.clock = Clock()
        self.responses = {"diag": diagnostics_report(), "aircraft": []}

    def recorder(self, **kwargs):
        def fetch(url):
            return self.responses["diag" if url.endswith("diagnostics") else "aircraft"]
        return MetricsRecorder(self.dir, fetch_json=fetch, host=FakeHost(), clock=self.clock.wall,
                               monotonic=self.clock.monotonic, **kwargs)

    def test_snapshot_is_compact_and_round_trips(self):
        recorder = self.recorder()
        snapshot = recorder.record(boot_id="boot-1", clock_synced=True)
        self.assertEqual(snapshot["schema"], SCHEMA)
        capture = snapshot["diagnostics"]["capture"]
        self.assertEqual(capture["counters"]["acquisition"]["complex_samples"], 2_000_000)
        self.assertEqual(capture["counters"]["decoder"]["crc_clean"], 4)
        self.assertEqual(capture["iq_queue"], {"depth": 1, "high_water": 1, "capacity": 64})
        self.assertEqual(capture["distinct_icao"]["60"], 1)
        self.assertEqual(set(capture["latency_ms"]), {
            "acquisition.consumer_chunk_latency", "acquisition.queue_dwell_latency",
            "dsp.latency", "decoder.latency", "delivery.latency"})
        self.assertIsNone(capture["latency_ms"]["decoder.latency"])  # no timed decoder operation
        self.assertEqual(snapshot["diagnostics"]["backend"]["aircraft_tracked"], 2)
        line = (self.dir / "metrics-20251124.jsonl").read_text()
        self.assertNotIn("buckets", line)  # histograms stay out of the long-term history
        self.assertLess(len(line), 4096)
        self.assertEqual(load_snapshots(self.dir), [json.loads(line)])

    def test_interval_gating(self):
        recorder = self.recorder(interval=60)
        self.assertIsNotNone(recorder.maybe_record(boot_id="b", clock_synced=True))
        self.clock.advance(30)
        self.assertIsNone(recorder.maybe_record(boot_id="b", clock_synced=True))
        self.clock.advance(30)
        second = recorder.maybe_record(boot_id="b", clock_synced=True)
        self.assertEqual(second["interval_seconds"], 60.0)
        self.assertEqual(len(load_snapshots(self.dir)), 2)

    def test_unreachable_backend_is_recorded_as_null(self):
        self.responses = {"diag": None, "aircraft": None}
        snapshot = self.recorder().record(boot_id="b", clock_synced=False)
        self.assertIsNone(snapshot["diagnostics"])
        self.assertEqual(snapshot["aircraft"], [])
        self.assertFalse(snapshot["clock_synced"])

    def test_aircraft_heard_since_previous_snapshot_with_only_fresh_positions(self):
        recorder = self.recorder(interval=60)
        self.responses["aircraft"] = [aircraft("AAA001", 1, lat=41.0, age_ms=5_000),
                                      aircraft("BBB002", 2)]
        first = recorder.record(boot_id="b", clock_synced=True)["aircraft"]
        self.assertEqual(first, [
            {"icao": "AAA001", "position": [41.0, 29.0, 30000], "position_source": "barometric"},
            {"icao": "BBB002", "position": None, "position_source": None},
        ])
        # AAA001 heard again but its position is 2 minutes old: identity only, not a fresh fix.
        self.responses["aircraft"] = [aircraft("AAA001", 3, lat=41.0, age_ms=120_000),
                                      aircraft("BBB002", 2)]
        self.clock.advance(60)
        second = recorder.record(boot_id="b", clock_synced=True)["aircraft"]
        self.assertEqual(second, [{"icao": "AAA001", "position": None, "position_source": None}])

    def test_backend_restart_resets_sequence_tracking(self):
        recorder = self.recorder()
        self.responses["aircraft"] = [aircraft("AAA001", 50)]
        recorder.record(boot_id="b", clock_synced=True)
        self.responses["aircraft"] = [aircraft("CCC003", 1, stream="s2")]
        self.clock.advance(60)
        self.assertEqual([a["icao"] for a in recorder.record(boot_id="b", clock_synced=True)["aircraft"]],
                         ["CCC003"])

    def test_aircraft_per_snapshot_is_capped(self):
        self.responses["aircraft"] = [aircraft(f"{n:06X}", n + 1) for n in range(MAX_AIRCRAFT_PER_SNAPSHOT + 5)]
        snapshot = self.recorder().record(boot_id="b", clock_synced=True)
        self.assertEqual(len(snapshot["aircraft"]), MAX_AIRCRAFT_PER_SNAPSHOT)
        self.assertTrue(snapshot["aircraft_truncated"])

    def test_retention_by_age_relative_to_newest_file(self):
        recorder = self.recorder(max_days=3)
        for _ in range(6):
            recorder.record(boot_id="b", clock_synced=True)
            self.clock.advance(DAY)
        names = [path.name for path in recorder.files()]
        self.assertEqual(names, ["metrics-20251127.jsonl", "metrics-20251128.jsonl", "metrics-20251129.jsonl"])
        # A clock that jumps back to 1970 must not wipe the history.
        self.clock.now = 0.0
        recorder.record(boot_id="b2", clock_synced=False)
        self.assertIn("metrics-20251129.jsonl", [path.name for path in recorder.files()])

    def test_retention_by_bytes_keeps_current_file(self):
        recorder = self.recorder(max_bytes=6_000)
        for _ in range(10):
            recorder.record(boot_id="b", clock_synced=True)
            self.clock.advance(DAY)
        files = recorder.files()
        self.assertLessEqual(sum(path.stat().st_size for path in files[:-1]), 6_000)
        self.assertEqual(files[-1].name, "metrics-20251203.jsonl")
        self.assertLess(len(files), 10)


class HostSamplerTest(unittest.TestCase):
    def test_reads_proc_and_sys(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "proc").mkdir()
            (root / "sys/class/thermal/thermal_zone0").mkdir(parents=True)
            (root / "proc/meminfo").write_text("MemTotal: 4000000 kB\nMemAvailable: 3000000 kB\n")
            (root / "proc/loadavg").write_text("0.52 0.40 0.30 1/200 999\n")
            (root / "sys/class/thermal/thermal_zone0/temp").write_text("55043\n")
            stat = root / "proc/stat"
            stat.write_text("cpu  100 0 100 800 0 0 0 0 0 0\n")
            host = HostSampler(root, proc=root / "proc", sys_root=root / "sys")
            self.assertIsNone(host.sample()["cpu_percent"])  # needs two readings
            stat.write_text("cpu  150 0 150 900 0 0 0 0 0 0\n")
            sample = host.sample()
            self.assertEqual(sample["cpu_percent"], 50.0)
            self.assertEqual(sample["mem_available_bytes"], 3_000_000 * 1024)
            self.assertEqual(sample["load1"], 0.52)
            self.assertEqual(sample["temperature_celsius"], 55.043)
            self.assertGreater(sample["disk_total_bytes"], 0)

    def test_missing_sources_are_null(self):
        with tempfile.TemporaryDirectory() as directory:
            sample = HostSampler(Path(directory) / "missing", proc=Path(directory), sys_root=Path(directory)).sample()
            self.assertEqual({key for key, value in sample.items() if value is not None}, set())


class MonitorIntegrationTest(unittest.TestCase):
    class Probe:
        def clock_synced(self): return True
        def network(self): return "ok"
        def uptime(self): return 1000.0
        def throttled(self): return None
        def receiver(self): return "ok"
        def boot_id(self): return "boot-xyz"

    def test_tick_records_and_survives_recorder_failure(self):
        calls = []

        class Recorder:
            def maybe_record(self, **kwargs):
                calls.append(kwargs)
                if len(calls) == 2:
                    raise RuntimeError("disk full")

        with tempfile.TemporaryDirectory() as directory:
            monitor = StationMonitor(Path(directory), self.Probe(), recorder=Recorder())
            monitor.tick()
            monitor.tick()  # failure is logged, the event log keeps working
            monitor.tick()
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], {"boot_id": "boot-xyz", "clock_synced": True})

    def test_compact_diagnostics_handles_missing_capture(self):
        report = Diagnostics(clock=lambda: 1.0).report(None, 0)
        compact = compact_diagnostics(report)
        self.assertIsNone(compact["capture"])
        self.assertEqual(compact["receiver_state"], "unknown")
        self.assertIsNone(compact_diagnostics(None))


if __name__ == "__main__":
    unittest.main()
