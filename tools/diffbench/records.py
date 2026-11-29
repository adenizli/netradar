"""Versioned, decoder-neutral reception records for the differential benchmark.

A record states only what its decoder actually exposed. ``None`` always means
"this decoder did not report it", never zero: a missing sample index, received
(pre-correction) bytes, signal level or position is not invented.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator
import json
from pathlib import Path

SCHEMA = "netradar.diffbench-frame/1"

# How a record's ICAO address is known.
AA_FIELD = "aa_field"  # DF11/17/18 announce the address in the AA field
PARITY_OVERLAY = "parity_overlay"  # DF0/4/5/16/20/21: address XORed into parity
CRC_STATUSES = ("clean", "corrected", "iid_overlay", "parity_overlay")
TIMING_SOURCES = ("netradar_preamble_start", "mutability_12mhz_timestamp", "unavailable")

_REQUIRED = {
    "schema", "decoder", "run", "capture_sha256", "seq", "hex", "bits", "df", "type_code",
    "icao", "address_source", "crc", "corrected_bits", "received_hex", "sample_index",
    "timing", "signal", "position",
}


def downlink_format(hex_: str) -> int:
    first = int(hex_[:2], 16)
    df = first >> 3
    return 24 if df >= 24 else df  # DF24 uses only its two leading bits


def header(hex_: str) -> tuple[int, int | None, str | None, str]:
    """Return (DF, type code, AA-field ICAO, address source) without validating CRC."""
    df = downlink_format(hex_)
    if df in (17, 18) and len(hex_) == 28:
        return df, int(hex_[8:10], 16) >> 3, hex_[2:8], AA_FIELD
    if df == 11 and len(hex_) == 14:
        return df, None, hex_[2:8], AA_FIELD
    return df, None, None, PARITY_OVERLAY if df in (0, 4, 5, 16, 20, 21) else "unavailable"


def make_record(*, decoder: str, run: str, capture_sha256: str, seq: int, hex_: str,
                crc: str, corrected_bits: int | None, received_hex: str | None,
                sample_index: int | None, timing: str, signal: dict | None = None,
                position: dict | None = None, overlay_icao: str | None = None) -> dict:
    hex_ = hex_.upper()
    if len(hex_) not in (14, 28):
        raise ValueError(f"Mode S frames are 56 or 112 bits, got {len(hex_) * 4}")
    bytes.fromhex(hex_)
    if crc not in CRC_STATUSES:
        raise ValueError(f"Unknown CRC status {crc!r}")
    if timing not in TIMING_SOURCES or (timing == "unavailable") != (sample_index is None):
        raise ValueError("A sample index requires a timing source, and only then")
    if (crc == "corrected") != (corrected_bits is not None and corrected_bits > 0):
        raise ValueError("Corrected frames, and only they, carry a positive corrected-bit count")
    df, type_code, icao, address_source = header(hex_)
    if address_source == PARITY_OVERLAY:
        icao = overlay_icao.upper() if overlay_icao else None
    return {
        "schema": SCHEMA, "decoder": decoder, "run": run, "capture_sha256": capture_sha256,
        "seq": seq, "hex": hex_, "bits": len(hex_) * 4, "df": df, "type_code": type_code,
        "icao": icao, "address_source": address_source if icao else "unavailable",
        "crc": crc, "corrected_bits": corrected_bits,
        "received_hex": received_hex.upper() if received_hex else None,
        "sample_index": sample_index, "timing": timing, "signal": signal, "position": position,
    }


def write_jsonl(path: Path, records: Iterable[dict]) -> int:
    count = 0
    with path.open("w", encoding="utf-8") as stream:
        for record in records:
            stream.write(json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n")
            count += 1
    return count


def read_jsonl(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("schema") != SCHEMA or not _REQUIRED <= record.keys():
                raise ValueError(f"{path}:{number}: not a {SCHEMA} record")
            yield record
