"""Build the differential comparison sections and render them as Markdown."""
from __future__ import annotations

import hashlib
import json

from tools.diffbench import matching as m

REPORT_SCHEMA = "netradar.diffbench-report/1"
DF17 = 17


def _df17(items):
    return [r for r in items if r["df"] == DF17]


def _side_summary(records: list[dict], receptions: list[dict], outside: list[dict]) -> dict:
    return {
        "reported_frames": len(records),
        "reported_by_crc": m.histogram(records, lambda r: r["crc"]),
        "receptions_in_window": len(receptions),
        "receptions_outside_window": len(outside),
        "duplicate_reports_collapsed": sum(r["reports"] - 1 for r in receptions + outside),
        "untimed_reports": sum(1 for r in records if r["sample_index"] is None),
        "df_distribution": m.histogram(receptions, lambda r: r["df"]),
    }


def _one_sided(items: list[dict], limit: int) -> list[dict]:
    keep = ("hex", "df", "type_code", "icao", "crc", "sample_index", "reports", "signal")
    return [{k: item[k] for k in keep} for item in items[:limit]]


def _detection(a: list[dict], b: list[dict], *, tolerance: int, timed: bool, limit: int,
               label_a: str, label_b: str) -> dict:
    if not timed:
        shared, extra_a, extra_b = m.match_multiset(a, b)
        return {
            "method": "aggregate_multiset",
            "limitation": "No trustworthy timing: occurrences are counted per byte string. A shared "
                          "count does not prove the two decoders heard the same RF burst.",
            label_a: len(a), label_b: len(b), "shared_occurrences": shared,
            f"{label_a}_only_occurrences": sum(extra_a.values()),
            f"{label_b}_only_occurrences": sum(extra_b.values()),
        }
    pairs, only_a, only_b = m.match_timed(a, b, tolerance)
    clash = m.conflicts(only_a, only_b, tolerance)
    return {
        "method": "timed_occurrence_matching",
        "tolerance_samples": tolerance,
        label_a: len(a), label_b: len(b),
        "shared_receptions": len(pairs),
        f"{label_a}_only_receptions": len(only_a),
        f"{label_b}_only_receptions": len(only_b),
        "same_burst_different_bytes": len(clash),
        "timing_residual_reference_minus_netradar": m.residual_summary(pairs),
        "type_codes": {
            "shared": m.histogram([x for x, _ in pairs], lambda r: r["type_code"]),
            f"{label_a}_only": m.histogram(only_a, lambda r: r["type_code"]),
            f"{label_b}_only": m.histogram(only_b, lambda r: r["type_code"]),
        },
        "examples": {
            f"{label_a}_only": _one_sided(only_a, limit),
            f"{label_b}_only": _one_sided(only_b, limit),
            "same_burst_different_bytes": [
                {"netradar": _one_sided([x], 1)[0], "reference": _one_sided([y], 1)[0]} for x, y in clash[:limit]
            ],
        },
        "_pairs": pairs,
    }


def compare(netradar_records: list[dict], reference_runs: dict[str, list[dict]], *, window_end: int,
            tolerance: int, example_limit: int, reference_timed: bool) -> dict:
    """Separate detection, CRC-correction, protocol-coverage and position differences."""
    n_all, n_out = m.in_window(m.collapse(netradar_records), window_end)
    sections: dict = {"window": {"preamble_start_exclusive_end_sample": window_end,
                                 "rule": "frames starting at or after this sample are outside the "
                                         "region both decoders can report and are not compared"}}
    sections["netradar"] = _side_summary(netradar_records, n_all, n_out)
    n_clean = [r for r in _df17(n_all) if r["crc"] == "clean"]
    n_df17 = _df17(n_all)
    for run, records in reference_runs.items():
        r_all, r_out = m.in_window(m.collapse(records), window_end)
        r_df17 = _df17(r_all)
        section = {"summary": _side_summary(records, r_all, r_out)}
        if run == "nofix":
            detection = _detection(n_clean, r_df17, tolerance=tolerance, timed=reference_timed,
                                   limit=example_limit, label_a="netradar", label_b="reference")
            detection.pop("_pairs", None)
            section["df17_crc_clean_detection"] = {
                "question": "Which zero-remainder DF17 frames did each demodulator recover from the same bytes?",
                **detection,
            }
        if run == "fix":
            detection = _detection(n_df17, r_df17, tolerance=tolerance, timed=reference_timed,
                                   limit=example_limit, label_a="netradar", label_b="reference")
            pairs = detection.pop("_pairs", [])
            section["df17_with_correction"] = {
                "question": "How do clean plus corrected DF17 frames compare under each decoder's own "
                            "correction policy (NetRadar: 1 bit, ICAO heard clean within 60 s; "
                            "reference: --fix 1 bit)?",
                **detection,
                "netradar_corrected_receptions": sum(1 for r in n_df17 if r["crc"] == "corrected"),
                "reference_corrected_receptions": sum(1 for r in r_df17 if r["crc"] == "corrected"),
                "shared_by_crc_status": m.histogram(pairs, lambda p: f"netradar_{p[0]['crc']}/reference_{p[1]['crc']}"),
            }
            if reference_timed:
                section["positions"] = m.position_comparison(pairs, n_df17, r_df17)
        aa = lambda items, dfs: {r["icao"] for r in items if r["df"] in dfs and r["icao"]}  # noqa: E731
        n_icaos = aa(n_df17, {17})
        section["icaos_df17"] = m.icao_sets(n_icaos, aa(r_df17, {17}))
        other = aa(r_all, {11, 18}) - aa(r_all, {17}) - n_icaos
        section["protocol_coverage"] = {
            "note": "NetRadar decodes only 112-bit DF17. Other formats are protocol-coverage "
                    "differences, not detection misses.",
            "reference_receptions_by_df": m.histogram(r_all, lambda r: r["df"]),
            "reference_non_df17_receptions": sum(1 for r in r_all if r["df"] != DF17),
            "reference_aa_icaos_only_from_df11_or_df18": sorted(other),
            "reference_parity_overlay_receptions": sum(1 for r in r_all if r["address_source"] == "parity_overlay"),
        }
        sections[f"reference_{run}"] = section
    return sections


def ground_truth(expected: list[dict], netradar_records: list[dict], reference_runs: dict[str, list[dict]],
                 *, tolerance: int, window_end: int) -> dict:
    """Synthetic fixtures only: evaluate each decoder against generator truth (never an input)."""
    truth = [{"hex": e["hex"].upper(), "sample_index": e["sample_index"]} for e in expected]
    inside = [t for t in truth if t["sample_index"] < window_end]
    result = {"expected_frames": len(truth), "expected_in_window": len(inside)}
    runs = {"netradar": netradar_records, **{f"reference_{k}": v for k, v in reference_runs.items()}}
    for name, records in runs.items():
        receptions = [r for r in m.collapse(records) if r["sample_index"] is not None]
        window = truth if name == "netradar" else inside
        pairs, missed, extra = m.match_timed(window, receptions, tolerance)
        result[name] = {"evaluated_against": len(window), "found": len(pairs), "missed": len(missed),
                        "extra_receptions": len(extra),
                        "missed_by_df": m.histogram(missed, lambda t: int(t["hex"][:2], 16) >> 3),
                        "missed_sample_indices": [t["sample_index"] for t in missed]}
    return result


def digest(sections: dict) -> str:
    """Hash of the deterministic comparison content, for reproducibility checks."""
    canonical = json.dumps(sections, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _fmt(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.3f}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def markdown(report: dict) -> str:
    cap = report["capture"]
    lines = [
        "# NetRadar differential benchmark",
        "",
        f"- Status: **{report['status']}**" + (f" — {report['error']}" if report.get("error") else ""),
        f"- Input mode: **{report['input_mode']}** (reference read the recorded bytes unmodified)"
        if report["input_mode"] == "identical_bytes" else f"- Input mode: **{report['input_mode']}**",
        f"- Capture: `{cap['path']}`",
        f"- SHA-256: `{cap['sha256']}` (verified unchanged after all runs: {report.get('capture_unchanged')})",
        f"- {cap['size_bytes']:,} bytes, {cap['complex_samples']:,} complex samples, "
        f"{cap['sample_rate_hz']:,} S/s, {cap['center_frequency_hz']:,} Hz, "
        f"{cap['duration_seconds']:.3f} s, source `{cap['source']}`, metadata from {cap['metadata_origin']}",
        f"- NetRadar revision: `{report['netradar']['revision']}`"
        + (" (dirty tree)" if report["netradar"].get("dirty") else ""),
    ]
    ref = report.get("reference")
    if ref and ref.get("identity"):
        ident = ref["identity"]
        lines.append(f"- Reference: {ident['implementation']} {ident['reported_version']} "
                     f"(`{ident['executable_sha256'][:16]}…`)")
    lines += ["", "Reproduce:", "", "```sh", report["command"], "```", ""]
    perf = report.get("performance", {})
    if perf:
        lines += ["## Processing cost (this machine: " + report["host"]["description"] + ")", "",
                  "| Run | Exit | Wall s | CPU s | Peak RSS MiB | × real time |",
                  "| --- | ---: | ---: | ---: | ---: | ---: |"]
        for name, run in perf.items():
            rss = run["peak_rss_bytes"] / 2**20 if run.get("peak_rss_bytes") is not None else None
            lines.append(f"| {name} | {_fmt(run.get('exit_code'))}{' (timeout)' if run.get('timed_out') else ''} | "
                         f"{_fmt(run.get('wall_seconds'))} | {_fmt(run.get('cpu_seconds'))} | {_fmt(rss)} | "
                         f"{_fmt(run.get('real_time_factor'))} |")
        lines += ["", "× real time = capture duration / wall time, including process start-up.", ""]
    sections = report.get("comparison")
    if sections:
        lines += ["## Comparison", "",
                  f"Compared region: preamble starts below sample "
                  f"{sections['window']['preamble_start_exclusive_end_sample']:,}.", ""]
        nr = sections["netradar"]
        lines += [f"NetRadar reported {nr['reported_frames']:,} validated DF17 frames "
                  f"({nr['duplicate_reports_collapsed']:,} duplicate reports of one burst collapsed), "
                  f"{nr['receptions_in_window']:,} receptions in the compared region and "
                  f"{nr['receptions_outside_window']:,} after it.", ""]
        for run in ("nofix", "fix"):
            section = sections.get(f"reference_{run}")
            if not section:
                continue
            summary = section["summary"]
            lines += [f"### Reference run `{run}`", "",
                      f"{summary['reported_frames']:,} frames reported, "
                      f"{summary['receptions_in_window']:,} receptions in region; DF: "
                      + (", ".join(f"DF{k} {v}" for k, v in summary["df_distribution"].items()) or "none"), ""]
            for key, title in (("df17_crc_clean_detection", "DF17 CRC-clean detection (common subset)"),
                               ("df17_with_correction", "DF17 with each decoder's correction policy")):
                d = section.get(key)
                if not d:
                    continue
                lines += [f"**{title}** — {d['method']}", ""]
                if d["method"] == "timed_occurrence_matching":
                    lines += ["| Shared | NetRadar only | Reference only | Same burst, different bytes |",
                              "| ---: | ---: | ---: | ---: |",
                              f"| {d['shared_receptions']:,} | {d['netradar_only_receptions']:,} | "
                              f"{d['reference_only_receptions']:,} | {d['same_burst_different_bytes']:,} |", ""]
                    res = d["timing_residual_reference_minus_netradar"]
                    if res["pairs"]:
                        lines += [f"Timing residual (reference − NetRadar): median {res['median_samples']}, "
                                  f"range {res['min_samples']}…{res['max_samples']} samples.", ""]
                else:
                    lines += [f"Shared occurrences {d['shared_occurrences']:,}; NetRadar only "
                              f"{d['netradar_only_occurrences']:,}; reference only "
                              f"{d['reference_only_occurrences']:,}. {d['limitation']}", ""]
                if key == "df17_with_correction":
                    lines += [f"Corrected receptions: NetRadar {d['netradar_corrected_receptions']:,}, "
                              f"reference {d['reference_corrected_receptions']:,}.", ""]
            icaos = section["icaos_df17"]
            cov = section["protocol_coverage"]
            lines += [f"DF17 ICAOs: NetRadar {icaos['netradar']}, reference {icaos['reference']}, "
                      f"shared {icaos['shared']}, NetRadar-only {len(icaos['netradar_only'])}, "
                      f"reference-only {len(icaos['reference_only'])}.",
                      f"Protocol coverage: {cov['reference_non_df17_receptions']:,} reference receptions in "
                      f"formats NetRadar does not decode; "
                      f"{len(cov['reference_aa_icaos_only_from_df11_or_df18'])} ICAOs seen only via DF11/DF18.", ""]
            if pos := section.get("positions"):
                lines += [f"Positions on matched frames: both resolved {pos['matched_frames_both_resolved']}, "
                          f"max disagreement {_fmt(pos['max_disagreement_km'])} km.", ""]
    if gt := report.get("ground_truth"):
        lines += ["## Synthetic ground truth (evaluation only)", "",
                  "| Decoder run | Evaluated | Found | Missed (by DF) | Extra |",
                  "| --- | ---: | ---: | --- | ---: |"]
        for name, row in gt.items():
            if isinstance(row, dict):
                by_df = ", ".join(f"DF{k}: {v}" for k, v in row["missed_by_df"].items()) or "0"
                lines.append(f"| {name} | {row['evaluated_against']} | {row['found']} | {by_df} | "
                             f"{row['extra_receptions']} |")
        lines.append("")
    funnel = report.get("netradar_funnel")
    if funnel:
        lines += ["## NetRadar loss funnel", "", "| Stage | Counter | Count |", "| --- | --- | ---: |"]
        for stage in ("dsp", "decoder"):
            for key, value in funnel["stages"][stage]["counters"].items():
                lines.append(f"| {stage} | {key} | {value:,} |")
        lines.append("")
    lines += ["## Interpretation limits", ""] + [f"- {item}" for item in report["limitations"]] + [""]
    return "\n".join(lines)
