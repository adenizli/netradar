#!/usr/bin/env python3
"""Measure the validated-frame journal's producer overhead on identical recorded IQ.

  python tools/journal_overhead.py generate OUT.cu8 --seconds 30 --frames-per-second 500
  python tools/journal_overhead.py measure CAPTURE.cu8 --pairs 5 > overhead.json

``generate`` writes an explicitly synthetic CU8 capture (with a sidecar) that
contains CRC-valid DF17 frames of several aircraft, including type codes the
decoder does not support, plus CRC-invalid two-bit-error frames. It is a load
generator, not RF. ``measure`` alternates journal-off and journal-on runs of
the real pipeline on the same bytes in fresh processes and reports CPU seconds
(all threads), wall time, peak RSS, journal queue high water, drops and bytes
per frame. Report where it ran: development-machine numbers are not Pi numbers.
"""
import argparse
from contextlib import redirect_stdout
import gzip
import json
import os
from pathlib import Path
import platform
import random
import resource
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_RATE_HZ = 2_000_000


def _crc24(data: bytes) -> int:
    """Independent register-based Mode S CRC (the decoder is not used to build inputs)."""
    register = 0
    for byte in data:
        register ^= byte << 16
        for _ in range(8):
            register <<= 1
            if register & 0x1000000:
                register ^= 0x1FFF409
    return register & 0xFFFFFF


def _frame(icao: int, type_code: int, rng: random.Random) -> bytes:
    payload = bytes([(type_code << 3) | rng.randrange(8)]) + rng.randbytes(6)
    data = bytes([0x8D]) + icao.to_bytes(3, "big") + payload
    return data + _crc24(data).to_bytes(3, "big")


def generate(path: Path, seconds: float, frames_per_second: float, seed: int) -> dict:
    import numpy as np

    rng = random.Random(seed)
    total = int(seconds * SAMPLE_RATE_HZ)
    noise = np.random.default_rng(seed).integers(124, 131, size=2 * total, dtype=np.uint8)
    spacing = int(SAMPLE_RATE_HZ / frames_per_second)
    if spacing < 300:
        raise ValueError("frames would overlap: lower --frames-per-second")
    icaos = [rng.randrange(1, 2**24) for _ in range(40)]
    type_codes = [4, 11, 11, 12, 19, 19, 28, 29, 31, 5]  # 28/29/31/5: valid, unsupported
    counts = {"valid": 0, "corrupted": 0}
    for start in range(1000, total - 400, spacing):
        raw = bytearray(_frame(rng.choice(icaos), rng.choice(type_codes), rng))
        if rng.random() < 0.1:  # two-bit error: CRC-invalid, never journaled
            for bit in rng.sample(range(8, 112), 2):
                raw[bit // 8] ^= 0x80 >> (bit % 8)
            counts["corrupted"] += 1
        else:
            counts["valid"] += 1
        bits = "".join(f"{byte:08b}" for byte in raw)
        pulses = [start + offset for offset in (0, 2, 7, 9)]
        pulses += [start + 16 + 2 * i + (0 if bit == "1" else 1) for i, bit in enumerate(bits)]
        index = np.asarray(pulses)
        noise[2 * index] = 222
        noise[2 * index + 1] = 181
    path.write_bytes(noise.tobytes())
    meta = {
        "kind": "synthetic_baseband_iq", "file": path.name, "sample_format": "cu8_interleaved_iq",
        "sample_rate_hz": SAMPLE_RATE_HZ, "center_frequency_hz": 1_090_000_000,
        "total_complex_samples": total, "duration_seconds": total / SAMPLE_RATE_HZ, "generator_seed": seed,
        "frames_per_second": frames_per_second, "frames": counts,
        "notes": "Load generator for journal overhead; ideal pulses on fake noise, not a hardware capture.",
    }
    path.with_suffix(".json").write_text(json.dumps(meta, indent=2) + "\n")
    return meta


class _Sink:
    def __init__(self):
        self.events = 0

    def write(self, data):
        self.events += data.count("\n")
        return len(data)

    def flush(self):
        pass


def _worker(options: list[str]) -> None:
    sys.path.insert(0, str(ROOT))
    from netradar import pipeline
    from netradar.dsp import detector  # noqa: F401 (preload NumPy and the power table)

    sys.argv = ["netradar.pipeline", *options]
    sink = _Sink()
    began, cpu = time.monotonic(), time.process_time()
    with redirect_stdout(sink):
        pipeline.main()
    usage = resource.getrusage(resource.RUSAGE_SELF)
    print(json.dumps({
        "cpu_seconds": time.process_time() - cpu,
        "wall_seconds": time.monotonic() - began,
        "peak_rss_bytes": usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024),
        "decoded_events": sink.events,
    }))


def _journal_bytes(directory: Path) -> tuple[int, int]:
    on_disk = plain = 0
    for path in directory.glob("frames-*"):
        on_disk += path.stat().st_size
        if path.name.endswith(".gz"):
            with gzip.open(path) as handle:
                plain += len(handle.read())
        else:
            plain += path.stat().st_size
    return on_disk, plain


def run_once(capture: Path, journal: bool, scratch: Path, label: str, extra: list[str]) -> dict:
    metrics = scratch / f"{label}.metrics.json"
    options = ["--iq", str(capture), "--metrics-json", str(metrics)]
    directory = scratch / f"{label}.journal"
    if journal:
        options += ["--journal-dir", str(directory), *extra]
    result = subprocess.run([sys.executable, __file__, "--worker", json.dumps(options)],
                            capture_output=True, text=True, cwd=ROOT, check=True)
    run = json.loads(result.stdout.strip().splitlines()[-1])
    report = json.loads(metrics.read_text())
    stage = report["stages"]["decoder"]["counters"]
    run["validated_frames"] = stage["crc_clean"] + stage["crc_corrected_one_bit"]
    run["journal"] = journal
    if journal:
        counters = report["stages"]["journal"]["counters"]
        on_disk, plain = _journal_bytes(directory)
        run.update(
            journal_persisted=counters["persisted"],
            journal_dropped=sum(v for k, v in counters.items() if k.startswith("dropped_")),
            journal_queue_high_water=report["stages"]["journal"]["queue"]["high_water"],
            journal_queue_capacity=report["stages"]["journal"]["queue"]["capacity"],
            journal_disk_bytes=on_disk, journal_uncompressed_bytes=plain,
            journal_bytes_per_frame_on_disk=on_disk / max(1, counters["persisted"]),
            journal_bytes_per_frame_uncompressed=plain / max(1, counters["persisted"]),
            journal_write_latency_p95_ms=report["stages"]["journal"]["latency"]["p95_ms"],
        )
    return run


def measure(capture: Path, pairs: int, extra: list[str]) -> dict:
    capture.read_bytes()  # warm the page cache once
    runs = []
    with TemporaryDirectory() as tmp:
        scratch = Path(tmp)
        for pair in range(pairs):
            order = (False, True) if pair % 2 == 0 else (True, False)
            for journal in order:
                runs.append({"pair": pair, **run_once(capture, journal, scratch, f"{pair}-{journal}", extra)})
    off = [r for r in runs if not r["journal"]]
    on = [r for r in runs if r["journal"]]
    paired = [b["cpu_seconds"] - a["cpu_seconds"] for a, b in zip(off, on)]
    seconds = json.loads(capture.with_suffix(".json").read_text())["duration_seconds"] \
        if capture.with_suffix(".json").exists() else capture.stat().st_size / 2 / SAMPLE_RATE_HZ

    def median(rows, key):
        return statistics.median(row[key] for row in rows)
    return {
        "machine": {"platform": platform.platform(), "processor": platform.processor() or platform.machine(),
                    "python": platform.python_version(),
                    "note": "development-machine measurement; not a Raspberry Pi result"},
        "capture": str(capture), "capture_seconds": seconds, "pairs": pairs, "journal_options": extra,
        "median": {
            mode: {key: median(rows, key) for key in ("cpu_seconds", "wall_seconds", "peak_rss_bytes")}
            for mode, rows in (("journal_off", off), ("journal_on", on))
        },
        "median_paired_cpu_delta_seconds": statistics.median(paired),
        "median_paired_cpu_delta_percent": 100 * statistics.median(
            (b["cpu_seconds"] - a["cpu_seconds"]) / a["cpu_seconds"] for a, b in zip(off, on)),
        "runs": runs,
    }


def main(argv=None) -> int:
    if argv is None and len(sys.argv) == 3 and sys.argv[1] == "--worker":
        _worker(json.loads(sys.argv[2]))
        return 0
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    gen = commands.add_parser("generate")
    gen.add_argument("output", type=Path)
    gen.add_argument("--seconds", type=float, default=30.0)
    gen.add_argument("--frames-per-second", type=float, default=500.0)
    gen.add_argument("--seed", type=int, default=23)
    meas = commands.add_parser("measure")
    meas.add_argument("capture", type=Path)
    meas.add_argument("--pairs", type=int, default=5)
    meas.add_argument("--journal-option", action="append", default=[],
                      help="Extra pipeline journal option, e.g. --journal-option=--journal-no-compress")
    args = parser.parse_args(argv)
    if args.command == "generate":
        print(json.dumps(generate(args.output, args.seconds, args.frames_per_second, args.seed), indent=2))
    else:
        print(json.dumps(measure(args.capture, args.pairs, args.journal_option), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
