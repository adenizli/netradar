"""Soak acceptance report from synthetic station records (no SDR, no 24 h wait)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.metrics_history import SCHEMA
from tools.soak_report import evaluate, haversine_km, main, markdown

ROOT = Path(__file__).resolve().parents[1]
T0 = 1_764_000_000.0
RATE = 2_000_000


def snapshot(at, *, capture="cap-1", elapsed, dropped=0, gaps=0, state="receiving", rss=40_000_000,
             backend_rss=60_000_000, boot="boot-1", aircraft=(), crc=0, diagnostics=True):
    samples = int(elapsed * RATE)
    diag = None
    if diagnostics:
        diag = {
            "receiver_state": state, "heartbeat_age_seconds": 0.5,
            "build": {"commit": "a" * 40, "ref": "stable", "dirty": False},
            "supervisor": {"state": "running", "restarts_total": 0},
            "backend": {"aircraft_tracked": 10, "aircraft_evicted": 0},
            "producer_resources": {"rss_bytes": rss, "throttling_mask": 0},
            "backend_resources": {"rss_bytes": backend_rss},
            "capture": {
                "capture_id": capture, "source": "rf", "run_status": "running", "elapsed_seconds": elapsed,
                "sample_rate_hz": RATE,
                "counters": {
                    "acquisition": {"complex_samples": samples, "emitted_samples": samples - dropped,
                                    "queue_drop_events": int(bool(dropped)), "queue_dropped_samples": dropped},
                    "dsp": {"samples": samples - dropped, "chunk_gaps": gaps, "gap_samples": 0,
                            "preamble_candidates": 10 * crc, "df17_prefixes": 2 * crc, "ppm_tied_rejects": 0,
                            "demodulated_frames": crc},
                    "decoder": {"frames": crc, "crc_clean": crc, "crc_corrected_one_bit": 0, "crc_rejected": 0,
                                "supported_df": crc, "unsupported_df": 0, "supported_tc": crc,
                                "unsupported_tc": 0, "decoded_events": crc, "cpr_successes": 0,
                                "cpr_failures": 0},
                    "delivery": {"accepted": crc, "rejected": 0, "undelivered": 0, "unconfirmed": 0},
                },
            },
        }
    return {"schema": SCHEMA, "at_unix": at, "monotonic": at - T0, "boot_id": boot, "clock_synced": True,
            "host": {"cpu_percent": 30.0, "temperature_celsius": 55.0, "disk_free_bytes": 10 << 30},
            "diagnostics": diag, "aircraft": list(aircraft)}


def run(snapshots, *, hours=24, restarts=(), faults=(), station=None, since=T0, until=None, deployments=()):
    until = until if until is not None else since + hours * 3600
    return evaluate(snapshots=snapshots, restarts=list(restarts), deployments=list(deployments),
                    events=[], faults=list(faults), since=since, until=until, required_seconds=hours * 3600,
                    interval=60.0, station=station)


def clean_day(minutes=24 * 60, **kwargs):
    return [snapshot(T0 + 60 * i, elapsed=60.0 * i + 1, crc=i, **kwargs) for i in range(minutes + 1)]


class GateTest(unittest.TestCase):
    def test_short_run_is_incomplete_never_pass(self):
        report = run(clean_day(120))
        self.assertEqual(report["verdict"], "INCOMPLETE")
        self.assertEqual(report["gates"]["duration"]["status"], "INCOMPLETE")
        # Zero drops in 2 h is evidence for 2 h only.
        self.assertEqual(report["gates"]["iq_sample_loss"]["status"], "INCOMPLETE")
        self.assertIn("0 samples dropped", report["gates"]["iq_sample_loss"]["detail"])

    def test_full_day_without_declared_fault_is_still_incomplete(self):
        report = run(clean_day())
        self.assertEqual(report["gates"]["duration"]["status"], "PASS")
        self.assertEqual(report["gates"]["fault_recovery"]["status"], "NOT_MEASURED")
        self.assertEqual(report["verdict"], "INCOMPLETE")

    def test_full_day_with_recovered_fault_passes(self):
        day = clean_day()
        fault_at = T0 + 3600
        # The receiver is down for two snapshots after the declared fault, then live again.
        for i in (61, 62):
            day[i]["diagnostics"]["receiver_state"] = "receiver_down"
        restart = {"at_unix": fault_at + 15, "exit_code": 2, "run_seconds": 3600}
        report = run(day, restarts=[restart], faults=[{"at_unix": fault_at, "label": "unplug"}])
        self.assertEqual(report["gates"]["unexplained_restarts"]["status"], "PASS")
        self.assertEqual(report["fault_recoveries"][0]["recovered_after_seconds"], 180.0)
        self.assertEqual(report["verdict"], "PASS", report["gates"])
        self.assertAlmostEqual(report["coverage"]["observed_seconds"], 86_400, delta=1)
        self.assertLess(report["coverage"]["receiver_availability"], 1.0)

    def test_application_iq_drop_fails(self):
        day = clean_day(120)
        for item in day[60:]:
            item["diagnostics"]["capture"]["counters"]["acquisition"]["queue_dropped_samples"] = 8192
        report = run(day, hours=2)
        self.assertEqual(report["gates"]["iq_sample_loss"]["status"], "FAIL")
        self.assertEqual(report["counters"]["acquisition"]["queue_dropped_samples"], 8192)
        self.assertEqual(report["verdict"], "FAIL")

    def test_restart_without_declared_fault_fails(self):
        report = run(clean_day(120), hours=2, restarts=[{"at_unix": T0 + 600, "exit_code": 2, "run_seconds": 600}])
        self.assertEqual(report["gates"]["unexplained_restarts"]["status"], "FAIL")

    def test_zero_drops_without_enough_evidence_is_not_a_pass(self):
        day = clean_day()
        for item in day[120:]:
            item["diagnostics"] = None  # backend unreachable: no counters for most of the day
        report = run(day)
        self.assertEqual(report["gates"]["iq_sample_loss"]["status"], "INCOMPLETE")
        self.assertNotEqual(report["verdict"], "PASS")

    def test_revision_change_or_deployment_breaks_the_pin(self):
        day = clean_day(120)
        for item in day[60:]:
            item["diagnostics"]["build"] = {"commit": "b" * 40, "ref": "stable", "dirty": False}
        self.assertEqual(run(day, hours=2)["gates"]["pinned_revision"]["status"], "FAIL")
        deployed = run(clean_day(120), hours=2,
                       deployments=[{"at_unix": T0 + 600, "result": "deployed", "to": "c" * 40}])
        self.assertEqual(deployed["gates"]["pinned_revision"]["status"], "FAIL")
        self.assertEqual(run(clean_day(120), hours=2)["gates"]["pinned_revision"]["status"], "PASS")

    def passing_day(self, start_offset=0.0, mutate=None, restarts=()):
        day = [snapshot(T0 + start_offset + 60 * i, elapsed=60.0 * i + 1, crc=i) for i in range(24 * 60 + 1)]
        if mutate:
            mutate(day)
        fault_at = T0 + 3600
        return run(day, restarts=list(restarts), faults=[{"at_unix": fault_at, "label": "unplug"}])

    def test_snapshots_offset_from_window_edges_can_still_pass(self):
        for offset in (1, 30, 59):
            with self.subTest(offset=offset):
                report = self.passing_day(offset)
                self.assertEqual(report["gates"]["duration"]["status"], "PASS", report["gates"]["duration"])
                self.assertEqual(report["verdict"], "PASS", report["gates"])

    def test_upstream_sample_shortfall_fails(self):
        def half_rate(day):
            for item in day:
                counters = item["diagnostics"]["capture"]["counters"]
                for stage, key in (("acquisition", "complex_samples"), ("acquisition", "emitted_samples"),
                                   ("dsp", "samples")):
                    counters[stage][key] //= 2
        report = self.passing_day(mutate=half_rate)
        self.assertEqual(report["gates"]["acquisition_throughput"]["status"], "FAIL")
        self.assertEqual(report["verdict"], "FAIL")

    def test_receiver_unavailable_outside_fault_windows_fails(self):
        def stalled(day):
            for item in day[::2]:
                item["diagnostics"]["receiver_state"] = "receiver_silent"
        report = self.passing_day(mutate=stalled)
        self.assertEqual(report["gates"]["receiver_availability"]["status"], "FAIL")
        self.assertEqual(report["verdict"], "FAIL")

    def test_delivery_losses_fail(self):
        def lossy(day):
            for item in day[100:]:
                item["diagnostics"]["capture"]["counters"]["delivery"]["undelivered"] = 5
        report = self.passing_day(mutate=lossy)
        self.assertEqual(report["gates"]["delivery_losses"]["status"], "FAIL")

    def test_whole_service_restart_without_log_line_is_unexplained(self):
        def replaced(day):
            for i, item in enumerate(day[700:]):  # a new capture mid-run, no supervisor log entry
                capture = item["diagnostics"]["capture"]
                capture["capture_id"] = "cap-2"
                capture["elapsed_seconds"] = 60.0 * i + 5
        report = self.passing_day(mutate=replaced)
        self.assertEqual(len(report["service_restarts_unix"]), 1)
        self.assertEqual(report["gates"]["unexplained_restarts"]["status"], "FAIL")
        # The same capture change right after a logged supervisor restart is that restart.
        logged = self.passing_day(mutate=replaced, restarts=[{"at_unix": T0 + 700 * 60 - 60, "exit_code": 2,
                                                              "run_seconds": 600}])
        self.assertEqual(logged["service_restarts_unix"], [])

    def test_memory_growth_fails(self):
        day = [snapshot(T0 + 60 * i, elapsed=60.0 * i + 1, rss=40_000_000 + 200_000 * i) for i in range(121)]
        report = run(day, hours=2)
        self.assertEqual(report["gates"]["bounded_memory_storage"]["status"], "FAIL")
        self.assertGreater(report["resources"]["producer_rss_bytes"]["growth"], 0.25)


class CounterTest(unittest.TestCase):
    def test_counts_across_captures_with_correct_baselines(self):
        before = snapshot(T0 - 60, capture="old", elapsed=1000.0, crc=500)
        inside = [snapshot(T0 + 60 * i, capture="old", elapsed=1060.0 + 60 * i, crc=510 + i) for i in range(3)]
        # A new capture starts inside the window: its counters count from zero.
        restarted = [snapshot(T0 + 300 + 60 * i, capture="new", elapsed=30.0 + 60 * i, crc=7 + i) for i in range(2)]
        snapshots = [before, *inside, *restarted]
        report = evaluate(snapshots=snapshots[1:], restarts=[], deployments=[], events=[],
                          faults=[], since=T0, until=T0 + 600, required_seconds=600, interval=60.0)
        decoder = report["counters"]["decoder"]
        self.assertEqual(decoder["crc_clean"], (512 - 510) + 8)  # baseline for "old", zero for "new"
        expected = (1180.0 - 1060.0 + 90.0) * RATE
        self.assertAlmostEqual(report["counters"]["expected_samples"], expected)

    def test_capture_running_before_the_window_is_not_counted_from_zero(self):
        # The monitor was installed after the receiver started: no earlier snapshots exist.
        inside = [snapshot(T0 + 60 * i, capture="old", elapsed=5000.0 + 60 * i, crc=900 + i) for i in range(3)]
        report = evaluate(snapshots=inside, restarts=[], deployments=[], events=[], faults=[], since=T0,
                          until=T0 + 180, required_seconds=180, interval=60.0)
        self.assertEqual(report["counters"]["decoder"]["crc_clean"], 2)

    def test_gaps_use_monotonic_time_within_a_boot(self):
        snapshots = [snapshot(T0 + 60 * i, elapsed=60.0 * i + 1) for i in range(4)]
        snapshots[2]["at_unix"] += 3600  # NTP stepped the wall clock forward
        snapshots[3]["at_unix"] += 3600
        snapshots[2]["clock_synced"] = False
        report = run(snapshots, hours=1, until=T0 + 7200)
        self.assertEqual([g for g in report["coverage"]["telemetry_gaps"] if not g["reboot"]
                          and g["from_unix"] != snapshots[-1]["at_unix"]], [])
        self.assertEqual(report["coverage"]["observed_seconds"], 180.0)
        self.assertEqual(report["coverage"]["snapshots_with_unsynced_clock"], 1)

    def test_telemetry_gaps_and_reboots(self):
        snapshots = [snapshot(T0, elapsed=1), snapshot(T0 + 60, elapsed=61),
                     snapshot(T0 + 900, elapsed=1, capture="cap-2", boot="boot-2"),
                     snapshot(T0 + 960, elapsed=61, capture="cap-2", boot="boot-2", diagnostics=False)]
        report = run(snapshots, hours=1, until=T0 + 960)
        gaps = report["coverage"]["telemetry_gaps"]
        self.assertEqual(len(gaps), 1)
        self.assertTrue(gaps[0]["reboot"])
        self.assertEqual(report["coverage"]["snapshots_without_diagnostics"], 1)
        self.assertEqual(report["coverage"]["observed_seconds"], 120.0)


class CoverageTest(unittest.TestCase):
    def test_range_sectors_altitudes_and_resolution(self):
        station = (41.0, 29.0)
        north = {"icao": "AAA001", "position": [41.5, 29.0, 35000], "position_source": "barometric"}
        # Initial bearing ~115°; due east at the same latitude would be ~89.8° (60–90° sector).
        east = {"icao": "BBB002", "position": [40.8, 29.6, 8000], "position_source": "barometric"}
        unpositioned = {"icao": "CCC003", "position": None, "position_source": None}
        snapshots = [snapshot(T0, elapsed=1, aircraft=[north, unpositioned]),
                     snapshot(T0 + 60, elapsed=61, aircraft=[east])]
        aircraft = run(snapshots, hours=1, station=station)["aircraft"]
        self.assertEqual((aircraft["unique_icao"], aircraft["positioned_icao"]), (3, 2))
        self.assertAlmostEqual(aircraft["position_resolution_rate"], 2 / 3, places=3)
        rng = aircraft["range"]
        north_km = haversine_km(41.0, 29.0, 41.5, 29.0)
        self.assertAlmostEqual(north_km, 55.6, delta=0.2)
        self.assertEqual(rng["sectors_deg"]["0"]["max_km"], round(north_km, 1))
        self.assertEqual(rng["sectors_deg"]["90"]["samples"], 1)
        self.assertEqual(rng["altitude_bins"]["≥30k ft"]["samples"], 1)
        self.assertEqual(rng["altitude_bins"]["<10k ft"]["samples"], 1)
        self.assertEqual(rng["sectors_deg"]["180"]["max_km"], None)  # no data is not zero range

    def test_no_station_means_no_range(self):
        aircraft = run(clean_day(5), hours=1)["aircraft"]
        self.assertIsNone(aircraft["range"])
        self.assertIn("Range not computed", markdown(run(clean_day(5), hours=1)))


class CommandLineTest(unittest.TestCase):
    def test_cli_writes_reports_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metrics = root / "logs" / "metrics"
            metrics.mkdir(parents=True)
            with (metrics / "metrics-20251124.jsonl").open("w") as handle:
                for item in clean_day(30):
                    handle.write(json.dumps(item) + "\n")
                handle.write("not json\n")
            meta = root / "meta.json"
            meta.write_text(json.dumps({"started_at_unix": T0, "hours": 24, "faults": [],
                                        "config": {"gain_db": "33.8"}}))
            out = root / "out"
            code = main(["--meta", str(meta), "--log-dir", str(root / "logs"), "--state-dir", str(root / "state"),
                         "--until", str(T0 + 1800), "--out-dir", str(out)])
            self.assertEqual(code, 3)  # INCOMPLETE
            report = json.loads((out / "report.json").read_text())
            self.assertEqual(report["coverage"]["snapshots"], 31)
            text = (out / "report.md").read_text()
            self.assertIn("INCOMPLETE", text)
            self.assertIn("`gain_db=33.8`", text)

    def test_soak_script_records_faults(self):
        with tempfile.TemporaryDirectory() as directory:
            soak = Path(directory) / "soak" / "20251124T000000Z"
            soak.mkdir(parents=True)
            (soak / "meta.json").write_text(json.dumps({"started_at_unix": T0, "hours": 24, "commit": "a" * 40,
                                                        "faults": []}))
            os.symlink(soak.name, Path(directory) / "soak" / "current")
            env = {**os.environ, "NETRADAR_LOG_DIR": directory}
            subprocess.run(["bash", str(ROOT / "scripts" / "soak.sh"), "fault", "unplug dongle"],
                           env=env, check=True, capture_output=True, text=True)
            faults = json.loads((soak / "meta.json").read_text())["faults"]
            self.assertEqual([f["label"] for f in faults], ["unplug dongle"])
            status = subprocess.run(["bash", str(ROOT / "scripts" / "soak.sh"), "status"], env=env,
                                    check=True, capture_output=True, text=True)
            self.assertIn("1 bildirilmiş hata", status.stdout)


if __name__ == "__main__":
    unittest.main()
