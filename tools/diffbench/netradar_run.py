"""Child process: run NetRadar's production DSP + decoder over one CU8 capture.

Writes normalized validated-frame records, resolved positions and the
loss-funnel snapshot. It uses the same replay_cu8 -> detect_frames ->
ADSBDecoder path as ``netradar.pipeline --iq`` and receives no ground truth.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from netradar.acquisition.receiver import replay_cu8  # noqa: E402
from netradar.decoder.decode import ADSBDecoder  # noqa: E402
from netradar.dsp.detector import detect_frames  # noqa: E402
from netradar.metrics import FunnelMetrics  # noqa: E402
from tools.diffbench.records import make_record  # noqa: E402

DECODER = "netradar"


def run(args) -> dict:
    started = time.monotonic()
    metrics = FunnelMetrics(args.source, capture_id=args.capture_id)
    out = Path(args.records).open("w", encoding="utf-8")
    positions: dict[tuple[str, int], dict] = {}
    count = 0

    def sink(validated) -> None:
        nonlocal count
        corrected = validated.validation == "crc24_single_bit_corrected"
        record = make_record(
            decoder=DECODER, run="netradar", capture_sha256=args.capture_sha256, seq=count,
            hex_=validated.frame.hex, crc="corrected" if corrected else "clean",
            corrected_bits=1 if corrected else None, received_hex=validated.received_hex,
            sample_index=validated.frame.sample_index, timing="netradar_preamble_start",
        )
        out.write(json.dumps(record, separators=(",", ":")) + "\n")
        count += 1

    try:
        chunks = replay_cu8(args.capture, chunk_samples=args.chunk_samples, sample_rate_hz=args.sample_rate_hz,
                            center_frequency_hz=args.center_frequency_hz, strict=True, metrics=metrics)
        frames = detect_frames(chunks, source=args.source, metrics=metrics)
        decoder = ADSBDecoder(sample_rate_hz=args.sample_rate_hz, capture_id=args.capture_id,
                              metrics=metrics, validated_sink=sink)
        for frame in frames:
            for event in decoder.decode(frame):
                fields = event.fields
                if event.event_type == "airborne_position" and fields.get("latitude") is not None:
                    positions[(event.raw_frame, event.metadata["sample_index"])] = {
                        "latitude": fields["latitude"], "longitude": fields["longitude"],
                        "method": "global_cpr_pair",
                    }
        metrics.finish("completed")
    except BaseException:
        metrics.finish("failed")
        raise
    finally:
        out.close()
    return {
        "records": count,
        "positions": [{"hex": key[0], "sample_index": key[1], **value} for key, value in positions.items()],
        "processing_seconds_excluding_startup": time.monotonic() - started,
        "chunk_samples": args.chunk_samples,
        "metrics": metrics.snapshot(),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--capture", required=True)
    parser.add_argument("--capture-sha256", required=True)
    parser.add_argument("--capture-id", required=True)
    parser.add_argument("--source", choices=("replay", "synthetic"), required=True)
    parser.add_argument("--sample-rate-hz", type=int, required=True)
    parser.add_argument("--center-frequency-hz", type=int, required=True)
    parser.add_argument("--chunk-samples", type=int, default=8192)
    parser.add_argument("--records", required=True)
    parser.add_argument("--summary", required=True)
    args = parser.parse_args(argv)
    summary = run(args)
    Path(args.summary).write_text(json.dumps(summary, allow_nan=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
