"""Operator commands for the validated-frame journal: stats, query, export, replay, compare."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import hashlib
import io
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from netradar.contracts import DecodedEvent, ModeSFrame
from netradar.decoder.decode import ADSBDecoder, parse_header
from netradar.journal import FrameJournal, JournalConfig, iter_records
from tests.test_validated_frames import CLEAN, UNSUPPORTED_TC, flip
from tools import frame_journal

logging.getLogger("netradar.journal").setLevel(logging.CRITICAL)
ODD = "8D40621D58C386435CC412692AD6"  # published odd CPR partner of CLEAN
IDENT = "8D4840D6202CC371C32CE0576098"


def build_journal(directory: Path, frames, *, capture_id="live-1", source="rf"):
    journal = FrameJournal(JournalConfig(directory, max_bytes=2**22, segment_bytes=2**20,
                                         flush_interval_seconds=0.01),
                           capture_id=capture_id, receiver_config={"input": "rtl_sdr"},
                           decoder_revision={"commit": "old", "dirty": False, "source": "test"})
    decoder = ADSBDecoder(capture_id=capture_id, validated_sink=journal.submit)
    events = []
    for hex_, index in frames:
        events += decoder.decode(ModeSFrame(hex=hex_, sample_index=index, source=source))
    summary = journal.close()
    return summary, events


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = frame_journal.main([str(arg) for arg in argv])
    return code, out.getvalue(), err.getvalue()


def tree_digest(directory: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(directory.iterdir()):
        digest.update(path.name.encode() + path.read_bytes())
    return digest.hexdigest()


class FrameJournalCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.journal = self.tmp / "journal"
        self.frames = [
            (CLEAN, 0), (CLEAN, 1),                 # one burst seen at adjacent offsets
            (flip(CLEAN, 60), 4_000),               # corrected (known aircraft)
            (flip(flip(CLEAN, 40), 77), 6_000),     # CRC-invalid noise: never journaled
            (UNSUPPORTED_TC[31], 8_000),            # valid, unsupported type code
            (ODD, 10_000), (IDENT, 12_000),
        ]
        self.summary, self.live_events = build_journal(self.journal, self.frames)

    def tearDown(self):
        self._tmp.cleanup()

    def test_stats_reports_distributions_duplicates_and_gaps(self):
        code, out, _ = run("stats", self.journal, "--json")
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual(report["frames"], 6)
        self.assertEqual(report["by_validation"], {"crc24_clean": 5, "crc24_single_bit_corrected": 1})
        self.assertEqual(report["by_tc"], {"11": 4, "31": 1, "4": 1})
        self.assertEqual(report["same_bytes_within_one_frame"], 1)
        self.assertEqual(report["distinct_icaos"], 2)
        capture = report["captures"]["live-1"]
        self.assertEqual((capture["frames"], capture["missing_seq_in_range"]), (6, 0))
        code, out, _ = run("stats", self.journal)
        self.assertIn("validated frames:   6", out)

    def test_query_filters_and_limits(self):
        def query(*args):
            code, out, err = run("query", self.journal, *args)
            self.assertEqual(code, 0)
            return [json.loads(line) for line in out.splitlines()], err
        self.assertEqual(len(query("--icao", "40621d")[0]), 4)
        self.assertEqual([r["tc"] for r in query("--tc", "31")[0]], [31])
        self.assertEqual(len(query("--validation", "crc24_single_bit_corrected")[0]), 1)
        self.assertEqual(query("--capture-id", "other")[0], [])
        self.assertEqual(len(query("--df", "17")[0]), 6)
        records, err = query("--limit", "2")
        self.assertEqual(len(records), 2)
        self.assertIn("--limit", err)
        decoded = records[0]["decoded_at_unix_ms"]
        self.assertEqual(len(query("--since", str(decoded + 10**9))[0]), 0)
        self.assertEqual(len(query("--until", str(decoded + 10**9))[0]), 6)
        # Unanchored captures have no observed time: never matched by an observed-time window.
        self.assertEqual(query("--since", "0", "--time-field", "observed")[0], [])
        self.assertEqual(len(query("--since", "1970-01-01T00:00:00Z")[0]), 6)
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            frame_journal.main(["query", str(self.journal), "--since", "2026-01-01T00:00:00"])

    def test_export_is_bounded_self_describing_and_readable(self):
        output = self.tmp / "subset.jsonl"
        code, _, err = run("export", self.journal, "--output", output, "--icao", "40621D", "--limit", "3")
        self.assertEqual(code, 0, err)
        records = list(iter_records(output))
        kinds = [r["kind"] for r in records]
        self.assertEqual(kinds, ["export", "segment", "frame", "frame", "frame", "export_end"])
        self.assertEqual(records[0]["filters"]["icao"], "40621D")
        self.assertEqual(records[1]["receiver_config"], {"input": "rtl_sdr"})
        self.assertEqual((records[-1]["records"], records[-1]["truncated"]), (3, True))
        self.assertEqual(run("export", self.journal, "--output", output)[0], 2)  # no silent overwrite
        self.assertEqual(run("export", self.journal, "--output", output, "--force")[0], 0)
        self.assertEqual(run("export", self.journal, "--output", self.journal / "x.jsonl")[0], 2)

    def test_replay_is_isolated_and_reproduces_live_decoding(self):
        before = tree_digest(self.journal)
        output = self.tmp / "replay.jsonl"
        code, _, err = run("replay", self.journal, "--output", output)
        self.assertEqual(code, 0)
        self.assertEqual(tree_digest(self.journal), before)  # read-only
        summary = json.loads(err)
        self.assertEqual(summary["validation"], {"same_validation": 6})
        events = [DecodedEvent.from_json(line) for line in output.read_text().splitlines()]
        self.assertEqual(len(events), len(self.live_events))
        replay_capture = summary["captures"]["live-1"]
        self.assertTrue(replay_capture.startswith("replay-"))
        for event, live in zip(events, self.live_events):
            self.assertEqual(event.metadata["source"], "replay")
            self.assertEqual(live.metadata["source"], "rf")
            self.assertEqual(event.metadata["capture_id"], replay_capture)
            self.assertEqual(event.metadata["replay"]["of_capture_id"], "live-1")
            self.assertEqual(event.metadata["replay"]["of_source"], "rf")
            self.assertEqual(event.fields, live.fields)
            self.assertEqual(event.raw_frame, live.raw_frame)
        corrected = [e for e in events if "crc_corrected_bit" in e.metadata]
        self.assertEqual(len(corrected), 1)

    def test_replaying_validated_bytes_is_reported_as_a_validation_change(self):
        output = self.tmp / "validated.jsonl"
        _, _, err = run("replay", self.journal, "--bytes", "validated", "--output", output)
        self.assertEqual(json.loads(err)["validation"], {"same_validation": 5, "validation_changed": 1})

    def test_a_later_parser_can_decode_retained_unsupported_type_codes(self):
        class LaterDecoder(ADSBDecoder):
            """Stand-in for a future decoder that understands TC31."""
            def decode(self, frame):
                events = super().decode(frame)
                if parse_header(frame).type_code == 31:
                    events.append(DecodedEvent(icao=frame.hex[2:8], event_type="identification",
                                               fields={"operational_status": frame.hex[8:22]},
                                               raw_frame=frame.hex, metadata={"source": frame.source}))
                return events
        output = self.tmp / "later.jsonl"
        with mock.patch.object(frame_journal, "ADSBDecoder", LaterDecoder):
            run("replay", self.journal, "--output", output)
        events = [json.loads(line) for line in output.read_text().splitlines()]
        self.assertIn("operational_status", {key for event in events for key in event["fields"]})
        old = self.tmp / "old.jsonl"
        run("replay", self.journal, "--output", old)
        code, out, _ = run("compare", old, output, "--fail-on-difference")
        report = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(report["only_b"], 1)
        self.assertEqual(report["changed"], 0)

    def test_compare_detects_changed_fields(self):
        first = self.tmp / "a.jsonl"
        run("replay", self.journal, "--output", first)
        lines = first.read_text().splitlines()
        event = json.loads(lines[0])
        event["fields"]["altitude_ft"] = 1
        second = self.tmp / "b.jsonl"
        second.write_text("\n".join([json.dumps(event), *lines[1:]]) + "\n")
        code, out, _ = run("compare", first, second)
        report = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual((report["changed"], report["only_a"], report["only_b"]), (1, 0, 0))
        self.assertEqual(report["same"], len(lines) - 1)

    def test_missing_journal_is_an_error(self):
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            frame_journal.main(["stats", str(self.tmp / "missing")])


if __name__ == "__main__":
    unittest.main()
