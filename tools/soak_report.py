#!/usr/bin/env python3
"""24-hour receiver soak report from the station's persistent records (issue #20).

Reads only what the production station already writes:
- the per-minute metrics history (``~/netradar-logs/metrics``, tools/metrics_history.py);
- receiver restarts (``~/.local/state/netradar/receiver-restarts.jsonl``);
- deployments (``~/.local/state/netradar/deployments.jsonl``);
- station events: power, network, voltage (``~/netradar-logs/events.jsonl``);
- optional soak metadata with declared fault injections (scripts/soak.sh).

It never fabricates evidence. Every gate is PASS, FAIL, INCOMPLETE (not enough
observed time) or NOT_MEASURED (this report cannot measure it). The overall verdict is
PASS only when the required duration was actually observed and every measured gate
passed.

    python3 tools/soak_report.py --since 1764000000 --hours 24 --out-dir ~/netradar-logs/soak/<id>
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import statistics
import sys
import time

try:
    from tools.metrics_history import load_snapshots
except ImportError:  # pragma: no cover - script mode
    from metrics_history import load_snapshots

LIVE_STATES = frozenset(("receiving", "no_valid_traffic"))
COUNTERS = {
    "acquisition": ("complex_samples", "emitted_samples", "queue_drop_events", "queue_dropped_samples"),
    "dsp": ("samples", "chunk_gaps", "gap_samples", "preamble_candidates", "df17_prefixes",
            "ppm_tied_rejects", "demodulated_frames"),
    "decoder": ("frames", "crc_clean", "crc_corrected_one_bit", "crc_rejected", "supported_df",
                "unsupported_df", "supported_tc", "unsupported_tc", "decoded_events",
                "cpr_successes", "cpr_failures"),
    "delivery": ("accepted", "rejected", "undelivered", "unconfirmed"),
}
ALTITUDE_BINS = ((0, 10_000, "<10k ft"), (10_000, 20_000, "10–20k ft"), (20_000, 30_000, "20–30k ft"),
                 (30_000, math.inf, "≥30k ft"))
RSS_GROWTH_LIMIT = 0.25          # last-tenth median vs first-tenth median
RECOVERY_LIMIT_SECONDS = 600     # declared fault -> live receiver again
MIN_DISK_FREE_BYTES = 1 << 30
# Acceptance gates this report must measure itself; NOT_MEASURED on any of them means
# the soak is INCOMPLETE, never PASS. The remaining gates need separate evidence.
REQUIRED_GATES = ("duration", "pinned_revision", "iq_sample_loss", "acquisition_throughput",
                  "receiver_availability", "delivery_losses", "unexplained_restarts",
                  "bounded_memory_storage", "fault_recovery")
MIN_THROUGHPUT_FRACTION = 0.95   # acquired / (elapsed x sample rate), as in receiver_ready
MIN_AVAILABILITY = 0.99          # live receiver share of observed time outside fault windows
RESTART_MATCH_SECONDS = 180      # a new capture this soon after a logged restart is that restart


def _read_jsonl(*paths: Path) -> list[dict]:
    items = []
    for path in paths:
        if path.exists():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    items.append(item)
    return items


def _percentile(values: list[float], percent: float) -> float | None:
    """Nearest-rank percentile, matching docs/FIELD_BASELINE.md."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(percent / 100 * len(ordered)) - 1)]


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0088 * math.asin(math.sqrt(a))


def bearing_deg(lat1, lon1, lat2, lon2) -> float:
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _capture(snapshot: dict) -> dict | None:
    return ((snapshot.get("diagnostics") or {}).get("capture")) or None


def _count(capture: dict, stage: str, name: str) -> int:
    value = ((capture.get("counters") or {}).get(stage) or {}).get(name)
    return value if type(value) is int else 0


def capture_totals(snapshots: list[dict], since: float, interval: float) -> tuple[dict, list[dict]]:
    """Sum counter increases per capture inside the window.

    A capture that started inside the window (start estimated as snapshot time minus
    its monotonic elapsed time, with one interval of tolerance) counts from zero.
    Otherwise its first in-window snapshot is the baseline, so pre-window activity is
    never counted. Activity after a capture's last snapshot (at most one interval) and
    before the first in-window snapshot of an older capture is not observed.
    """
    groups: dict[str, list[dict]] = {}
    started_inside: dict[str, bool] = {}
    for snapshot in snapshots:
        capture = _capture(snapshot)
        if capture is not None and capture.get("capture_id"):
            key = capture["capture_id"]
            if key not in groups:
                elapsed = capture.get("elapsed_seconds")
                started_inside[key] = (isinstance(elapsed, (int, float))
                                       and snapshot["at_unix"] - elapsed >= since - interval)
            groups.setdefault(key, []).append(capture)
    totals = {stage: dict.fromkeys(names, 0) for stage, names in COUNTERS.items()}
    totals["expected_samples"] = 0.0
    per_capture = []
    for capture_id, captures in groups.items():
        first, last = captures[0], captures[-1]
        baseline = None if started_inside[capture_id] else first
        entry = {"capture_id": capture_id, "source": last.get("source"), "run_status": last.get("run_status"),
                 "snapshots": len(captures)}
        for stage, names in COUNTERS.items():
            for name in names:
                delta = _count(last, stage, name) - (_count(baseline, stage, name) if baseline else 0)
                totals[stage][name] += max(0, delta)
        rate = last.get("sample_rate_hz") or 0
        elapsed = (last.get("elapsed_seconds") or 0) - ((baseline or {}).get("elapsed_seconds") or 0)
        entry["observed_seconds"] = round(max(0.0, elapsed), 1)
        totals["expected_samples"] += max(0.0, elapsed) * rate
        per_capture.append(entry)
    return totals, per_capture


def _in_fault_window(at: float, fault_times: list[float]) -> bool:
    return any(0 <= at - fault <= RECOVERY_LIMIT_SECONDS for fault in fault_times)


def coverage(snapshots: list[dict], since: float, until: float, interval: float,
             fault_times: list[float] = ()) -> dict:
    """Observed time, telemetry gaps and receiver availability, all from snapshot spacing.

    Availability excludes intervals starting within a declared fault's recovery window,
    where downtime is the expected result of the injected fault.
    """
    gaps = []
    observed = available = judged = judged_available = 0.0
    null_diagnostics = unsynced = 0
    previous = None
    for snapshot in snapshots:
        if snapshot.get("diagnostics") is None:
            null_diagnostics += 1
        if not snapshot.get("clock_synced", True):
            unsynced += 1
        if previous is not None:
            same_boot = snapshot.get("boot_id") == previous.get("boot_id")
            # Within one boot the monotonic clock is immune to NTP steps.
            if same_boot and isinstance(snapshot.get("monotonic"), (int, float)) and isinstance(
                    previous.get("monotonic"), (int, float)):
                gap = snapshot["monotonic"] - previous["monotonic"]
            else:
                gap = snapshot["at_unix"] - previous["at_unix"]
            if 0 < gap <= 2 * interval and same_boot:
                observed += gap
                live = (previous.get("diagnostics") or {}).get("receiver_state") in LIVE_STATES
                available += gap if live else 0.0
                if not _in_fault_window(previous["at_unix"], list(fault_times)):
                    judged += gap
                    judged_available += gap if live else 0.0
            elif gap > 0:
                gaps.append({"from_unix": previous["at_unix"], "to_unix": snapshot["at_unix"],
                             "seconds": round(gap, 1), "reboot": not same_boot})
        previous = snapshot
    edges = []
    if snapshots:
        if snapshots[0]["at_unix"] - since > 2 * interval:
            edges.append({"from_unix": since, "to_unix": snapshots[0]["at_unix"],
                          "seconds": round(snapshots[0]["at_unix"] - since, 1), "reboot": False})
        if until - snapshots[-1]["at_unix"] > 2 * interval:
            edges.append({"from_unix": snapshots[-1]["at_unix"], "to_unix": until,
                          "seconds": round(until - snapshots[-1]["at_unix"], 1), "reboot": False})
    return {
        "window_seconds": round(until - since, 1),
        "observed_seconds": round(observed, 1),
        "receiver_available_seconds": round(available, 1),
        "receiver_availability": None if not observed else round(available / observed, 5),
        "receiver_availability_outside_faults": None if not judged else round(judged_available / judged, 5),
        "snapshots": len(snapshots),
        "snapshots_without_diagnostics": null_diagnostics,
        "snapshots_with_unsynced_clock": unsynced,
        "telemetry_gaps": gaps + edges,
    }


def aircraft_summary(snapshots: list[dict], station: tuple[float, float] | None) -> dict:
    icaos, positioned = set(), set()
    distances, sectors, altitudes = [], defaultdict(list), defaultdict(list)
    position_samples = 0
    for snapshot in snapshots:
        for entry in snapshot.get("aircraft") or []:
            icao = entry.get("icao")
            if not icao:
                continue
            icaos.add(icao)
            position = entry.get("position")
            if not position:
                continue
            positioned.add(icao)
            position_samples += 1
            if station is not None:
                lat, lon, altitude = position
                distance = haversine_km(station[0], station[1], lat, lon)
                distances.append(distance)
                sectors[int(bearing_deg(station[0], station[1], lat, lon) // 30) * 30].append(distance)
                label = "unknown altitude" if altitude is None else next(
                    name for low, high, name in ALTITUDE_BINS if low <= altitude < high)
                altitudes[label].append(distance)

    def stats(values):
        return {"samples": len(values), "max_km": round(max(values), 1) if values else None,
                "p50_km": None if not values else round(_percentile(values, 50), 1),
                "p95_km": None if not values else round(_percentile(values, 95), 1)}

    summary = {
        "unique_icao": len(icaos),
        "positioned_icao": len(positioned),
        "position_resolution_rate": None if not icaos else round(len(positioned) / len(icaos), 4),
        "fresh_position_samples": position_samples,
        "range": None,
    }
    if station is not None:
        summary["range"] = {
            **stats(distances),
            "sectors_deg": {str(sector): stats(sectors.get(sector, [])) for sector in range(0, 360, 30)},
            "altitude_bins": {name: stats(altitudes.get(name, []))
                              for name in [b[2] for b in ALTITUDE_BINS] + ["unknown altitude"]},
            "method": "one sample per aircraft per snapshot with a position updated within the interval",
        }
    return summary


def resources_summary(snapshots: list[dict]) -> dict:
    hourly: dict[str, dict] = {}
    producer_rss, backend_rss, cpu, temperature, tracked = [], [], [], [], []
    masks = 0
    disk_free = []
    for snapshot in snapshots:
        host = snapshot.get("host") or {}
        diagnostics = snapshot.get("diagnostics") or {}
        producer = diagnostics.get("producer_resources") or {}
        backend = diagnostics.get("backend_resources") or {}
        hour = datetime.fromtimestamp(snapshot["at_unix"], tz=timezone.utc).strftime("%Y-%m-%d %H:00Z")
        bucket = hourly.setdefault(hour, {"cpu": [], "temp": [], "rss": []})
        if isinstance(host.get("cpu_percent"), (int, float)):
            cpu.append(host["cpu_percent"])
            bucket["cpu"].append(host["cpu_percent"])
        if isinstance(host.get("temperature_celsius"), (int, float)):
            temperature.append(host["temperature_celsius"])
            bucket["temp"].append(host["temperature_celsius"])
        if isinstance(host.get("disk_free_bytes"), int):
            disk_free.append(host["disk_free_bytes"])
        if isinstance(producer.get("rss_bytes"), int):
            producer_rss.append(producer["rss_bytes"])
            bucket["rss"].append(producer["rss_bytes"])
        if isinstance(backend.get("rss_bytes"), int):
            backend_rss.append(backend["rss_bytes"])
        if isinstance(producer.get("throttling_mask"), int):
            masks |= producer["throttling_mask"]
        if isinstance((diagnostics.get("backend") or {}).get("aircraft_tracked"), int):
            tracked.append(diagnostics["backend"]["aircraft_tracked"])

    def growth(values):
        if len(values) < 20:
            return None
        tenth = max(1, len(values) // 10)
        first, last = statistics.median(values[:tenth]), statistics.median(values[-tenth:])
        return None if not first else round(last / first - 1, 4)

    return {
        "cpu_percent": {"mean": None if not cpu else round(statistics.fmean(cpu), 2),
                        "p95": _percentile(cpu, 95), "max": max(cpu, default=None)},
        "temperature_celsius": {"max": max(temperature, default=None), "min": min(temperature, default=None)},
        "producer_rss_bytes": {"max": max(producer_rss, default=None), "growth": growth(producer_rss)},
        "backend_rss_bytes": {"max": max(backend_rss, default=None), "growth": growth(backend_rss)},
        "aircraft_tracked_max": max(tracked, default=None),
        "disk_free_bytes_min": min(disk_free, default=None),
        "throttling_mask_union": masks if (producer_rss or masks) else None,
        "hourly": [{"hour": hour,
                    "cpu_mean": None if not b["cpu"] else round(statistics.fmean(b["cpu"]), 1),
                    "temp_max": max(b["temp"], default=None),
                    "producer_rss_max": max(b["rss"], default=None)} for hour, b in sorted(hourly.items())],
    }


def _gate(status: str, detail: str) -> dict:
    return {"status": status, "detail": detail}


def evaluate(*, snapshots, restarts, deployments, events, faults, since, until,
             required_seconds, interval, station=None, meta=None) -> dict:
    fault_times = sorted(f["at_unix"] for f in faults)
    cov = coverage(snapshots, since, until, interval, fault_times)
    totals, per_capture = capture_totals(snapshots, since, interval) if snapshots else (
        {stage: dict.fromkeys(names, 0) for stage, names in COUNTERS.items()} | {"expected_samples": 0.0}, [])
    aircraft = aircraft_summary(snapshots, station)
    resources = resources_summary(snapshots)
    builds = sorted({json.dumps((s.get("diagnostics") or {}).get("build"), sort_keys=True)
                     for s in snapshots if (s.get("diagnostics") or {}).get("build")})
    commits = {json.loads(b).get("commit") for b in builds}
    dirty = any(json.loads(b).get("dirty") for b in builds)
    activations = [d for d in deployments if str(d.get("result", "")).startswith(("deployed", "rolled_back"))]

    def explained(at):
        return _in_fault_window(at, fault_times)

    unexplained = [r for r in restarts if not explained(r["at_unix"])]
    # Whole-service restarts (FastAPI died, OOM, unit restart) write no supervisor log line
    # but always start a new capture. A capture change not matching a logged restart is one.
    transitions = []
    previous_id = None
    for snapshot in snapshots:
        capture = _capture(snapshot)
        if capture is None or not capture.get("capture_id"):
            continue
        if previous_id is not None and capture["capture_id"] != previous_id:
            elapsed = capture.get("elapsed_seconds") if isinstance(capture.get("elapsed_seconds"), (int, float)) else 0
            transitions.append(snapshot["at_unix"] - elapsed)
        previous_id = capture["capture_id"]
    service_restarts = [at for at in transitions
                        if not any(0 <= at - r["at_unix"] <= RESTART_MATCH_SECONDS for r in restarts)]
    unexplained_service = [at for at in service_restarts if not explained(at)]
    gates = {}
    # Snapshots fall up to one interval after the window start and before its end.
    tolerance = 2 * interval
    complete = (cov["observed_seconds"] >= required_seconds - tolerance
                and cov["window_seconds"] >= required_seconds - tolerance)
    gates["duration"] = _gate(
        "PASS" if complete else "INCOMPLETE",
        f"observed {cov['observed_seconds'] / 3600:.2f} h of {required_seconds / 3600:.0f} h required "
        f"(window {cov['window_seconds'] / 3600:.2f} h, {len(cov['telemetry_gaps'])} telemetry gaps)")
    if not builds:
        gates["pinned_revision"] = _gate("NOT_MEASURED", "no build identity recorded")
    else:
        pinned = len(commits) == 1 and None not in commits and not dirty and not activations
        gates["pinned_revision"] = _gate(
            "PASS" if pinned else "FAIL",
            f"{len(commits)} commit(s) observed{', dirty build' if dirty else ''}, "
            f"{len(activations)} deployment/rollback(s) in the window")
    acquired = totals["acquisition"]["complex_samples"]
    dropped = totals["acquisition"]["queue_dropped_samples"]
    gaps = totals["dsp"]["chunk_gaps"]
    evidence = sum(entry["observed_seconds"] for entry in per_capture)
    if not acquired:
        gates["iq_sample_loss"] = _gate("NOT_MEASURED", "no acquired samples recorded")
    else:
        share = f" ({acquired / totals['expected_samples']:.4%} of expected)" if totals["expected_samples"] else ""
        detail = (f"{dropped} samples dropped by the application queue, {gaps} DSP gaps, {acquired:,} "
                  f"acquired{share} over {evidence / 3600:.2f} h of capture evidence")
        if dropped or gaps:
            status = "FAIL"
        else:
            # Zero observed drops is only proof for the time actually covered by snapshots.
            status = "PASS" if evidence >= required_seconds * 0.99 else "INCOMPLETE"
        gates["iq_sample_loss"] = _gate(status, detail)
    expected = totals["expected_samples"]
    if not expected:
        gates["acquisition_throughput"] = _gate("NOT_MEASURED", "no capture elapsed time recorded")
    else:
        fraction = acquired / expected
        gates["acquisition_throughput"] = _gate(
            "PASS" if fraction >= MIN_THROUGHPUT_FRACTION else "FAIL",
            f"{fraction:.4%} of elapsed x sample rate acquired (minimum {MIN_THROUGHPUT_FRACTION:.0%}); "
            "a shortfall means samples lost upstream of the application queue")
    availability = cov["receiver_availability_outside_faults"]
    if availability is None:
        gates["receiver_availability"] = _gate("NOT_MEASURED", "no observed time outside fault windows")
    else:
        gates["receiver_availability"] = _gate(
            "PASS" if availability >= MIN_AVAILABILITY else "FAIL",
            f"receiver live {availability:.3%} of observed time outside declared fault windows "
            f"(minimum {MIN_AVAILABILITY:.0%}; snapshot resolution)")
    delivery = totals["delivery"]
    losses = delivery["rejected"] + delivery["undelivered"] + delivery["unconfirmed"]
    if not per_capture:
        gates["delivery_losses"] = _gate("NOT_MEASURED", "no capture counters recorded")
    else:
        gates["delivery_losses"] = _gate(
            "PASS" if losses == 0 else "FAIL",
            f"{delivery['accepted']:,} accepted, {delivery['rejected']} rejected, {delivery['undelivered']} "
            f"undelivered, {delivery['unconfirmed']} unconfirmed")
    gates["unexplained_restarts"] = _gate(
        "PASS" if not unexplained and not unexplained_service else "FAIL",
        f"{len(restarts)} receiver restarts in the supervisor log, {len(service_restarts)} other capture "
        f"restarts (whole service); {len(unexplained) + len(unexplained_service)} not within "
        f"{RECOVERY_LIMIT_SECONDS // 60} min after a declared fault")
    rss_growth = [g for g in (resources["producer_rss_bytes"]["growth"], resources["backend_rss_bytes"]["growth"])
                  if g is not None]
    tracked = resources["aircraft_tracked_max"]
    disk = resources["disk_free_bytes_min"]
    disk_text = "unknown" if disk is None else f"{disk / 2**30:.1f} GiB"
    if not rss_growth:
        gates["bounded_memory_storage"] = _gate("NOT_MEASURED", "fewer than 20 RSS samples")
    else:
        ok = (max(rss_growth) <= RSS_GROWTH_LIMIT and (tracked is None or tracked <= 4096)
              and (disk is None or disk >= MIN_DISK_FREE_BYTES))
        gates["bounded_memory_storage"] = _gate(
            "PASS" if ok else "FAIL",
            f"RSS growth max {max(rss_growth):+.1%} (limit {RSS_GROWTH_LIMIT:+.0%}), aircraft tracked max "
            f"{tracked}, disk free min {disk_text}")
    recoveries = []
    for at in fault_times:
        live = next((s["at_unix"] for s in snapshots if s["at_unix"] > at
                     and (s.get("diagnostics") or {}).get("receiver_state") in LIVE_STATES), None)
        recoveries.append({"fault_at_unix": at, "recovered_after_seconds": None if live is None else round(live - at, 1)})
    if not faults:
        gates["fault_recovery"] = _gate("NOT_MEASURED", "no fault injection declared (scripts/soak.sh fault)")
    else:
        slow = [r for r in recoveries if r["recovered_after_seconds"] is None
                or r["recovered_after_seconds"] > RECOVERY_LIMIT_SECONDS]
        gates["fault_recovery"] = _gate("PASS" if not slow else "FAIL",
                                        f"{len(faults) - len(slow)}/{len(faults)} faults recovered within "
                                        f"{RECOVERY_LIMIT_SECONDS // 60} min (snapshot resolution)")
    gates["no_stale_positions_as_fresh"] = _gate(
        "NOT_MEASURED", "enforced by backend ordering and the recorder's freshness rule; covered by unit tests")
    gates["regression_tests"] = _gate("NOT_MEASURED", "run the Python and frontend suites for the soaked commit")

    statuses = [gate["status"] for gate in gates.values()]
    if "FAIL" in statuses:
        verdict = "FAIL"
    elif not complete or any(gates[name]["status"] != "PASS" for name in REQUIRED_GATES):
        verdict = "INCOMPLETE"
    else:
        verdict = "PASS"
    decoder = totals["decoder"]
    return {
        "schema": "netradar.soak_report/1",
        "generated_at_unix": round(time.time(), 3),
        "since_unix": since, "until_unix": until, "required_seconds": required_seconds,
        "verdict": verdict,
        "gates": gates,
        "meta": meta or {},
        "builds_observed": [json.loads(b) for b in builds],
        "coverage": cov,
        "counters": totals,
        "rates": {
            "crc_valid_frames": decoder["crc_clean"] + decoder["crc_corrected_one_bit"],
            "crc_rejected_fraction": None if not decoder["frames"] else round(decoder["crc_rejected"] / decoder["frames"], 5),
            "cpr_success_fraction": None if not (decoder["cpr_successes"] + decoder["cpr_failures"]) else round(
                decoder["cpr_successes"] / (decoder["cpr_successes"] + decoder["cpr_failures"]), 4),
        },
        "captures": per_capture,
        "aircraft": aircraft,
        "resources": resources,
        "restarts": restarts,
        "fault_recoveries": recoveries,
        "service_restarts_unix": [round(at, 1) for at in service_restarts],
        "deployments": deployments,
        "station_events": [{k: e.get(k) for k in ("at", "kind", "text")} for e in events],
    }


def _fmt_time(unix: float | None) -> str:
    return "—" if unix is None else datetime.fromtimestamp(unix, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def markdown(report: dict) -> str:
    cov, counters, aircraft, resources = report["coverage"], report["counters"], report["aircraft"], report["resources"]
    lines = [
        f"# Receiver soak report — {report['verdict']}",
        "",
        f"Window {_fmt_time(report['since_unix'])} → {_fmt_time(report['until_unix'])}, "
        f"{report['required_seconds'] / 3600:.0f} h required. Commits observed: "
        + (", ".join(f"`{(b.get('commit') or 'unknown')[:12]}`" + (" (dirty)" if b.get("dirty") else "")
                     for b in report["builds_observed"]) or "unknown") + ".",
    ]
    if report["meta"].get("config"):
        lines.append("Receiver configuration: " + ", ".join(f"`{k}={v}`" for k, v in report["meta"]["config"].items()) + ".")
    lines += ["", "## Gates", "", "| Gate | Status | Evidence |", "| --- | --- | --- |"]
    lines += [f"| {name} | **{gate['status']}** | {gate['detail']} |" for name, gate in report["gates"].items()]
    acq, dsp, dec, dlv = (counters[s] for s in ("acquisition", "dsp", "decoder", "delivery"))
    availability = cov["receiver_availability"]
    availability = "—" if availability is None else f"{availability:.3%}"
    resolution = aircraft["position_resolution_rate"]
    resolution = "—" if resolution is None else f"{resolution:.1%}"
    lines += [
        "", "## Availability and telemetry", "",
        f"- Observed {cov['observed_seconds'] / 3600:.2f} h in {cov['snapshots']} snapshots; receiver live "
        f"{availability} of observed time.",
        f"- Snapshots without diagnostics (backend unreachable): {cov['snapshots_without_diagnostics']}; "
        f"with an unsynchronized clock: {cov['snapshots_with_unsynced_clock']}.",
        f"- Telemetry gaps: {len(cov['telemetry_gaps'])}"
        + "".join(f"\n  - {_fmt_time(g['from_unix'])} → {_fmt_time(g['to_unix'])} ({g['seconds']:.0f} s"
                  f"{', reboot' if g['reboot'] else ''})" for g in cov["telemetry_gaps"][:20]),
        f"- Receiver restarts: {len(report['restarts'])}"
        + "".join(f"\n  - {_fmt_time(r.get('at_unix'))} exit {r.get('exit_code')} after {r.get('run_seconds')} s"
                  for r in report["restarts"][:20]),
        "", "## Acquisition and decoding", "",
        f"- Complex samples acquired {acq['complex_samples']:,}, emitted {acq['emitted_samples']:,}, "
        f"processed by DSP {dsp['samples']:,}; expected {counters['expected_samples']:,.0f}.",
        f"- Application queue drops: {acq['queue_dropped_samples']:,} samples in {acq['queue_drop_events']} episodes; "
        f"DSP gaps {dsp['chunk_gaps']}.",
        f"- Preamble candidates {dsp['preamble_candidates']:,}, DF17 prefixes {dsp['df17_prefixes']:,}, "
        f"tied-bit rejects {dsp['ppm_tied_rejects']:,}, demodulated {dsp['demodulated_frames']:,}.",
        f"- CRC clean {dec['crc_clean']:,}, corrected {dec['crc_corrected_one_bit']:,}, rejected {dec['crc_rejected']:,}; "
        f"unsupported DF {dec['unsupported_df']:,}, unsupported TC {dec['unsupported_tc']:,}; "
        f"CPR resolved {dec['cpr_successes']:,} / failed {dec['cpr_failures']:,}.",
        f"- Delivery accepted {dlv['accepted']:,}, rejected {dlv['rejected']:,}, undelivered {dlv['undelivered']:,}, "
        f"unconfirmed {dlv['unconfirmed']:,}.",
        "", "## Aircraft and coverage", "",
        f"- Unique ICAO {aircraft['unique_icao']}, with at least one fresh position {aircraft['positioned_icao']} "
        f"({resolution}).",
    ]
    rng = aircraft["range"]
    if rng is None:
        lines.append("- Range not computed: no station coordinates given (`--station-lat/--station-lon`).")
    else:
        lines += [f"- Range from {rng['samples']} position samples: max {rng['max_km']} km, p50 {rng['p50_km']} km, "
                  f"p95 {rng['p95_km']} km ({rng['method']}).", "",
                  "| Sector | Samples | Max km | p95 km |", "| --- | ---: | ---: | ---: |"]
        lines += [f"| {s}–{int(s) + 30}° | {v['samples']} | {v['max_km'] or '—'} | {v['p95_km'] or '—'} |"
                  for s, v in rng["sectors_deg"].items()]
        lines += ["", "| Altitude | Samples | Max km | p95 km |", "| --- | ---: | ---: | ---: |"]
        lines += [f"| {name} | {v['samples']} | {v['max_km'] or '—'} | {v['p95_km'] or '—'} |"
                  for name, v in rng["altitude_bins"].items()]
    cpu, temp = resources["cpu_percent"], resources["temperature_celsius"]
    mask = resources["throttling_mask_union"]
    mask = "—" if mask is None else hex(mask)
    lines += [
        "", "## Resources", "",
        f"- Host CPU mean {cpu['mean']} %, p95 {cpu['p95']} %, max {cpu['max']} %; temperature max {temp['max']} °C.",
        f"- Producer RSS max {resources['producer_rss_bytes']['max']} B (growth {resources['producer_rss_bytes']['growth']}), "
        f"backend RSS max {resources['backend_rss_bytes']['max']} B (growth {resources['backend_rss_bytes']['growth']}).",
        f"- Throttling mask union {mask}; "
        f"aircraft tracked max {resources['aircraft_tracked_max']}; disk free min {resources['disk_free_bytes_min']} B.",
        "", "| Hour (UTC) | CPU mean % | Temp max °C | Producer RSS max |", "| --- | ---: | ---: | ---: |",
    ]
    lines += [f"| {h['hour']} | {h['cpu_mean']} | {h['temp_max']} | {h['producer_rss_max']} |" for h in resources["hourly"]]
    if report["deployments"]:
        lines += ["", "## Deployments during the window", ""]
        lines += [f"- {_fmt_time(d.get('at_unix'))} {d.get('result')} {str(d.get('to'))[:12]}" for d in report["deployments"]]
    if report["station_events"]:
        lines += ["", "## Station events", ""]
        lines += [f"- {_fmt_time(e.get('at'))} {e.get('text')}" for e in report["station_events"][:50]]
    lines += ["", "PASS requires the full duration observed and every required gate "
              f"({', '.join(REQUIRED_GATES)}) passing. Other NOT_MEASURED gates need separate evidence "
              "before #20 can be closed.", ""]
    return "\n".join(lines)


def build(args) -> dict:
    meta = {}
    if args.meta and Path(args.meta).exists():
        meta = json.loads(Path(args.meta).read_text())
    since = args.since if args.since is not None else meta.get("started_at_unix")
    if since is None:
        raise SystemExit("soak_report: --since or --meta with started_at_unix is required")
    hours = args.hours if args.hours is not None else meta.get("hours", 24)
    until = args.until if args.until is not None else min(time.time(), since + hours * 3600)
    window = sorted((s for s in load_snapshots(Path(args.metrics_dir)) if since <= s.get("at_unix", -1) <= until),
                    key=lambda s: s.get("at_unix", 0))

    def in_window(items, key):
        return [i for i in items if isinstance(i.get(key), (int, float)) and since <= i[key] <= until]

    state = Path(args.state_dir)
    station = None
    if args.station_lat is not None and args.station_lon is not None:
        station = (args.station_lat, args.station_lon)
    return evaluate(
        snapshots=window,
        restarts=in_window(_read_jsonl(state / "receiver-restarts.jsonl.1", state / "receiver-restarts.jsonl"), "at_unix"),
        deployments=in_window(_read_jsonl(state / "deployments.jsonl.1", state / "deployments.jsonl"), "at_unix"),
        events=in_window(_read_jsonl(Path(args.log_dir) / "events.jsonl.1", Path(args.log_dir) / "events.jsonl"), "at"),
        faults=[f for f in meta.get("faults", []) if since <= f.get("at_unix", -1) <= until],
        since=since, until=until, required_seconds=hours * 3600, interval=args.interval,
        station=station, meta=meta,
    )


def main(argv=None) -> int:
    home = Path.home()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--meta", help="Soak metadata written by scripts/soak.sh start")
    parser.add_argument("--since", type=float, help="Window start, Unix seconds")
    parser.add_argument("--until", type=float, help="Window end (default: since + hours, or now)")
    parser.add_argument("--hours", type=float, help="Required observed duration (default 24)")
    parser.add_argument("--log-dir", default=str(home / "netradar-logs"))
    parser.add_argument("--metrics-dir", help="Default: <log dir>/metrics")
    parser.add_argument("--state-dir", default=str(home / ".local/state/netradar"))
    parser.add_argument("--interval", type=float, default=60.0, help="Nominal snapshot interval")
    parser.add_argument("--station-lat", type=float)
    parser.add_argument("--station-lon", type=float)
    parser.add_argument("--out-dir", help="Write report.json and report.md here instead of stdout")
    args = parser.parse_args(argv)
    args.metrics_dir = args.metrics_dir or str(Path(args.log_dir) / "metrics")
    report = build(args)
    if args.out_dir:
        out = Path(args.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        (out / "report.md").write_text(markdown(report))
        print(f"{report['verdict']}: {out / 'report.md'}")
    else:
        print(markdown(report))
    return {"PASS": 0, "INCOMPLETE": 3, "FAIL": 1}[report["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
