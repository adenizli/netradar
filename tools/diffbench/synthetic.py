"""Deterministic synthetic CU8 for benchmark tests. NOT live RF and NOT for transmission.

Uses the same ideal one-sample PPM pulse model as tools/generate_synthetic_iq.py,
extended to 56-bit frames. Ground truth is written to the sidecar for
evaluation; decoders only ever read the CU8 bytes.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

SAMPLE_RATE = 2_000_000


def render(frames: list[tuple[int, str]], total_samples: int, *, seed: int = 1090,
           noise: int = 3, pulse_iq: tuple[int, int] = (222, 181)) -> bytes:
    rng = np.random.default_rng(seed)
    iq = (127 + rng.integers(-noise, noise + 1, size=2 * total_samples)).astype(np.uint8)
    for start, hex_ in frames:
        bits = "".join(f"{byte:08b}" for byte in bytes.fromhex(hex_))
        positions = [start + offset for offset in (0, 2, 7, 9)]
        positions += [start + 16 + 2 * i + (0 if bit == "1" else 1) for i, bit in enumerate(bits)]
        if positions[-1] >= total_samples:
            raise ValueError("Frame does not fit in the capture")
        for n in positions:
            iq[2 * n] = pulse_iq[0] + rng.integers(-noise, noise + 1)
            iq[2 * n + 1] = pulse_iq[1] + rng.integers(-noise, noise + 1)
    return iq.tobytes()


def write_capture(path: Path, frames: list[tuple[int, str]], total_samples: int, *,
                  truth: list[dict] | None = None, seed: int = 1090) -> Path:
    path.write_bytes(render(frames, total_samples, seed=seed))
    sidecar = {
        "kind": "synthetic_baseband_iq", "file": path.name, "sample_format": "cu8_interleaved_iq",
        "sample_rate_hz": SAMPLE_RATE, "center_frequency_hz": 1_090_000_000,
        "total_complex_samples": total_samples, "generator_seed": seed,
        "expected_frames": truth if truth is not None else [
            {"sample_index": start, "hex": hex_} for start, hex_ in frames],
        "notes": "Ideal sample-aligned pulses for benchmark tests; not a hardware capture.",
    }
    path.with_suffix(".json").write_text(json.dumps(sidecar, indent=2) + "\n", encoding="utf-8")
    return path


def dense_traffic(seconds: float, frames_per_second: float, *, seed: int = 1090) -> tuple[list[tuple[int, str]], int]:
    """Non-overlapping published DF17 frames at random starts: a load test, not an RF model."""
    published = [item["hex"] for item in json.loads(
        (Path(__file__).resolve().parents[2] / "fixtures" / "frames.json").read_text())["frames"]]
    total = int(seconds * SAMPLE_RATE)
    rng = np.random.default_rng(seed)
    count = int(seconds * frames_per_second)
    slots = np.sort(rng.choice(total // 300 - 1, size=count, replace=False)) * 300 + 10
    return [(int(start), published[int(rng.integers(len(published)))]) for start in slots], total


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Write a dense synthetic CU8 load-test capture")
    parser.add_argument("output", type=Path)
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--frames-per-second", type=float, default=100.0)
    parser.add_argument("--seed", type=int, default=1090)
    args = parser.parse_args(argv)
    frames, total = dense_traffic(args.seconds, args.frames_per_second, seed=args.seed)
    write_capture(args.output, frames, total, seed=args.seed)
    print(f"{args.output}: {total:,} samples, {len(frames):,} frames")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
