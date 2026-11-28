#!/usr/bin/env python3
"""Receiver-specific readiness check against a running NetRadar backend.

``/healthz`` only proves that FastAPI answers. A deployment is ready only when the
live receiver is actually acquiring RF at the expected rate without application
IQ loss. This tool polls ``/api/diagnostics`` and checks, for one RF capture:

- the backend answers and, if requested, runs the expected commit;
- the SDR supervisor (when present) is ``running``, not in backoff;
- the capture is ``rf``, ``running`` and its heartbeat is fresh;
- drop and delivery-failure counters (lifetime totals of a capture) do not increase
  during the settle window;
- ``receiver_state`` is ``receiving`` or ``no_valid_traffic`` (IQ is flowing; a
  quiet sky without aircraft is not a deployment failure);
- live delivery to the backend is healthy: nothing rejected, undelivered or
  unconfirmed in this capture and the delivery queue is not full;
- across a settle window, complex samples advance at >= ``--min-rate-fraction``
  of the capture's sample rate and no samples were dropped by the IQ queue.

``--backend-only`` checks only the first two points (the new code serves the API),
for stations where the receiver was not ready before the update either.

Exit codes: 0 ready, 1 not ready within the timeout, 2 bad usage.
Standard library only, so it also runs with the system Python.

    python3 tools/receiver_ready.py --timeout 120 --settle 20 --expect-commit "$(git rev-parse HEAD)"
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

LIVE_STATES = frozenset(("receiving", "no_valid_traffic"))
HEARTBEAT_STALE_SECONDS = 5.0


def fetch(url: str, timeout: float = 3.0) -> dict | None:
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            if response.status != 200:
                return None
            report = json.load(response)
    except (OSError, URLError, ValueError):
        return None
    return report if isinstance(report, dict) else None


def _counter(report: dict, stage: str, name: str) -> int | None:
    try:
        value = report["capture"]["stages"][stage]["counters"][name]
    except (KeyError, TypeError):
        return None
    return value if type(value) is int else None


def instant_problems(report: dict | None, *, expect_commit: str | None = None,
                     backend_only: bool = False) -> list[str]:
    """Reasons a single diagnostics report is not ready; empty when it is."""
    if report is None:
        return ["backend diagnostics unreachable"]
    problems = []
    if expect_commit is not None:
        commit = (report.get("build") or {}).get("commit")
        if commit != expect_commit:
            problems.append(f"backend runs commit {commit or 'unknown'}, expected {expect_commit}")
    if backend_only:
        return problems
    supervisor = report.get("supervisor")
    if supervisor is not None and supervisor.get("state") != "running":
        problems.append(f"SDR supervisor is {supervisor.get('state')}")
    capture = report.get("capture")
    if not isinstance(capture, dict):
        return problems + ["no producer capture yet"]
    if capture.get("source") != "rf":
        problems.append(f"capture source is {capture.get('source')}, not rf")
    if capture.get("run_status") != "running":
        problems.append(f"capture is {capture.get('run_status')}")
    age = report.get("heartbeat_age_seconds")
    if not isinstance(age, (int, float)) or age >= HEARTBEAT_STALE_SECONDS:
        problems.append(f"producer heartbeat is stale ({age})")
    state = report.get("receiver_state")
    if state not in LIVE_STATES:
        problems.append(f"receiver_state is {state}")
    if _counter(report, "acquisition", "queue_dropped_samples") is None:
        problems.append("IQ queue drop counter unavailable")
    # Drop and delivery-failure counters are lifetime totals of the capture; they are
    # judged as increases within the settle window (window_problems), so one old event
    # on a long-running capture does not make the receiver "not ready" forever.
    delivery = ((capture.get("stages") or {}).get("delivery") or {})
    queue = delivery.get("queue") or {}
    if delivery.get("status") == "measured" and queue.get("capacity") and queue.get("depth") == queue["capacity"]:
        problems.append("backend delivery queue is full")
    return problems


def window_problems(first: dict, last: dict, *, min_rate_fraction: float) -> list[str]:
    """Check sample throughput between two reports of the same capture."""
    a, b = first.get("capture") or {}, last.get("capture") or {}
    if a.get("capture_id") != b.get("capture_id"):
        return ["capture restarted during the settle window"]
    rate = b.get("sample_rate_hz")
    s0, s1 = _counter(first, "acquisition", "complex_samples"), _counter(last, "acquisition", "complex_samples")
    t0, t1 = a.get("elapsed_seconds"), b.get("elapsed_seconds")
    if not isinstance(rate, int) or rate <= 0 or None in (s0, s1) or not all(
        isinstance(t, (int, float)) for t in (t0, t1)
    ):
        return ["sample throughput unavailable"]
    if t1 <= t0:
        return ["capture clock did not advance"]
    problems = []
    measured = (s1 - s0) / (t1 - t0)
    if measured < min_rate_fraction * rate:
        problems.append(f"IQ arrives at {measured:,.0f} S/s, below {min_rate_fraction:.0%} of {rate:,} S/s")
    d0 = _counter(first, "acquisition", "queue_dropped_samples")
    d1 = _counter(last, "acquisition", "queue_dropped_samples")
    if d0 is not None and d1 is not None and d1 > d0:
        problems.append(f"{d1 - d0} IQ samples dropped by the application queue during the settle window")
    if ((b.get("stages") or {}).get("delivery") or {}).get("status") == "measured":
        failed = {}
        for name in ("rejected", "undelivered", "unconfirmed"):
            before, after = _counter(first, "delivery", name), _counter(last, "delivery", name)
            if before is not None and after is not None and after > before:
                failed[name] = after - before
        if failed:
            problems.append("backend delivery failures during the settle window: "
                            + ", ".join(f"{k}={v}" for k, v in failed.items()))
    return problems


def wait_ready(url: str, *, timeout: float, settle: float, expect_commit: str | None = None,
               backend_only: bool = False, min_rate_fraction: float = 0.95,
               fetch_report=fetch, clock=time.monotonic, sleep=time.sleep) -> tuple[bool, list[str]]:
    """Poll until ready (held for ``settle`` seconds) or until ``timeout``."""
    deadline = clock() + timeout
    problems = ["not checked"]
    while True:
        first = fetch_report(url)
        problems = instant_problems(first, expect_commit=expect_commit, backend_only=backend_only)
        if not problems:
            if backend_only:
                return True, []
            sleep(settle)
            last = fetch_report(url)
            problems = instant_problems(last, expect_commit=expect_commit)
            if not problems:
                problems = window_problems(first, last, min_rate_fraction=min_rate_fraction)
                if not problems:
                    return True, []
        if clock() >= deadline:
            return False, problems
        sleep(1.0)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://127.0.0.1:8000/api/diagnostics")
    parser.add_argument("--timeout", type=float, default=120.0, help="Give up after this many seconds")
    parser.add_argument("--settle", type=float, default=20.0, help="Readiness must hold this long")
    parser.add_argument("--expect-commit", help="Require the backend to report this full commit SHA")
    parser.add_argument("--backend-only", action="store_true", help="Only require the API and commit")
    parser.add_argument("--min-rate-fraction", type=float, default=0.95)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    if args.timeout < 0 or args.settle < 0 or not 0 < args.min_rate_fraction <= 1:
        parser.error("timeout and settle must be >= 0 and min-rate-fraction in (0, 1]")
    ready, problems = wait_ready(
        args.url, timeout=args.timeout, settle=args.settle, expect_commit=args.expect_commit,
        backend_only=args.backend_only, min_rate_fraction=args.min_rate_fraction,
    )
    if not args.quiet:
        if ready:
            print("receiver ready" + (" (backend only)" if args.backend_only else ""))
        else:
            print("receiver NOT ready: " + "; ".join(problems), file=sys.stderr)
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main())
