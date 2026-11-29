"""Occurrence-aware differential matching of two decoders' validated frames.

A *report* is one record a decoder printed. A *reception* is one RF burst:
reports of identical bytes whose preamble starts lie less than one frame
(240 samples = 120 us at 2 MS/s) apart are the same burst, because one
transponder cannot transmit two overlapping frames and another aircraft's
frame differs in its address bits. NetRadar's detector can report a burst at
adjacent offsets, so reports are collapsed before matching.

With trustworthy timing on both sides, receptions are paired per byte string
in time order when their starts differ by at most ``tolerance`` samples
(maximum matching on a line). Repeated identical messages from one aircraft
(e.g. identical velocity squitters) are separate receptions hundreds of
milliseconds apart and are never merged. Without timing, only an aggregate
multiset comparison is possible: it counts occurrences per byte string and
cannot show that two occurrences are the same RF burst.
"""
from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
import math
import statistics

FRAME_SAMPLES = 240
_CRC_RANK = {"clean": 0, "iid_overlay": 1, "parity_overlay": 1, "corrected": 2}


def collapse(records: list[dict], frame_samples: int = FRAME_SAMPLES) -> list[dict]:
    """Group one decoder's reports into receptions (untimed reports stay single)."""
    timed = sorted((r for r in records if r["sample_index"] is not None),
                   key=lambda r: (r["hex"], r["sample_index"], r["seq"]))
    receptions: list[dict] = []
    for record in timed:
        last = receptions[-1] if receptions else None
        if last is not None and last["hex"] == record["hex"] and \
                record["sample_index"] - last["sample_index"] < frame_samples:
            last["reports"] += 1
            last["report_seqs"].append(record["seq"])
            if _CRC_RANK[record["crc"]] < _CRC_RANK[last["crc"]]:
                last["crc"] = record["crc"]  # a clean report outranks a corrected duplicate
            last["position"] = last["position"] or record["position"]
            continue
        receptions.append(_reception(record))
    receptions.extend(_reception(r) for r in records if r["sample_index"] is None)
    receptions.sort(key=lambda r: (r["sample_index"] is None, r["sample_index"] or 0, r["hex"]))
    return receptions


def _reception(record: dict) -> dict:
    return {key: record[key] for key in (
        "hex", "df", "type_code", "icao", "address_source", "crc", "sample_index", "position", "signal",
    )} | {"reports": 1, "report_seqs": [record["seq"]], "decoder": record["decoder"], "run": record["run"]}


def in_window(receptions: list[dict], end_sample: int) -> tuple[list[dict], list[dict]]:
    inside, outside = [], []
    for item in receptions:
        index = item["sample_index"]
        (inside if index is None or index < end_sample else outside).append(item)
    return inside, outside


def match_timed(a: list[dict], b: list[dict], tolerance: int) -> tuple[list[tuple[dict, dict]], list[dict], list[dict]]:
    by_hex_a, by_hex_b = defaultdict(list), defaultdict(list)
    for item in a:
        by_hex_a[item["hex"]].append(item)
    for item in b:
        by_hex_b[item["hex"]].append(item)
    pairs, only_a, only_b = [], [], []
    for hex_ in sorted(by_hex_a.keys() | by_hex_b.keys()):
        xs = sorted(by_hex_a.get(hex_, ()), key=lambda r: r["sample_index"])
        ys = sorted(by_hex_b.get(hex_, ()), key=lambda r: r["sample_index"])
        i = j = 0
        while i < len(xs) and j < len(ys):
            delta = ys[j]["sample_index"] - xs[i]["sample_index"]
            if abs(delta) <= tolerance:
                pairs.append((xs[i], ys[j]))
                i += 1
                j += 1
            elif delta < 0:
                only_b.append(ys[j])
                j += 1
            else:
                only_a.append(xs[i])
                i += 1
        only_a.extend(xs[i:])
        only_b.extend(ys[j:])
    key = lambda r: (r["sample_index"], r["hex"])  # noqa: E731
    return sorted(pairs, key=lambda p: key(p[0])), sorted(only_a, key=key), sorted(only_b, key=key)


def match_multiset(a: list[dict], b: list[dict]) -> tuple[int, Counter, Counter]:
    """Aggregate comparison: shared occurrences per byte string, no burst identity."""
    ca, cb = Counter(r["hex"] for r in a), Counter(r["hex"] for r in b)
    shared = sum((ca & cb).values())
    return shared, ca - cb, cb - ca


def conflicts(only_a: list[dict], only_b: list[dict], tolerance: int) -> list[tuple[dict, dict]]:
    """One-sided receptions at the same time with different bytes: one burst, two readings."""
    starts = [r["sample_index"] for r in only_b]
    found, used = [], set()
    for item in only_a:
        k = bisect_left(starts, item["sample_index"] - tolerance)
        while k < len(starts) and starts[k] <= item["sample_index"] + tolerance:
            if k not in used:
                used.add(k)
                found.append((item, only_b[k]))
                break
            k += 1
    return found


def haversine_km(a: dict, b: dict) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a["latitude"], a["longitude"], b["latitude"], b["longitude"]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0088 * math.asin(min(1.0, math.sqrt(h)))


def histogram(items, key) -> dict[str, int]:
    counts = Counter(key(item) for item in items)
    return {str(k): counts[k] for k in sorted(counts, key=lambda k: (k is None, k if k is not None else 0))}


def icao_sets(a: set, b: set) -> dict:
    return {"netradar": len(a), "reference": len(b), "shared": len(a & b),
            "netradar_only": sorted(a - b), "reference_only": sorted(b - a)}


def residual_summary(pairs: list[tuple[dict, dict]]) -> dict:
    residuals = [b["sample_index"] - a["sample_index"] for a, b in pairs]
    if not residuals:
        return {"pairs": 0, "median_samples": None, "min_samples": None, "max_samples": None}
    return {"pairs": len(residuals), "median_samples": statistics.median(residuals),
            "min_samples": min(residuals), "max_samples": max(residuals)}


def position_comparison(pairs: list[tuple[dict, dict]], a: list[dict], b: list[dict]) -> dict:
    distances = [haversine_km(x["position"], y["position"]) for x, y in pairs if x["position"] and y["position"]]
    return {
        "note": "NetRadar resolves global CPR pairs only; the reference may also use local CPR. "
                "A matched frame decoded by only one side reflects pairing policy, not detection.",
        "matched_frames_both_resolved": len(distances),
        "matched_frames_netradar_only_resolved": sum(1 for x, y in pairs if x["position"] and not y["position"]),
        "matched_frames_reference_only_resolved": sum(1 for x, y in pairs if y["position"] and not x["position"]),
        "max_disagreement_km": max(distances) if distances else None,
        "median_disagreement_km": statistics.median(distances) if distances else None,
        "icaos_with_position": icao_sets({r["icao"] for r in a if r["position"]},
                                         {r["icao"] for r in b if r["position"]}),
    }
