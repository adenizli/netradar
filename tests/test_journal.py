"""Validated-frame journal: placement, accounting, failures, rotation, retention, recovery."""
import errno
import gzip
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import tracemalloc
import unittest

from netradar.contracts import ModeSFrame
from netradar.decoder.decode import ADSBDecoder
from netradar.journal import (
    SCHEMA, FrameJournal, JournalConfig, ReadStats, config_id, default_journal_dir, iter_records,
)
from netradar.metrics import FunnelMetrics
from tests.test_validated_frames import CLEAN, UNSUPPORTED_TC, flip

ROOT = Path(__file__).resolve().parents[1]
logging.getLogger("netradar.journal").setLevel(logging.CRITICAL)


def validated_frames(count, *, start=0):
    """``count`` validated frames from one decoder, as the journal receives them."""
    seen = []
    decoder = ADSBDecoder(capture_id="cap", validated_sink=seen.append)
    for index in range(start, start + count):
        decoder.decode(ModeSFrame(hex=CLEAN, sample_index=index * 1000, source="replay"))
    return seen


def balanced(test, counts):
    test.assertEqual(counts["eligible"], counts["enqueued"] + counts["dropped_queue_full"]
                     + counts["dropped_writer_unavailable"])
    test.assertEqual(counts["enqueued"], counts["persisted"] + counts["pending"]
                     + counts["dropped_write_failed"] + counts["dropped_shutdown"])


def all_bytes(directory):
    return sum(path.stat().st_size for path in Path(directory).iterdir() if path.is_file())


class Gate:
    """An injectable write that blocks until released (a stalled disk)."""

    def __init__(self):
        self.release = threading.Event()
        self.entered = threading.Event()

    def __call__(self, fd, data):
        self.entered.set()
        self.release.wait()
        return os.write(fd, data)


class JournalTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.dir = Path(self._tmp.name) / "journal"
        self.journals = []

    def tearDown(self):
        for journal in self.journals:
            journal.close(timeout=1)
        os.chmod(self._tmp.name, 0o700)
        if self.dir.exists():
            os.chmod(self.dir, 0o700)
        self._tmp.cleanup()

    def journal(self, metrics=None, **kwargs):
        options = dict(max_bytes=4 * 2**20, segment_bytes=2**20, flush_interval_seconds=0.02)
        options.update({key: value for key, value in kwargs.items() if key in JournalConfig.__dataclass_fields__})
        extra = {key: value for key, value in kwargs.items() if key not in JournalConfig.__dataclass_fields__}
        journal = FrameJournal(JournalConfig(self.dir, **options), capture_id="cap",
                               receiver_config={"input": "test"}, metrics=metrics,
                               decoder_revision={"commit": "abc123", "dirty": False, "source": "test"}, **extra)
        self.journals.append(journal)
        return journal

    def records(self, stats=None):
        return [record for record in iter_records(self.dir, stats) if record["kind"] == "frame"]

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                self.fail("condition not reached")
            time.sleep(0.005)


class PlacementTests(JournalTestCase):
    def test_journal_keeps_clean_corrected_and_unsupported_but_never_noise(self):
        journal = self.journal()
        decoder = ADSBDecoder(capture_id="cap", validated_sink=journal.submit)
        received = flip(CLEAN, 60)
        frames = [CLEAN, flip(flip(CLEAN, 40), 77), received, UNSUPPORTED_TC[31], UNSUPPORTED_TC[28],
                  "5D40621D00000000000000000000"]
        events = []
        for index, hex_ in enumerate(frames):
            events += decoder.decode(ModeSFrame(hex=hex_, sample_index=index * 500, source="replay"))
        summary = journal.close()
        records = self.records()
        self.assertEqual(summary["persisted"], 4)
        self.assertEqual([(r["sample_index"], r["validation"], r["tc"]) for r in records], [
            (0, "crc24_clean", 11), (1000, "crc24_single_bit_corrected", 11),
            (1500, "crc24_clean", 31), (2000, "crc24_clean", 28)])
        self.assertEqual(len(events), 2)  # unsupported type codes produce no events
        corrected = records[1]
        self.assertEqual((corrected["received_hex"], corrected["hex"], corrected["corrected_bit"]),
                         (received, CLEAN, 60))
        for record in records:
            self.assertEqual(record["schema"], SCHEMA)
            self.assertEqual((record["icao"], record["address_source"]), (record["hex"][2:8], "aa_field"))
            self.assertIsNone(record["observed_at_unix_ms"])
            self.assertEqual(record["observed_at_source"], "unavailable")
            self.assertIsNone(record["signal"])
            self.assertEqual(record["config_id"], config_id({"input": "test"}))
            self.assertEqual(record["decoder_revision"], "abc123")
        self.assertEqual([r["seq"] for r in records], [0, 1, 2, 3])

    def test_measured_capture_anchor_is_kept_with_its_provenance(self):
        journal = self.journal()
        decoder = ADSBDecoder(capture_id="cap", validated_sink=journal.submit)
        decoder.decode(ModeSFrame(hex=CLEAN, sample_index=0, source="rf", observed_at_unix_ms=1_700_000_000_000))
        journal.close()
        record = self.records()[0]
        self.assertEqual((record["observed_at_unix_ms"], record["observed_at_source"], record["source"]),
                         (1_700_000_000_000, "capture_start_anchor", "rf"))

    def test_segment_header_carries_receiver_configuration(self):
        journal = self.journal()
        for frame in validated_frames(3):
            journal.submit(frame)
        journal.close()
        headers = [r for r in iter_records(self.dir) if r["kind"] == "segment"]
        self.assertEqual(len(headers), 1)
        self.assertEqual(headers[0]["receiver_config"], {"input": "test"})
        self.assertEqual(headers[0]["decoder_revision"]["commit"], "abc123")

    def test_default_directory_is_outside_the_checkout(self):
        self.assertNotIn(ROOT, default_journal_dir().resolve().parents)


class QueueAndFailureTests(JournalTestCase):
    def test_overflow_drops_newest_and_counts_without_blocking(self):
        gate = Gate()
        metrics = FunnelMetrics("replay", capture_id="cap")
        journal = self.journal(metrics, queue_records=50, batch_records=10, write=gate)
        frames = validated_frames(200)
        journal.submit(frames[0])
        gate.entered.wait(2)  # the writer is now stuck inside the first write
        started = time.monotonic()
        for frame in frames[1:]:
            journal.submit(frame)
        self.assertLess(time.monotonic() - started, 0.5)
        summary = journal.summary()
        self.assertEqual(summary["dropped_queue_full"], 199 - 50)
        self.assertEqual(summary["queue_high_water"], 50)
        gate.release.set()
        summary = journal.close()
        balanced(self, summary)
        self.assertEqual(summary["persisted"], 51)
        seqs = [r["seq"] for r in self.records()]
        self.assertEqual(seqs, list(range(51)))  # the newest frames were dropped
        counters = metrics.snapshot()["stages"]["journal"]["counters"]
        self.assertEqual({k: counters[k] for k in ("eligible", "persisted", "dropped_queue_full")},
                         {"eligible": 200, "persisted": 51, "dropped_queue_full": 149})

    def test_slow_disk_does_not_slow_submission_and_drains_completely(self):
        def slow(fd, data):
            time.sleep(0.02)
            return os.write(fd, data)
        journal = self.journal(write=slow, batch_records=16)
        frames = validated_frames(400)
        started = time.monotonic()
        for frame in frames:
            journal.submit(frame)
        self.assertLess(time.monotonic() - started, 0.25)
        summary = journal.close(timeout=10)
        balanced(self, summary)
        self.assertEqual((summary["persisted"], summary["pending"]), (400, 0))
        self.assertEqual(len(self.records()), 400)

    def test_disk_full_degrades_counts_and_recovers(self):
        failures = {"left": 2}

        def disk(fd, data):
            if failures["left"]:
                failures["left"] -= 1
                raise OSError(errno.ENOSPC, "No space left on device")
            return os.write(fd, data)
        metrics = FunnelMetrics("replay", capture_id="cap")
        journal = self.journal(metrics, write=disk, batch_records=5)
        journal._backoff = 0.01
        frames = validated_frames(30)
        for frame in frames[:10]:
            journal.submit(frame)
        self.wait_for(lambda: journal.summary()["write_failures"] >= 1)
        self.assertEqual(journal.state, "degraded")
        self.assertIn("No space left", journal.last_error)
        self.wait_for(lambda: journal.pending() == 0)
        for frame in frames[10:]:
            journal.submit(frame)
        summary = journal.close()
        balanced(self, summary)
        self.assertGreaterEqual(summary["write_failures"], 1)
        self.assertGreater(summary["dropped_write_failed"], 0)
        self.assertEqual(summary["persisted"] + summary["dropped_write_failed"], 30)
        self.assertEqual(len(self.records()), summary["persisted"])
        storage = metrics.snapshot()["stages"]["journal"]["storage"]
        self.assertEqual(storage["state"], "closed")

    def test_partial_write_counts_only_complete_lines(self):
        calls = {"n": 0}

        def torn(fd, data):
            calls["n"] += 1
            if calls["n"] == 2:  # first data write after the header: a short write
                return os.write(fd, bytes(data[:len(data) // 2 + 3]))
            if calls["n"] == 3:  # the retry of the remainder fails
                raise OSError(errno.EIO, "I/O error")
            return os.write(fd, data)
        journal = self.journal(write=torn, batch_records=8)
        journal._backoff = 0.01
        for frame in validated_frames(8):
            journal.submit(frame)
        self.wait_for(lambda: journal.pending() == 0)
        for frame in validated_frames(4, start=8):
            journal.submit(frame)
        summary = journal.close()
        balanced(self, summary)
        stats = ReadStats()
        records = self.records(stats)
        self.assertEqual(stats.partial_trailing_lines, 1)
        self.assertEqual(len(records), summary["persisted"])
        self.assertEqual(summary["persisted"], 4 + 4)  # four complete lines survived the torn write
        self.assertEqual(len(list(self.dir.glob("frames-*"))), 2)  # never appended after a failure

    def test_writer_exception_is_contained(self):
        calls = {"n": 0}

        def buggy(fd, data):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("bug")
            return os.write(fd, data)
        journal = self.journal(write=buggy, batch_records=4)
        journal._backoff = 0.01
        for frame in validated_frames(4):
            journal.submit(frame)
        self.wait_for(lambda: journal.pending() == 0)
        for frame in validated_frames(4, start=4):
            journal.submit(frame)
        summary = journal.close()
        balanced(self, summary)
        self.assertEqual((summary["dropped_write_failed"], summary["persisted"]), (4, 4))
        self.assertIn("RuntimeError", summary["last_error"])

    def test_submit_never_raises(self):
        metrics = FunnelMetrics("replay", capture_id="cap")
        journal = self.journal(metrics)
        metrics.finish()
        journal.submit(validated_frames(1)[0])  # finished collector
        journal.submit(object())  # not a ValidatedFrame: dropped by the writer, counted
        summary = journal.close()
        balanced(self, summary)
        self.assertEqual((summary["persisted"], summary["dropped_write_failed"]), (1, 1))
        journal.submit(validated_frames(1)[0])  # after close
        self.assertEqual(journal.summary()["dropped_writer_unavailable"], 1)

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_permission_error_degrades_without_raising(self):
        self.dir.mkdir()
        os.chmod(self.dir, 0o500)
        journal = self.journal(queue_records=10)
        for frame in validated_frames(25):
            journal.submit(frame)
        self.wait_for(lambda: journal.summary()["write_failures"] >= 1)
        self.assertEqual(journal.state, "degraded")
        summary = journal.close(timeout=2)
        balanced(self, summary)
        self.assertEqual(summary["persisted"], 0)
        self.assertEqual(summary["dropped_writer_unavailable"] + summary["dropped_queue_full"], 15)

    def test_second_writer_on_the_same_directory_is_refused(self):
        first = self.journal()
        self.wait_for(lambda: first.state == "healthy")
        second = self.journal()
        second._backoff = 10
        self.wait_for(lambda: second.state == "degraded")
        for frame in validated_frames(5):
            first.submit(frame)
        self.assertEqual(first.close()["persisted"], 5)


class ShutdownAndMemoryTests(JournalTestCase):
    def test_graceful_drain_persists_everything_pending(self):
        journal = self.journal(flush_interval_seconds=10, batch_records=10_000)
        for frame in validated_frames(300):
            journal.submit(frame)
        self.assertEqual(journal.summary()["persisted"], 0)  # still lingering for a batch
        summary = journal.close(timeout=5)
        self.assertEqual((summary["persisted"], summary["dropped_shutdown"], summary["pending"]), (300, 0, 0))

    def test_stuck_disk_shutdown_is_bounded_and_accounted(self):
        gate = Gate()
        journal = self.journal(write=gate, batch_records=10)
        for frame in validated_frames(40):
            journal.submit(frame)
        gate.entered.wait(2)
        started = time.monotonic()
        summary = journal.close(timeout=0.2)
        self.assertLess(time.monotonic() - started, 1.0)
        balanced(self, summary)
        self.assertEqual(summary["dropped_shutdown"], 40)
        gate.release.set()
        time.sleep(0.05)
        self.assertEqual(journal.summary()["persisted"], 0)  # the abandoned batch is not recounted

    def test_memory_stays_bounded_under_sustained_input(self):
        gate = Gate()
        journal = self.journal(write=gate, queue_records=1000)
        frame = validated_frames(1)[0]
        journal.submit(frame)
        gate.entered.wait(2)
        tracemalloc.start()
        for _ in range(100_000):
            journal.submit(frame)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertLessEqual(journal.summary()["queue_high_water"], 1000)
        self.assertLess(peak, 2 * 2**20)
        gate.release.set()
        balanced(self, journal.close())


class StorageTests(JournalTestCase):
    def test_rotation_compresses_closed_segments_in_order(self):
        journal = self.journal(segment_bytes=64 * 1024, max_bytes=8 * 2**20, batch_records=50)
        for frame in validated_frames(1000):
            journal.submit(frame)
        summary = journal.close()
        self.assertGreaterEqual(summary["rotations"], 5)
        compressed = list(self.dir.glob("frames-*.jsonl.gz"))
        self.assertEqual(len(compressed), summary["rotations"])
        self.assertEqual([r["seq"] for r in self.records()], list(range(1000)))
        with gzip.open(compressed[0]) as handle:
            self.assertTrue(handle.read().endswith(b"\n"))

    def test_byte_budget_counts_every_file(self):
        self.dir.mkdir()
        (self.dir / "operator-notes.txt").write_bytes(b"x" * 50_000)
        journal = self.journal(segment_bytes=64 * 1024, max_bytes=256 * 1024, batch_records=50,
                               compress=False)
        for frame in validated_frames(3000):
            journal.submit(frame)
        summary = journal.close()
        self.assertGreater(summary["retention_deletions"], 0)
        self.assertLessEqual(all_bytes(self.dir), 256 * 1024)
        seqs = [r["seq"] for r in self.records()]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(seqs[-1], 2999)  # the oldest data was deleted, the newest kept
        self.assertTrue((self.dir / "operator-notes.txt").exists())

    def test_age_retention_and_backwards_clock(self):
        self.dir.mkdir()
        now = time.time()
        old = self.dir / "frames-0000000000001-1-000001.jsonl.gz"
        future = self.dir / "frames-0000000000002-1-000001.jsonl.gz"
        for path, mtime in ((old, now - 25 * 3600), (future, now + 3600)):
            with gzip.open(path, "wb") as handle:
                handle.write(b"")
            os.utime(path, (mtime, mtime))
        journal = self.journal()
        self.wait_for(lambda: journal.state == "healthy")
        self.assertFalse(old.exists())
        self.assertTrue(future.exists())  # negative age is treated as zero
        self.assertEqual(journal.close()["retention_deletions"], 1)

    def test_restart_recovers_crashed_segments_and_never_appends(self):
        self.dir.mkdir()
        record = json.dumps({"schema": SCHEMA, "kind": "frame", "seq": 0}, separators=(",", ":"))
        crashed = self.dir / "frames-0000000000010-1-000001.jsonl"
        crashed.write_text(record + "\n" + record[:20])  # torn trailing line
        done = self.dir / "frames-0000000000011-1-000002.jsonl"
        done.write_text(record + "\n")
        with gzip.open(done.with_name(done.name + ".gz"), "wb") as handle:
            handle.write((record + "\n").encode())
        (self.dir / "frames-0000000000012-1-000003.jsonl.gz.tmp").write_bytes(b"half")
        journal = self.journal()
        self.wait_for(lambda: journal.state == "healthy")
        for frame in validated_frames(2):
            journal.submit(frame)
        journal.close()
        names = sorted(path.name for path in self.dir.glob("frames-*"))
        self.assertEqual(names[:2], ["frames-0000000000010-1-000001.jsonl.gz",
                                     "frames-0000000000011-1-000002.jsonl.gz"])
        self.assertEqual(len(names), 3)
        self.assertTrue(names[2].endswith(".jsonl"))  # this process's own new segment
        self.assertEqual((journal.recovered_temp_files, journal.recovered_partial_bytes), (1, 20))
        stats = ReadStats()
        self.assertEqual(len(self.records(stats)), 4)
        self.assertEqual(stats.partial_trailing_lines, 0)

    def test_reader_skips_partial_corrupt_and_unsupported_records(self):
        self.dir.mkdir()
        good = json.dumps({"schema": SCHEMA, "kind": "frame", "seq": 1})
        future = json.dumps({"schema": "netradar.frame-journal/2", "kind": "frame", "seq": 2})
        (self.dir / "frames-0000000000001-1-000001.jsonl").write_text(
            "\n".join([good, "{not json", future, "[1]", good]) + "\n" + good[:10])
        stats = ReadStats()
        self.assertEqual(len(self.records(stats)), 2)
        self.assertEqual((stats.partial_trailing_lines, stats.invalid_lines, stats.unsupported_schema),
                         (1, 2, 1))

    def test_concurrent_reads_while_writing_see_only_complete_records(self):
        journal = self.journal(batch_records=7, flush_interval_seconds=0.001, compress=True,
                               segment_bytes=32 * 1024)
        frames = validated_frames(2000)
        stop = threading.Event()

        def produce():
            for frame in frames:
                journal.submit(frame)
                if len(frame.frame.hex) and frame.frame.sample_index % 50_000 == 0:
                    time.sleep(0.001)
            stop.set()
        thread = threading.Thread(target=produce)
        thread.start()
        counts = []
        while not stop.is_set() or len(counts) < 3:
            stats = ReadStats()
            seqs = [r["seq"] for r in self.records(stats)]
            self.assertEqual(stats.invalid_lines, 0)
            self.assertEqual(seqs, sorted(set(seqs)))
            counts.append(len(seqs))
        thread.join()
        self.assertEqual(journal.close()["persisted"], len(self.records()))


class PipelineTests(unittest.TestCase):
    def run_pipeline(self, *args, input_text=None):
        return subprocess.run([sys.executable, "-m", "netradar.pipeline", *args], cwd=ROOT,
                              input=input_text, capture_output=True, text=True, timeout=60)

    def test_iq_pipeline_journals_the_fixture_with_balanced_metrics(self):
        with TemporaryDirectory() as tmp:
            journal_dir = Path(tmp) / "journal"
            result = self.run_pipeline("--iq", "fixtures/synthetic_adsb_2msps.cu8", "--journal-dir",
                                       str(journal_dir), "--metrics-json", str(Path(tmp) / "m.json"),
                                       "--capture-id", "fixture-1")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Frame journal: state=closed eligible=7 persisted=7", result.stderr)
            records = [r for r in iter_records(journal_dir) if r["kind"] == "frame"]
            expected = json.loads((ROOT / "fixtures/synthetic_adsb_2msps.json").read_text())["expected_frames"]
            self.assertEqual([(r["sample_index"], r["hex"]) for r in records],
                             [(f["sample_index"], f["hex"]) for f in expected])
            self.assertEqual({(r["source"], r["capture_id"]) for r in records}, {("synthetic", "fixture-1")})
            header = next(r for r in iter_records(journal_dir) if r["kind"] == "segment")
            self.assertEqual(header["receiver_config"]["input"], "iq_file")
            self.assertEqual(header["receiver_config"]["dsp"], {"max_tied_bits": 2})
            stage = json.loads((Path(tmp) / "m.json").read_text())["stages"]["journal"]
            self.assertEqual(stage["counters"]["persisted"], 7)
            self.assertEqual(stage["storage"]["state"], "closed")

    def test_frame_input_journals_validated_frames_only(self):
        frames = [CLEAN, flip(flip(CLEAN, 40), 77), flip(CLEAN, 60), UNSUPPORTED_TC[29]]
        text = "".join(json.dumps({"hex": h, "sample_index": i * 100, "source": "replay"}) + "\n"
                       for i, h in enumerate(frames))
        with TemporaryDirectory() as tmp:
            result = self.run_pipeline("--journal-dir", tmp, input_text=text)
            self.assertEqual(result.returncode, 0, result.stderr)
            records = [r for r in iter_records(Path(tmp)) if r["kind"] == "frame"]
            self.assertEqual([r["validation"] for r in records],
                             ["crc24_clean", "crc24_single_bit_corrected", "crc24_clean"])
            self.assertEqual([r["tc"] for r in records], [11, 11, 29])

    def test_journal_inside_checkout_and_orphan_options_are_rejected(self):
        result = self.run_pipeline("--iq", "fixtures/synthetic_adsb_2msps.cu8", "--journal-dir", "fixtures/j")
        self.assertEqual(result.returncode, 2)
        self.assertIn("outside the NetRadar checkout", result.stderr)
        self.assertFalse((ROOT / "fixtures/j").exists())
        result = self.run_pipeline("--iq", "fixtures/synthetic_adsb_2msps.cu8", "--journal-max-bytes", "9")
        self.assertEqual(result.returncode, 2)
        result = self.run_pipeline("--journal-dir", "/tmp/x", "--journal-segment-bytes", "100",
                                   "--journal-max-bytes", "200")
        self.assertEqual(result.returncode, 2)
        self.assertIn("quarter", result.stderr)


    def test_overhead_load_generator_frames_are_journaled_exactly(self):
        sys.path.insert(0, str(ROOT))
        from tools.journal_overhead import generate
        with TemporaryDirectory() as tmp:
            capture = Path(tmp) / "load.cu8"
            meta = generate(capture, 0.25, 400, seed=5)
            journal_dir = Path(tmp) / "journal"
            result = self.run_pipeline("--iq", str(capture), "--journal-dir", str(journal_dir))
            self.assertEqual(result.returncode, 0, result.stderr)
            records = [r for r in iter_records(journal_dir) if r["kind"] == "frame"]
            self.assertEqual(meta["kind"], "synthetic_baseband_iq")
            self.assertEqual(len(records), meta["frames"]["valid"])
            self.assertTrue({28, 29, 31} & {r["tc"] for r in records})
            self.assertEqual({r["source"] for r in records}, {"synthetic"})

if __name__ == "__main__":
    unittest.main()
