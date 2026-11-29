"""Differential benchmark (#14): records, matching, reference adapter, CLI and real-binary runs.

The real reference tests need the pinned binary built by
tools/build_reference_decoder.sh (or NETRADAR_REFERENCE_BIN). They are skipped
with an explicit reason when it is missing; set NETRADAR_REQUIRE_REFERENCE=1 to
turn that skip into a failure.
"""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import signal
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from netradar.decoder.decode import crc24
from tools.diffbench import matching as m
from tools.diffbench.__main__ import main as diffbench
from tools.diffbench.capture import load_capture
from tools.diffbench.process import run_bounded
from tools.diffbench.records import header, make_record
from tools.diffbench.reference import PROFILES, IncompatibleInput, ReferenceDecoder
from tools.diffbench.synthetic import write_capture

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "synthetic_adsb_2msps.cu8"
REFERENCE_BIN = Path(os.environ.get(
    "NETRADAR_REFERENCE_BIN", ROOT / ".netradar-run/reference/dump1090-mutability-v1.14/dump1090"))
A = "8D40621D58C382D690C8AC2863A7"
B = "8D40621D58C386435CC412692AD6"
C = "8D4840D6202CC371C32CE0576098"


def parity(data_hex: str) -> str:
    data = bytes.fromhex(data_hex)
    return (data + crc24(data + b"\0\0\0").to_bytes(3, "big")).hex().upper()


def flip(hex_: str, bit: int) -> str:
    width = len(hex_) * 4
    return f"{int(hex_, 16) ^ (1 << (width - 1 - bit)):0{len(hex_)}X}"


DF11 = parity("5D40621D")
TC31 = parity("8D4840D6F8230002004AB8")
DF18 = parity("9040621D58C382D690C8AC")
NOISE = "8DF3A5C11234567890ABCDEF0123"
SCENARIO = [  # (start sample, transmitted bytes)
    (10_000, A), (300_000, A), (600_000, A),       # identical repeated messages
    (900_000, flip(B, 60)),                        # 1-bit error, ICAO already heard clean
    (1_200_000, flip(C, 70)),                      # 1-bit error, ICAO never heard clean
    (1_500_000, flip(flip(A, 30), 80)),            # 2-bit error: unrecoverable
    (1_800_000, DF11), (2_100_000, TC31), (2_400_000, DF18),
    (2_700_000, NOISE),                            # CRC-invalid noise
]
SCENARIO_TRUTH = [  # frames a decoder could validly report
    {"sample_index": s, "hex": h} for s, h in (
        (10_000, A), (300_000, A), (600_000, A), (900_000, B), (1_200_000, C),
        (1_800_000, DF11), (2_100_000, TC31), (2_400_000, DF18))
]


def rec(hex_=A, index=0, seq=0, crc="clean", decoder="netradar", run="netradar", position=None):
    return make_record(decoder=decoder, run=run, capture_sha256="0" * 64, seq=seq, hex_=hex_, crc=crc,
                       corrected_bits=1 if crc == "corrected" else None, received_hex=None,
                       sample_index=index, timing="netradar_preamble_start" if index is not None else "unavailable",
                       position=position)


def run_cli(*args) -> tuple[int, str]:
    stderr = io.StringIO()
    with redirect_stderr(stderr):
        code = diffbench([str(a) for a in args])
    return code, stderr.getvalue()


def fake_reference(directory: Path, body: str, version: str = "v1.14") -> Path:
    """A stand-in executable for failure-path tests only (never for compatibility claims)."""
    path = directory / "fake-dump1090"
    path.write_text(f"#!{sys.executable}\nimport sys, time, os\n"
                    f"if '--help' in sys.argv:\n    print('| dump1090 ModeS Receiver  dump1090-mutability {version} |')\n"
                    f"    sys.exit(0)\n{body}\n")
    path.chmod(0o755)
    return path


class RecordTests(unittest.TestCase):
    def test_headers_distinguish_address_sources(self):
        self.assertEqual(header(A), (17, 11, "40621D", "aa_field"))
        self.assertEqual(header(DF11), (11, None, "40621D", "aa_field"))
        self.assertEqual(header(DF18)[0:3], (18, 11, "40621D"))
        self.assertEqual(header("20001838CA3804")[0], 4)
        self.assertEqual(header("20001838CA3804")[3], "parity_overlay")
        self.assertEqual(header("C0" + "0" * 26)[0], 24)

    def test_missing_metadata_is_null_not_zero(self):
        record = make_record(decoder="x", run="r", capture_sha256="0" * 64, seq=0, hex_=A, crc="clean",
                             corrected_bits=None, received_hex=None, sample_index=None, timing="unavailable")
        self.assertIsNone(record["sample_index"])
        self.assertIsNone(record["received_hex"])
        self.assertIsNone(record["signal"])
        overlay = make_record(decoder="x", run="r", capture_sha256="0" * 64, seq=0, hex_="20001838CA3804",
                              crc="parity_overlay", corrected_bits=None, received_hex=None,
                              sample_index=None, timing="unavailable")
        self.assertEqual((overlay["icao"], overlay["address_source"]), (None, "unavailable"))

    def test_inconsistent_provenance_is_rejected(self):
        with self.assertRaises(ValueError):
            make_record(
                decoder="x", run="r", capture_sha256="0", seq=0, hex_=A, crc="corrected", corrected_bits=None,
                received_hex=None, sample_index=0, timing="netradar_preamble_start")
        with self.assertRaises(ValueError):
            make_record(decoder="x", run="r", capture_sha256="0", seq=0, hex_=A, crc="clean", corrected_bits=None,
                        received_hex=None, sample_index=5, timing="unavailable")
        with self.assertRaises(ValueError):
            make_record(decoder="x", run="r", capture_sha256="0", seq=0, hex_=A[:20], crc="clean",
                        corrected_bits=None, received_hex=None, sample_index=None, timing="unavailable")


class MatchingTests(unittest.TestCase):
    def test_adjacent_reports_of_one_burst_collapse_but_repeats_do_not(self):
        records = [rec(A, 1000, 0), rec(A, 1001, 1), rec(A, 1239, 2), rec(A, 1240, 3), rec(A, 1_001_000, 4)]
        receptions = m.collapse(records)
        self.assertEqual([r["sample_index"] for r in receptions], [1000, 1240, 1_001_000])
        self.assertEqual([r["reports"] for r in receptions], [3, 1, 1])

    def test_clean_report_outranks_corrected_duplicate(self):
        (reception,) = m.collapse([rec(A, 50, 0, crc="corrected"), rec(A, 51, 1, crc="clean")])
        self.assertEqual(reception["crc"], "clean")

    def test_repeated_identical_messages_pair_in_time_order(self):
        netradar = m.collapse([rec(A, 0, 0), rec(A, 1_000_000, 1), rec(A, 2_000_000, 2)])
        reference = m.collapse([rec(A, 3, 0, decoder="ref"), rec(A, 2_000_002, 1, decoder="ref")])
        pairs, only_n, only_r = m.match_timed(netradar, reference, tolerance=8)
        self.assertEqual([(a["sample_index"], b["sample_index"]) for a, b in pairs], [(0, 3), (2_000_000, 2_000_002)])
        self.assertEqual([r["sample_index"] for r in only_n], [1_000_000])
        self.assertEqual(only_r, [])

    def test_offsets_beyond_tolerance_do_not_match(self):
        pairs, only_n, only_r = m.match_timed([rec(A, 100)], [rec(A, 109, decoder="ref")], tolerance=8)
        self.assertEqual((len(pairs), len(only_n), len(only_r)), (0, 1, 1))
        pairs, _, _ = m.match_timed([rec(A, 100)], [rec(A, 92, decoder="ref")], tolerance=8)
        self.assertEqual(len(pairs), 1)

    def test_same_burst_with_different_bytes_is_a_conflict_not_two_misses_explained(self):
        pairs, only_n, only_r = m.match_timed([rec(A, 500)], [rec(B, 501, decoder="ref")], tolerance=8)
        self.assertEqual(len(m.conflicts(only_n, only_r, 8)), 1)

    def test_multiset_counts_occurrences_without_identity(self):
        shared, extra_a, extra_b = m.match_multiset([rec(A, 0), rec(A, 5), rec(B, 9)], [rec(A, None)])
        self.assertEqual((shared, dict(extra_a), dict(extra_b)), (1, {A: 1, B: 1}, {}))

    def test_window_excludes_frames_the_reference_cannot_see(self):
        inside, outside = m.in_window(m.collapse([rec(A, 10), rec(B, 600_000)]), 524_024)
        self.assertEqual(([r["hex"] for r in inside], [r["hex"] for r in outside]), ([A], [B]))


SAMPLE_OUTPUT = """\
@00000000F0608d40621d58c382d690c8ac2863a7;
CRC: 000000
RSSI: -34.4 dBFS
Time: 5128.00us (phase: 0)
DF 17: ADS-B message.
  ICAO Address   : 40621d
    Latitude : 93000 (not decoded)
    Longitude: 51372 (not decoded)

@0000006DE3008d4840d6202cc371c32ce0576098;
CRC: 1ba882
No. of bit errors fixed: 1
Time: 600000.00us (phase: 0)

@0000000F06038d40621d58c386435cc412692ad6;
CRC: 000000
RSSI: -10.0 dBFS
    Global CPR decoding used.
    Latitude : 52.265780 (74158)
    Longitude: 3.938913 (50194)

*20001838ca3804;
CRC: 40621d
  ICAO Address   : 40621d

"""


class ReferenceParserTests(unittest.TestCase):
    def setUp(self):
        self.ref = ReferenceDecoder("dump1090-mutability", Path("/nonexistent"))

    def parse(self, text):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.txt"
            path.write_text(text)
            return self.ref.parse(path, run="fix", capture_sha256="0" * 64)

    def test_timestamps_corrections_signal_and_overlay_addresses(self):
        records, stats = self.parse(SAMPLE_OUTPUT)
        self.assertEqual(stats, {"messages": 4, "untimed": 2, "unparsed_headers": 0})
        first, fixed, odd_tick, overlay = records
        self.assertEqual((first["sample_index"], first["timing"]), (10_000, "mutability_12mhz_timestamp"))
        self.assertEqual(first["signal"]["unit"], "dBFS")
        self.assertIn("not calibrated RF power", first["signal"]["method"])
        self.assertIsNone(first["position"])
        self.assertEqual((fixed["crc"], fixed["corrected_bits"], fixed["received_hex"]), ("corrected", 1, None))
        self.assertEqual(fixed["sample_index"], 1_200_000)
        self.assertIsNone(fixed["signal"])  # not reported: null, not zero
        # A tick count that is not a whole 2 MS/s sample cannot be mapped: no invented index.
        self.assertEqual((odd_tick["sample_index"], odd_tick["timing"]), (None, "unavailable"))
        self.assertEqual(odd_tick["position"]["method"], "global_cpr")
        self.assertAlmostEqual(odd_tick["position"]["latitude"], 52.26578)
        self.assertEqual((overlay["df"], overlay["crc"], overlay["icao"], overlay["address_source"]),
                         (4, "parity_overlay", "40621D", "parity_overlay"))
        self.assertIsNone(overlay["sample_index"])

    def test_coverage_end_accounts_for_dropped_partial_buffer(self):
        capture = load_capture(FIXTURE)
        self.assertEqual(self.ref.coverage_end_sample(capture), 4 * 131072 - 256)

    def test_profiles_without_identical_input_support_are_explicit(self):
        capture = load_capture(FIXTURE)
        for name in ("dump1090-fa", "readsb"):
            with self.subTest(name=name), self.assertRaisesRegex(IncompatibleInput, "2400000"):
                ReferenceDecoder(name, Path("/nonexistent")).check_compatible(capture)
        self.assertIsNotNone(PROFILES["dump1090-fa"].incompatibility)


class ProcessTests(unittest.TestCase):
    def test_timeout_kills_the_whole_process_group(self):
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            child_pid = tmp / "grandchild.pid"
            script = (f"import os, subprocess, sys, time\n"
                      f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                      f"open({str(child_pid)!r}, 'w').write(str(p.pid))\ntime.sleep(60)\n")
            started = time.monotonic()
            result = run_bounded([sys.executable, "-c", script], stdout_path=tmp / "o", stderr_path=tmp / "e",
                                 timeout_seconds=1.0, cwd=tmp, env={"PATH": "/usr/bin:/bin"})
            self.assertLess(time.monotonic() - started, 10)
            self.assertTrue(result["timed_out"])
            self.assertFalse(result["ok"])
            self.assertEqual(result["terminated_by_signal"], signal.SIGTERM)
            grandchild = int(child_pid.read_text())
            for _ in range(100):
                try:
                    os.kill(grandchild, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.02)
            else:
                self.fail("grandchild survived the decoder timeout")

    def test_exit_status_and_stderr_are_captured(self):
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            result = run_bounded([sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(7)"],
                                 stdout_path=tmp / "o", stderr_path=tmp / "e", timeout_seconds=30,
                                 cwd=tmp, env={"PATH": "/usr/bin:/bin"})
            self.assertEqual((result["exit_code"], result["ok"], result["stderr_tail"]), (7, False, "boom"))
            self.assertGreaterEqual(result["peak_rss_bytes"], 1 << 20)


class CliFailureTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def report(self, out="out"):
        return json.loads((self.tmp / out / "report.json").read_text())

    def test_missing_reference_is_an_explicit_failure_not_synthetic_output(self):
        code, err = run_cli("--capture", FIXTURE, "--reference-bin", self.tmp / "absent", "--output-dir", self.tmp / "out")
        self.assertEqual(code, 4)
        report = self.report()
        self.assertEqual(report["status"], "incompatible_or_missing_reference")
        self.assertNotIn("comparison", report)

    def test_unpinned_reference_version_is_refused(self):
        fake = fake_reference(self.tmp, "sys.exit(0)", version="v1.13")
        code, _ = run_cli("--capture", FIXTURE, "--reference-bin", fake, "--output-dir", self.tmp / "out")
        self.assertEqual(code, 4)
        self.assertIn("pinned", self.report()["error"])

    def test_failed_reference_run_reports_exit_status(self):
        fake = fake_reference(self.tmp, "sys.stderr.write('cannot open file'); sys.exit(1)")
        code, _ = run_cli("--capture", FIXTURE, "--reference-bin", fake, "--output-dir", self.tmp / "out",
                          "--reference-modes", "nofix")
        self.assertEqual(code, 3)
        report = self.report()
        self.assertEqual(report["status"], "decoder_run_failed")
        run = report["performance"]["reference_nofix"]
        self.assertEqual((run["exit_code"], run["stderr_tail"]), (1, "cannot open file"))
        self.assertNotIn("comparison", report)

    def test_reference_timeout_is_bounded(self):
        fake = fake_reference(self.tmp, "time.sleep(60)")
        started = time.monotonic()
        code, _ = run_cli("--capture", FIXTURE, "--reference-bin", fake, "--output-dir", self.tmp / "out",
                          "--reference-modes", "nofix", "--timeout-seconds", "5")
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(code, 3)
        self.assertTrue(self.report()["performance"]["reference_nofix"]["timed_out"])

    def test_untimed_reference_output_falls_back_to_labeled_multiset(self):
        fake = fake_reference(self.tmp, f"print('*{A.lower()};')\nprint('*{B.lower()};')")
        code, _ = run_cli("--capture", FIXTURE, "--reference-bin", fake, "--output-dir", self.tmp / "out")
        self.assertEqual(code, 0)
        report = self.report()
        self.assertEqual(report["matching"]["used"], "multiset")
        detection = report["comparison"]["reference_nofix"]["df17_crc_clean_detection"]
        self.assertEqual(detection["method"], "aggregate_multiset")
        self.assertIn("does not prove", detection["limitation"])
        self.assertEqual(detection["shared_occurrences"], 2)

    def test_invalid_inputs_are_rejected(self):
        odd = self.tmp / "odd.cu8"
        odd.write_bytes(b"\x7f" * 3)
        bare = self.tmp / "bare.cu8"
        bare.write_bytes(b"\x7f" * 4096)
        wrong = self.tmp / "wrong.cu8"
        wrong.write_bytes(b"\x7f" * 4096)
        wrong.with_suffix(".json").write_text(json.dumps({"sample_format": "cs16", "sample_rate_hz": 2_000_000}))
        for path in (odd, bare, wrong, self.tmp / "missing.cu8"):
            with self.subTest(path=path.name):
                self.assertEqual(run_cli("--capture", path, "--output-dir", self.tmp / path.stem)[0], 2)
        self.assertEqual(run_cli("--capture", FIXTURE, "--sample-rate-hz", "2400000",
                                 "--output-dir", self.tmp / "contradiction")[0], 2)

    def test_rate_the_reference_cannot_read_is_incompatible(self):
        fast = self.tmp / "fast.cu8"
        fast.write_bytes(b"\x7f" * 4096)
        fast.with_suffix(".json").write_text(json.dumps({"sample_rate_hz": 2_400_000,
                                                         "center_frequency_hz": 1_090_000_000}))
        fake = fake_reference(self.tmp, "sys.exit(0)")
        code, _ = run_cli("--capture", fast, "--reference-bin", fake, "--output-dir", self.tmp / "out")
        self.assertEqual(code, 4)
        self.assertIn("2400000 S/s", self.report()["error"])
        code, _ = run_cli("--capture", FIXTURE, "--reference", "dump1090-fa", "--reference-bin", fake,
                          "--output-dir", self.tmp / "fa")
        self.assertEqual(code, 4)
        self.assertIn("identical-input comparison is impossible", self.report("fa")["error"])


def require_reference(test):
    if REFERENCE_BIN.is_file():
        return test
    reason = (f"pinned reference binary not built at {REFERENCE_BIN}; run tools/build_reference_decoder.sh")
    if os.environ.get("NETRADAR_REQUIRE_REFERENCE") == "1":
        def fail(self):
            self.fail(reason)
        return fail
    return unittest.skip(reason)(test)


class RealReferenceTests(unittest.TestCase):
    """Actual dump1090-mutability v1.14 runs on identical bytes (no mocks)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        cls.scenario = write_capture(cls.tmp / "scenario.cu8", SCENARIO, 3_000_000, truth=SCENARIO_TRUTH)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def bench(self, capture, out, *extra):
        code, err = run_cli("--capture", capture, "--reference-bin", REFERENCE_BIN, "--output-dir", self.tmp / out, *extra)
        self.assertEqual(code, 0, err)
        return json.loads((self.tmp / out / "report.json").read_text())

    @require_reference
    def test_seven_frame_fixture(self):
        report = self.bench(FIXTURE, "fixture")
        self.assertEqual(report["input_mode"], "identical_bytes")
        self.assertTrue(report["capture_unchanged"])
        self.assertEqual(report["reference"]["identity"]["reported_version"], "v1.14")
        comparison = report["comparison"]
        clean = comparison["reference_nofix"]["df17_crc_clean_detection"]
        self.assertEqual((clean["shared_receptions"], clean["netradar_only_receptions"],
                          clean["reference_only_receptions"]), (6, 0, 0))
        self.assertEqual(clean["timing_residual_reference_minus_netradar"]["max_samples"], 0)
        # The seventh frame lies in the reference's discarded partial buffer: excluded, not a miss.
        self.assertEqual(comparison["netradar"]["receptions_outside_window"], 1)
        truth = report["ground_truth"]
        self.assertEqual((truth["netradar"]["found"], truth["reference_nofix"]["found"]), (7, 6))
        self.assertEqual(truth["reference_nofix"]["evaluated_against"], 6)
        for name in ("netradar", "reference_nofix", "reference_fix"):
            perf = report["performance"][name]
            self.assertTrue(perf["ok"])
            self.assertGreater(perf["cpu_seconds"], 0)
            self.assertGreater(perf["peak_rss_bytes"], 0)

    @require_reference
    def test_scenarios_separate_detection_correction_and_protocol_coverage(self):
        report = self.bench(self.scenario, "scenario")
        nofix = report["comparison"]["reference_nofix"]
        clean = nofix["df17_crc_clean_detection"]
        # Three repeats of A plus the TC31 frame: identical, repeated and unsupported-TC frames all match.
        self.assertEqual((clean["shared_receptions"], clean["netradar_only_receptions"],
                          clean["reference_only_receptions"]), (4, 0, 0))
        self.assertEqual(clean["type_codes"]["shared"], {"11": 3, "31": 1})
        coverage = nofix["protocol_coverage"]
        self.assertEqual(coverage["reference_receptions_by_df"], {"11": 1, "17": 4, "18": 1})
        self.assertEqual(coverage["reference_non_df17_receptions"], 2)
        fix = report["comparison"]["reference_fix"]["df17_with_correction"]
        self.assertEqual((fix["shared_receptions"], fix["netradar_only_receptions"],
                          fix["reference_only_receptions"]), (5, 0, 1))
        self.assertEqual(fix["shared_by_crc_status"], {"netradar_clean/reference_clean": 4,
                                                       "netradar_corrected/reference_corrected": 1})
        # NetRadar only repairs an ICAO it already heard clean; the reference repairs C anyway.
        (only,) = fix["examples"]["reference_only"]
        self.assertEqual((only["hex"], only["crc"], only["sample_index"]), (C, "corrected", 1_200_000))
        self.assertEqual((fix["netradar_corrected_receptions"], fix["reference_corrected_receptions"]), (1, 2))
        # Neither decoder validates the two-bit error or the noise burst.
        for row in report["ground_truth"].values():
            if isinstance(row, dict):
                self.assertEqual(row["extra_receptions"], 0)
        self.assertEqual(report["ground_truth"]["netradar"]["missed_by_df"], {"11": 1, "17": 1, "18": 1})

    @require_reference
    def test_report_is_reproducible(self):
        first = self.bench(self.scenario, "repeat-1")
        second = self.bench(self.scenario, "repeat-2")
        self.assertEqual(first["comparison_digest"], second["comparison_digest"])
        self.assertEqual(first["comparison"], second["comparison"])
        self.assertEqual(first["capture"]["sha256"], second["capture"]["sha256"])


if __name__ == "__main__":
    unittest.main()
