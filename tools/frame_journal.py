"""Inspect, export, replay and compare the validated-frame journal (issue #23).

  python -m tools.frame_journal stats   JOURNAL [--json]
  python -m tools.frame_journal query   JOURNAL [filters] [--limit N]
  python -m tools.frame_journal export  JOURNAL --output FILE [filters] [--limit N]
  python -m tools.frame_journal replay  JOURNAL [filters] [--bytes received|validated] [--output FILE]
  python -m tools.frame_journal compare EVENTS_A EVENTS_B [--examples N]

JOURNAL is a journal directory or an exported file. Everything is read-only
and offline: replay feeds the journal's frames into a fresh in-process
ADSBDecoder as source "replay" with a new capture ID. It never contacts a
backend, never touches live aircraft state or live metrics.
"""
import argparse
from collections import Counter, deque
from dataclasses import replace
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from netradar.contracts import ModeSFrame  # noqa: E402
from netradar.decoder.decode import ADSBDecoder  # noqa: E402
from netradar.journal import SCHEMA, ReadStats, iter_records, journal_inputs  # noqa: E402

FRAME_SAMPLES = 240  # one 112-bit frame at 2 MS/s: identical bytes closer than this are one burst
MAX_EXPORT_RECORDS = 1_000_000


def parse_time(value: str) -> int:
    """Unix milliseconds, or an ISO-8601 time with an explicit offset."""
    try:
        return int(value)
    except ValueError:
        pass
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError("use Unix milliseconds or ISO-8601 with a UTC offset") from None
    if moment.tzinfo is None:
        raise argparse.ArgumentTypeError("ISO-8601 times need an explicit offset, e.g. Z or +03:00")
    return int(moment.timestamp() * 1000)


def _icao(value: str) -> str:
    value = value.upper()
    if len(value) != 6 or any(c not in "0123456789ABCDEF" for c in value):
        raise argparse.ArgumentTypeError("ICAO must be six hexadecimal characters")
    return value


def _limit(value: str) -> int:
    count = int(value)
    if not 0 < count <= MAX_EXPORT_RECORDS:
        raise argparse.ArgumentTypeError(f"limit must be 1..{MAX_EXPORT_RECORDS}")
    return count


def add_filters(parser):
    parser.add_argument("--icao", type=_icao)
    parser.add_argument("--capture-id")
    parser.add_argument("--source", choices=("rf", "replay", "synthetic"))
    parser.add_argument("--df", type=int)
    parser.add_argument("--tc", type=int)
    parser.add_argument("--validation", choices=("crc24_clean", "crc24_single_bit_corrected"))
    parser.add_argument("--since", type=parse_time, help="Inclusive; Unix ms or ISO-8601 with offset")
    parser.add_argument("--until", type=parse_time, help="Exclusive; Unix ms or ISO-8601 with offset")
    parser.add_argument("--time-field", choices=("decoded", "observed"), default="decoded",
                        help="decoded: host clock when the frame was journaled (always present); "
                             "observed: measured capture time, only for anchored captures")


def filters_of(args) -> dict:
    return {key: getattr(args, key) for key in (
        "icao", "capture_id", "source", "df", "tc", "validation", "since", "until", "time_field",
    ) if getattr(args, key, None) is not None}


def matches(record: dict, args) -> bool:
    if record.get("kind") != "frame":
        return False
    for key, field in (("icao", "icao"), ("capture_id", "capture_id"), ("source", "source"),
                       ("df", "df"), ("tc", "tc"), ("validation", "validation")):
        wanted = getattr(args, key, None)
        if wanted is not None and record.get(field) != wanted:
            return False
    if args.since is not None or args.until is not None:
        moment = record.get("observed_at_unix_ms" if args.time_field == "observed" else "decoded_at_unix_ms")
        if moment is None:
            return False  # Never guess a time a record does not have.
        if args.since is not None and moment < args.since:
            return False
        if args.until is not None and moment >= args.until:
            return False
    return True


def _print_stats_warnings(stats: ReadStats) -> None:
    for key in ("partial_trailing_lines", "invalid_lines", "unsupported_schema", "unreadable_files"):
        if getattr(stats, key):
            print(f"frame_journal: skipped {getattr(stats, key)} {key.replace('_', ' ')}", file=sys.stderr)


# ---------------------------------------------------------------------- stats


def journal_stats(path: Path) -> dict:
    stats = ReadStats()
    by = {name: Counter() for name in ("validation", "source", "df", "tc")}
    icaos = set()
    captures: dict[str, dict] = {}
    duplicates = 0
    recent: dict[str, deque] = {}
    first = last = None
    for record in iter_records(path, stats):
        if record["kind"] != "frame":
            continue
        for name in by:
            by[name][str(record.get(name))] += 1
        icaos.add(record["icao"])
        moment = record["decoded_at_unix_ms"]
        first = moment if first is None else min(first, moment)
        last = moment if last is None else max(last, moment)
        capture = captures.setdefault(record["capture_id"], {
            "source": record["source"], "frames": 0, "min_seq": record["seq"], "max_seq": record["seq"],
            "seqs": set(), "first_decoded_at_unix_ms": moment, "last_decoded_at_unix_ms": moment,
        })
        capture["frames"] += 1
        capture["seqs"].add(record["seq"])
        capture["min_seq"] = min(capture["min_seq"], record["seq"])
        capture["max_seq"] = max(capture["max_seq"], record["seq"])
        capture["first_decoded_at_unix_ms"] = min(capture["first_decoded_at_unix_ms"], moment)
        capture["last_decoded_at_unix_ms"] = max(capture["last_decoded_at_unix_ms"], moment)
        window = recent.setdefault(record["capture_id"], deque())
        index = record["sample_index"]
        while window and window[0][0] <= index - FRAME_SAMPLES:
            window.popleft()
        if any(hex_ == record["hex"] and abs(index - seen) < FRAME_SAMPLES for seen, hex_ in window):
            duplicates += 1
        window.append((index, record["hex"]))
    capture_rows = {}
    for capture_id, row in captures.items():
        seqs = row.pop("seqs")
        row["missing_seq_in_range"] = row["max_seq"] - row["min_seq"] + 1 - len(seqs)
        capture_rows[capture_id] = row
    files = journal_inputs(path)
    disk = 0
    directory = Path(path)
    if directory.is_dir():
        disk = sum(entry.stat().st_size for entry in os.scandir(directory) if entry.is_file())
    return {
        "schema": SCHEMA,
        "journal": str(path),
        "files": len(files),
        "disk_bytes": disk,
        "read": stats.as_dict(),
        "frames": stats.frames,
        "distinct_icaos": len(icaos),
        "by_validation": dict(by["validation"]),
        "by_source": dict(by["source"]),
        "by_df": dict(by["df"]),
        "by_tc": dict(by["tc"]),
        "same_bytes_within_one_frame": duplicates,
        "first_decoded_at_unix_ms": first,
        "last_decoded_at_unix_ms": last,
        "captures": capture_rows,
    }


def print_stats(report: dict) -> None:
    print(f"journal:            {report['journal']}  ({report['files']} files, {report['disk_bytes']:,} bytes)")
    print(f"validated frames:   {report['frames']:,}  distinct ICAOs: {report['distinct_icaos']}")
    for name in ("validation", "source", "df", "tc"):
        values = report[f"by_{name}"]
        print(f"  by {name + ':':<11}  " + (", ".join(f"{k}={v}" for k, v in sorted(values.items())) or "none"))
    print(f"same bytes < {FRAME_SAMPLES} samples apart (one burst reported twice by the DSP): "
          f"{report['same_bytes_within_one_frame']}")
    if report["first_decoded_at_unix_ms"] is not None:
        span = (report["last_decoded_at_unix_ms"] - report["first_decoded_at_unix_ms"]) / 1000
        print(f"host-clock span:    {span:.1f} s")
    for capture_id, row in report["captures"].items():
        print(f"capture {capture_id} ({row['source']}): {row['frames']} frames, seq {row['min_seq']}-"
              f"{row['max_seq']}, {row['missing_seq_in_range']} validated frames not on disk in that range")
    read = report["read"]
    skipped = {k: v for k, v in read.items() if k not in ("files", "frames", "segment_headers") and v}
    if skipped:
        print("skipped while reading: " + ", ".join(f"{k}={v}" for k, v in skipped.items()))


# ---------------------------------------------------------------------- query/export


def selected(path: Path, args, stats: ReadStats):
    headers = {}
    emitted_headers = set()
    for record in iter_records(path, stats):
        if record.get("kind") == "segment":
            headers[record.get("capture_id")] = record
            continue
        if not matches(record, args):
            continue
        capture_id = record["capture_id"]
        yield record, (headers.get(capture_id) if capture_id not in emitted_headers else None)
        emitted_headers.add(capture_id)


def command_query(args) -> int:
    stats = ReadStats()
    count = 0
    for record, _ in selected(args.journal, args, stats):
        if count == args.limit:
            print(f"frame_journal: stopped at --limit {args.limit}", file=sys.stderr)
            break
        print(json.dumps(record, separators=(",", ":")))
        count += 1
    _print_stats_warnings(stats)
    return 0


def command_export(args) -> int:
    output = args.output
    if output.exists() and not args.force:
        print(f"frame_journal: {output} exists; use --force to replace it", file=sys.stderr)
        return 2
    if output.resolve().parent == Path(args.journal).resolve():
        print("frame_journal: export into the journal directory is not allowed", file=sys.stderr)
        return 2
    stats = ReadStats()
    temporary = output.with_name(f".{output.name}.{os.getpid()}.tmp")
    count = 0
    truncated = False
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "schema": SCHEMA, "kind": "export", "journal": str(args.journal),
                "created_at_unix_ms": time.time_ns() // 1_000_000, "filters": filters_of(args),
                "limit": args.limit,
            }, separators=(",", ":")) + "\n")
            for record, header in selected(args.journal, args, stats):
                if count == args.limit:
                    truncated = True
                    break
                if header is not None:
                    handle.write(json.dumps(header, separators=(",", ":")) + "\n")
                handle.write(json.dumps(record, separators=(",", ":")) + "\n")
                count += 1
            handle.write(json.dumps({"schema": SCHEMA, "kind": "export_end", "records": count,
                                     "truncated": truncated, "read": stats.as_dict()},
                                    separators=(",", ":")) + "\n")
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    _print_stats_warnings(stats)
    print(f"frame_journal: exported {count} frames to {output}" + (" (truncated at --limit)" if truncated else ""),
          file=sys.stderr)
    return 0


# ---------------------------------------------------------------------- replay


def _current_revision() -> str | None:
    import subprocess
    try:
        return subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True,
                              text=True, timeout=2, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def replay(path: Path, args, out) -> dict:
    """Feed journaled frames to the current decoder; return the replay summary."""
    stats = ReadStats()
    decoders: dict[str, ADSBDecoder] = {}
    replay_ids: dict[str, str] = {}
    outcome = Counter()
    events = Counter()
    frames = 0
    for record in iter_records(path, stats):
        if not matches(record, args):
            continue
        original = record["capture_id"]
        if original not in decoders:
            replay_ids[original] = f"replay-{uuid4().hex}"
            decoders[original] = ADSBDecoder(
                sample_rate_hz=record["sample_rate_hz"], capture_id=replay_ids[original],
                validated_sink=lambda validated: seen.append(validated))
        decoder = decoders[original]
        seen = []
        frames += 1
        hex_ = record["received_hex"] if args.bytes == "received" else record["hex"]
        frame = ModeSFrame(hex=hex_, sample_index=record["sample_index"], source="replay")
        decoded = decoder.decode(frame)
        if not seen:
            outcome["no_longer_valid"] += 1
        elif seen[0].validation == record["validation"] and seen[0].frame.hex == record["hex"]:
            outcome["same_validation"] += 1
        else:
            outcome["validation_changed"] += 1
        provenance = {
            "of_capture_id": original, "of_source": record["source"], "of_seq": record["seq"],
            "of_decoder_revision": record.get("decoder_revision"),
            "journal_validation": record["validation"], "input_bytes": args.bytes,
        }
        for event in decoded:
            events[event.event_type] += 1
            event = replace(event, metadata={**event.metadata, "replay": provenance})
            out.write(event.to_json() + "\n")
    return {
        "schema": SCHEMA, "kind": "replay_summary", "journal": str(path), "input_bytes": args.bytes,
        "frames": frames, "events": sum(events.values()), "events_by_type": dict(events),
        "validation": dict(outcome), "captures": replay_ids, "decoder_revision": _current_revision(),
        "read": stats.as_dict(),
    }


def command_replay(args) -> int:
    if args.output is not None:
        with open(args.output, "w", encoding="utf-8") as handle:
            summary = replay(args.journal, args, handle)
    else:
        summary = replay(args.journal, args, sys.stdout)
    print(json.dumps(summary, separators=(",", ":")), file=sys.stderr)
    return 0


# ---------------------------------------------------------------------- compare


def _event_key(event: dict) -> tuple:
    metadata = event.get("metadata", {})
    origin = metadata.get("replay")
    if origin is not None:
        return origin["of_capture_id"], origin["of_seq"], event["event_type"]
    return metadata.get("capture_id"), metadata.get("sample_index"), event["event_type"], event.get("raw_frame")


def _load_events(path: Path) -> dict:
    events = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                event = json.loads(line)
                events.setdefault(_event_key(event), []).append(event)
    return events


def compare(path_a: Path, path_b: Path, examples: int) -> dict:
    a, b = _load_events(path_a), _load_events(path_b)
    result = Counter()
    changed_types = Counter()
    samples = []
    for key in sorted(a.keys() | b.keys(), key=repr):
        left, right = a.get(key, []), b.get(key, [])
        for x, y in zip(left, right):
            if x["fields"] == y["fields"] and x["icao"] == y["icao"]:
                result["same"] += 1
            else:
                result["changed"] += 1
                changed_types[key[2]] += 1
                if len(samples) < examples:
                    samples.append({"key": list(key), "a": x["fields"], "b": y["fields"]})
        result["only_a"] += max(0, len(left) - len(right))
        result["only_b"] += max(0, len(right) - len(left))
    return {"a": str(path_a), "b": str(path_b), **{k: result[k] for k in ("same", "changed", "only_a", "only_b")},
            "changed_by_type": dict(changed_types), "examples": samples}


def command_compare(args) -> int:
    report = compare(args.a, args.b, args.examples)
    print(json.dumps(report, indent=2))
    return 1 if args.fail_on_difference and (report["changed"] or report["only_a"] or report["only_b"]) else 0


# ---------------------------------------------------------------------- main


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    stats = commands.add_parser("stats", help="Totals, DF/TC/validation distributions, drops and duplicates")
    stats.add_argument("journal", type=Path)
    stats.add_argument("--json", action="store_true")
    query = commands.add_parser("query", help="Print matching frame records as JSONL")
    query.add_argument("journal", type=Path)
    add_filters(query)
    query.add_argument("--limit", type=_limit, default=1000)
    export = commands.add_parser("export", help="Write a bounded, self-describing JSONL subset")
    export.add_argument("journal", type=Path)
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--force", action="store_true")
    add_filters(export)
    export.add_argument("--limit", type=_limit, default=100_000)
    replay_parser = commands.add_parser("replay", help="Re-decode journaled frames with the current decoder")
    replay_parser.add_argument("journal", type=Path)
    add_filters(replay_parser)
    replay_parser.add_argument("--bytes", choices=("received", "validated"), default="received",
                               help="received re-runs CRC validation and correction policy (default)")
    replay_parser.add_argument("--output", type=Path)
    comparison = commands.add_parser("compare", help="Diff two decoded-event JSONL files")
    comparison.add_argument("a", type=Path)
    comparison.add_argument("b", type=Path)
    comparison.add_argument("--examples", type=int, default=20)
    comparison.add_argument("--fail-on-difference", action="store_true")
    args = parser.parse_args(argv)
    if args.command != "compare" and not Path(args.journal).exists():
        parser.error(f"{args.journal} does not exist")
    if args.command == "stats":
        report = journal_stats(args.journal)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print_stats(report)
        return 0
    return {"query": command_query, "export": command_export, "replay": command_replay,
            "compare": command_compare}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
