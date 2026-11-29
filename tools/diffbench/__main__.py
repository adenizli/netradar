"""Offline differential benchmark: NetRadar vs a pinned reference decoder on identical CU8 bytes.

Example:
  python -m tools.diffbench --capture fixtures/synthetic_adsb_2msps.cu8 \\
      --reference-bin .netradar-run/reference/dump1090-mutability-v1.14/dump1090

Exit status: 0 report complete; 2 invalid input or usage; 3 a decoder run
failed or timed out (report still written); 4 reference incompatible with the
exact input bytes or missing.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import shlex
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.diffbench import report as rep  # noqa: E402
from tools.diffbench.capture import load_capture, sha256_file  # noqa: E402
from tools.diffbench.process import run_bounded  # noqa: E402
from tools.diffbench.records import read_jsonl, write_jsonl  # noqa: E402
from tools.diffbench.reference import PROFILES, IncompatibleInput, ReferenceDecoder  # noqa: E402

DEFAULT_OUTPUT_ROOT = ROOT / ".netradar-run" / "diffbench"
LIMITATIONS = [
    "The reference is an independent oracle, not ground truth: NetRadar-only receptions are not "
    "automatically false positives and reference-only receptions are not proven missed transmissions.",
    "Only 112-bit DF17 is compared for detection. Other downlink formats are reported as protocol "
    "coverage and do not count against NetRadar's detector.",
    "The CRC-clean comparison is policy-free (zero remainder on both sides). Corrected frames follow "
    "each decoder's own policy and are reported separately.",
    "Signal levels are relative digital dBFS from the reference only; NetRadar exposes no per-frame "
    "level yet. Neither is calibrated RF power.",
    "Wall-clock and CPU figures belong to the machine named in the report, not to the Raspberry Pi.",
]


def _git(*args: str) -> str | None:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                              timeout=10, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _host() -> dict:
    return {"system": platform.system(), "machine": platform.machine(), "python": platform.python_version(),
            "description": f"{platform.system()} {platform.machine()}, Python {platform.python_version()}"}


def _netradar_run(capture, workdir: Path, timeout: float, chunk_samples: int) -> tuple[dict, dict | None]:
    records = workdir / "netradar-frames.jsonl"
    summary = workdir / "netradar-summary.json"
    argv = [sys.executable, "-m", "tools.diffbench.netradar_run", "--capture", str(capture.path),
            "--capture-sha256", capture.sha256, "--capture-id", f"diffbench-{capture.sha256[:16]}",
            "--source", capture.source, "--sample-rate-hz", str(capture.sample_rate_hz),
            "--center-frequency-hz", str(capture.center_frequency_hz), "--chunk-samples", str(chunk_samples),
            "--records", str(records), "--summary", str(summary)]
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": str(ROOT), "LC_ALL": "C"}
    result = run_bounded(argv, stdout_path=workdir / "netradar.stdout.txt",
                         stderr_path=workdir / "netradar.stderr.txt", timeout_seconds=timeout,
                         cwd=ROOT, env=env)
    data = json.loads(summary.read_text()) if result["ok"] and summary.is_file() else None
    return result, data


def _attach_positions(records: list[dict], positions: list[dict]) -> None:
    index = {(p["hex"], p["sample_index"]): p for p in positions}
    for record in records:
        if (found := index.get((record["hex"], record["sample_index"]))) is not None:
            record["position"] = {k: found[k] for k in ("latitude", "longitude", "method")}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.diffbench",
                                     description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--capture", type=Path, required=True, help="CU8 recording (sidecar .json honored)")
    parser.add_argument("--sample-rate-hz", type=int, help="Required when the capture has no sidecar")
    parser.add_argument("--center-frequency-hz", type=int)
    parser.add_argument("--reference", choices=sorted(PROFILES), default="dump1090-mutability")
    parser.add_argument("--reference-bin", type=Path,
                        default=ROOT / ".netradar-run/reference/dump1090-mutability-v1.14/dump1090")
    parser.add_argument("--reference-modes", default="nofix,fix",
                        help="Comma-separated reference runs: nofix (CRC-clean only), fix (1-bit correction)")
    parser.add_argument("--allow-unpinned-reference", action="store_true")
    parser.add_argument("--matching", choices=("timed", "multiset"), default="timed",
                        help="multiset ignores timing (aggregate only; cannot identify bursts)")
    parser.add_argument("--tolerance-samples", type=int, default=8,
                        help="Max preamble-start difference for the same burst (default 8 = 4 us)")
    parser.add_argument("--timeout-seconds", type=float, default=900.0, help="Per decoder run")
    parser.add_argument("--chunk-samples", type=int, default=8192, help="NetRadar chunk size (production default)")
    parser.add_argument("--example-limit", type=int, default=50, help="One-sided examples kept per category")
    parser.add_argument("--output-dir", type=Path, help=f"Default: {DEFAULT_OUTPUT_ROOT}/<time>-<sha>")
    parser.add_argument("--keep-raw-output", action="store_true", help="Keep the reference's verbose stdout")
    args = parser.parse_args(argv)
    if not 0 <= args.tolerance_samples < 120:
        parser.error("--tolerance-samples must be 0-119 (half a frame) so distinct bursts never merge")
    modes = [mode for mode in args.reference_modes.split(",") if mode]

    try:
        capture = load_capture(args.capture, sample_rate_hz=args.sample_rate_hz,
                               center_frequency_hz=args.center_frequency_hz)
    except (OSError, ValueError) as exc:
        print(f"diffbench: invalid capture: {exc}", file=sys.stderr)
        return 2
    if capture.metadata_origin == "default_assumption":
        print("diffbench: capture has no sidecar; pass --sample-rate-hz and --center-frequency-hz "
              "so the input format is stated, not assumed", file=sys.stderr)
        return 2
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = (args.output_dir or DEFAULT_OUTPUT_ROOT / f"{stamp}-{capture.sha256[:12]}").resolve()
    out.mkdir(parents=True, exist_ok=True)

    command = " ".join(shlex.quote(part) for part in ["python", "-m", "tools.diffbench", *(argv or sys.argv[1:])])
    report: dict = {
        "schema": rep.REPORT_SCHEMA, "status": "running", "generated_at_utc": stamp, "command": command,
        "input_mode": "identical_bytes", "capture": capture.describe(), "host": _host(),
        "netradar": {"revision": _git("rev-parse", "HEAD"),
                     "dirty": bool(_git("status", "--porcelain", "--untracked-files=no")),
                     "chunk_samples": args.chunk_samples, "decoder_policy":
                     "DF17 only; CRC-24 zero remainder, or 1-bit correction for an ICAO heard clean in 60 s"},
        "reference": {"profile": args.reference, "modes": modes}, "limitations": LIMITATIONS,
        "output_dir": str(out),
    }
    exit_code = 0
    reference = ReferenceDecoder(args.reference, args.reference_bin, allow_unpinned=args.allow_unpinned_reference)
    try:
        reference.check_compatible(capture)
        report["reference"]["identity"] = reference.identity()
        unknown = [mode for mode in modes if mode not in reference.profile.modes]
        if unknown or not modes:
            raise ValueError(f"Unknown reference modes {unknown}; available: {list(reference.profile.modes)}")
    except (IncompatibleInput, FileNotFoundError) as exc:
        report.update(status="incompatible_or_missing_reference", error=str(exc))
        exit_code = 4
    except ValueError as exc:
        print(f"diffbench: {exc}", file=sys.stderr)
        return 2

    performance: dict = {}
    netradar_records: list[dict] = []
    reference_runs: dict[str, list[dict]] = {}
    if exit_code == 0:
        result, summary = _netradar_run(capture, out, args.timeout_seconds, args.chunk_samples)
        performance["netradar"] = result
        if summary is not None:
            netradar_records = list(read_jsonl(out / "netradar-frames.jsonl"))
            _attach_positions(netradar_records, summary["positions"])
            report["netradar_funnel"] = summary["metrics"]
            result["processing_seconds_excluding_startup"] = summary["processing_seconds_excluding_startup"]
        else:
            exit_code = 3
        for mode in modes:
            result = reference.run(capture, mode, out, args.timeout_seconds)
            performance[f"reference_{mode}"] = result
            if not result["ok"]:
                exit_code = 3
                continue
            records, parse_stats = reference.parse(Path(result["stdout_path"]), run=mode,
                                                   capture_sha256=capture.sha256)
            result["parse"] = parse_stats
            write_jsonl(out / f"reference-{mode}-frames.jsonl", records)
            reference_runs[mode] = records
            if not args.keep_raw_output:
                Path(result["stdout_path"]).unlink()
                result["stdout_path"] = None
        for run in performance.values():
            run["real_time_factor"] = capture.duration_seconds / run["wall_seconds"] if run["wall_seconds"] else None

    if exit_code == 0:
        timed = args.matching == "timed" and all(
            r["sample_index"] is not None for records in reference_runs.values() for r in records)
        report["matching"] = {"requested": args.matching, "used": "timed" if timed else "multiset",
                              "tolerance_samples": args.tolerance_samples,
                              "reason": None if timed or args.matching == "multiset" else
                              "the reference reported frames without a usable timestamp"}
        window_end = min(reference.coverage_end_sample(capture), capture.complex_samples - 239)
        window_end -= args.tolerance_samples
        report["comparison"] = rep.compare(netradar_records, reference_runs, window_end=window_end,
                                           tolerance=args.tolerance_samples, example_limit=args.example_limit,
                                           reference_timed=timed)
        report["comparison_digest"] = rep.digest(report["comparison"])
        if (expected := capture.expected_frames()) is not None:
            report["ground_truth"] = rep.ground_truth(expected, netradar_records, reference_runs,
                                                      tolerance=args.tolerance_samples, window_end=window_end)
        report["status"] = "completed"
    elif report["status"] == "running":
        report["status"] = "decoder_run_failed"
        failed = [name for name, run in performance.items() if not run["ok"]]
        report["error"] = f"failed or timed out: {', '.join(failed)}"
    report["performance"] = performance
    unchanged = sha256_file(capture.path) == capture.sha256
    report["capture_unchanged"] = unchanged
    if not unchanged:
        report.update(status="input_modified_during_run", error="capture SHA-256 changed during the benchmark")
        exit_code = 3
    (out / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    (out / "report.md").write_text(rep.markdown(report), encoding="utf-8")
    print(f"diffbench: {report['status']}: {out / 'report.md'}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
