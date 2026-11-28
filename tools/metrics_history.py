"""Bounded, persistent receiver metrics history for the station monitor.

Standard library only: it runs inside netradar-monitor.service with the system Python,
independently of the receiver's virtualenv, so the history survives receiver crashes,
restarts, updates and reboots.

Once per interval (default 60 s) one JSON line is appended to
``<log dir>/metrics/metrics-YYYYMMDD.jsonl`` (UTC date of the Pi clock), with:

- ``host``: CPU utilization since the previous snapshot, load, memory, disk usage of the
  log file system and SoC temperature;
- ``diagnostics``: a compact copy of ``GET /api/diagnostics`` (receiver state, build,
  supervisor, backend counters, producer/backend process resources, cumulative capture
  counters for every stage, queue gauges, distinct-ICAO windows and latency
  percentiles), or null when the backend is unreachable;
- ``aircraft``: aircraft the backend updated since the previous snapshot, with a
  position only when that position was itself updated within the interval, so stale
  fixes are never counted as fresh.

Counter semantics: capture counters are cumulative within one ``capture_id`` and restart
from zero with every new capture (each receiver start). Consumers subtract consecutive
snapshots of the same capture and sum across captures. ``at_unix`` is the Pi wall clock
(wrong until NTP sync after a power cut, see ``clock_synced``); ``monotonic`` and
``boot_id`` order snapshots within a boot.

Retention: files older than ``max_days`` relative to the newest file are deleted, then
the oldest files until the directory fits ``max_bytes``. Each snapshot holds at most
``MAX_AIRCRAFT_PER_SNAPSHOT`` aircraft, so a day's file is bounded too.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import time

SCHEMA = "netradar.metrics_snapshot/1"
DEFAULT_INTERVAL_SECONDS = 60.0
DEFAULT_MAX_DAYS = 14
DEFAULT_MAX_BYTES = 128 * 1024 * 1024
MAX_AIRCRAFT_PER_SNAPSHOT = 512
FILE_PREFIX = "metrics-"
_COUNTER_STAGES = ("acquisition", "dsp", "decoder", "delivery")
_LATENCIES = (
    ("acquisition", "consumer_chunk_latency"), ("acquisition", "queue_dwell_latency"),
    ("dsp", "latency"), ("decoder", "latency"), ("delivery", "latency"),
)


class HostSampler:
    """CPU, memory, disk and temperature from /proc and /sys (None where unavailable)."""

    def __init__(self, disk_path: Path, proc: Path = Path("/proc"), sys_root: Path = Path("/sys")):
        self.disk_path, self.proc, self.sys = Path(disk_path), Path(proc), Path(sys_root)
        self._last_cpu: tuple[int, int] | None = None

    def _cpu_times(self) -> tuple[int, int] | None:
        try:
            fields = (self.proc / "stat").read_text().splitlines()[0].split()
            values = [int(value) for value in fields[1:]]
        except (OSError, ValueError, IndexError):
            return None
        idle = values[3] + (values[4] if len(values) > 4 else 0)  # idle + iowait
        return sum(values), idle

    def cpu_percent(self) -> float | None:
        current = self._cpu_times()
        previous, self._last_cpu = self._last_cpu, current
        if current is None or previous is None or current[0] <= previous[0]:
            return None
        total, idle = current[0] - previous[0], current[1] - previous[1]
        return round(100.0 * (total - idle) / total, 2)

    def sample(self) -> dict:
        memory = {}
        try:
            for line in (self.proc / "meminfo").read_text().splitlines():
                key, _, value = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    memory[key] = int(value.split()[0]) * 1024
        except (OSError, ValueError, IndexError):
            pass
        try:
            load1 = float((self.proc / "loadavg").read_text().split()[0])
        except (OSError, ValueError, IndexError):
            load1 = None
        try:
            temperature = int((self.sys / "class/thermal/thermal_zone0/temp").read_text()) / 1000
        except (OSError, ValueError):
            temperature = None
        try:
            disk = shutil.disk_usage(self.disk_path)
            disk_total, disk_free = disk.total, disk.free
        except OSError:
            disk_total = disk_free = None
        return {
            "cpu_percent": self.cpu_percent(), "load1": load1,
            "mem_total_bytes": memory.get("MemTotal"), "mem_available_bytes": memory.get("MemAvailable"),
            "disk_total_bytes": disk_total, "disk_free_bytes": disk_free,
            "temperature_celsius": temperature,
        }


def _latency(stage: dict | None, key: str) -> dict | None:
    latency = (stage or {}).get(key)
    if not isinstance(latency, dict) or latency.get("status") != "measured":
        return None
    return {name: latency.get(name) for name in ("p50_ms", "p95_ms", "p99_ms", "sample_count")}


def compact_diagnostics(report: dict | None) -> dict | None:
    """The parts of /api/diagnostics a long-term history needs (no histogram buckets)."""
    if not isinstance(report, dict):
        return None
    resources = report.get("resources") or {}
    compact = {
        "receiver_state": report.get("receiver_state"),
        "heartbeat_age_seconds": report.get("heartbeat_age_seconds"),
        "build": report.get("build"),
        "supervisor": report.get("supervisor"),
        "backend": report.get("backend"),
        "producer_resources": resources.get("producer"),
        "backend_resources": resources.get("backend"),
        "capture": None,
    }
    capture = report.get("capture")
    if isinstance(capture, dict):
        stages = capture.get("stages") or {}
        windows = ((capture.get("distinct_icao_windows") or {}).get("windows_seconds") or {})
        compact["capture"] = {
            **{key: capture.get(key) for key in (
                "capture_id", "source", "run_status", "started_at_unix_ms", "elapsed_seconds",
                "sample_rate_hz", "capture_head_sample_index",
            )},
            "counters": {name: (stages.get(name) or {}).get("counters") for name in _COUNTER_STAGES},
            "iq_queue": (stages.get("acquisition") or {}).get("queue"),
            "delivery_queue": (stages.get("delivery") or {}).get("queue"),
            "distinct_icao": {seconds: (window or {}).get("count") for seconds, window in windows.items()},
            "latency_ms": {
                f"{stage}.{key}": _latency(stages.get(stage), key) for stage, key in _LATENCIES
            },
        }
    return compact


class MetricsRecorder:
    """Append one compact snapshot per interval to rotating daily JSONL files."""

    def __init__(self, directory: Path, *, fetch_json, host: HostSampler | None = None,
                 interval: float = DEFAULT_INTERVAL_SECONDS, max_days: int = DEFAULT_MAX_DAYS,
                 max_bytes: int = DEFAULT_MAX_BYTES, diagnostics_url: str = "http://127.0.0.1:8000/api/diagnostics",
                 aircraft_url: str = "http://127.0.0.1:8000/api/aircraft",
                 clock=time.time, monotonic=time.monotonic):
        if interval <= 0 or max_days < 1 or max_bytes <= 0:
            raise ValueError("Invalid metrics history limits")
        self.dir = Path(directory)
        self.fetch_json = fetch_json
        self.host = host if host is not None else HostSampler(self.dir.parent)
        self.interval, self.max_days, self.max_bytes = interval, max_days, max_bytes
        self.diagnostics_url, self.aircraft_url = diagnostics_url, aircraft_url
        self.clock, self.monotonic = clock, monotonic
        self._last_record: float | None = None
        self._stream: tuple[str | None, int] = (None, 0)  # backend stream_id, highest sequence seen

    def due(self) -> bool:
        return self._last_record is None or self.monotonic() - self._last_record >= self.interval

    def maybe_record(self, *, boot_id: str | None, clock_synced: bool) -> dict | None:
        return self.record(boot_id=boot_id, clock_synced=clock_synced) if self.due() else None

    def _aircraft(self) -> tuple[list[dict], bool]:
        aircraft = self.fetch_json(self.aircraft_url)
        if not isinstance(aircraft, list):
            return [], False
        stream_id, highest = self._stream
        streams = {item.get("stream_id") for item in aircraft if isinstance(item, dict)}
        if streams and stream_id not in streams:
            highest = 0  # the backend restarted: its sequence numbers start again
            stream_id = next(iter(streams))
        fresh_ms = self.interval * 1000
        heard = []
        newest = highest
        for item in aircraft:
            if not isinstance(item, dict) or type(item.get("stream_sequence")) is not int:
                continue
            sequence = item["stream_sequence"]
            newest = max(newest, sequence)
            if sequence <= highest:
                continue
            age = item.get("position_age_ms")
            position = None
            if (item.get("latitude") is not None and item.get("longitude") is not None
                    and isinstance(age, (int, float)) and age <= fresh_ms):
                position = [round(item["latitude"], 5), round(item["longitude"], 5), item.get("altitude_ft")]
            heard.append({"icao": item.get("icao"), "position": position,
                          "position_source": item.get("position_source") if position else None})
        self._stream = (stream_id, newest)
        heard.sort(key=lambda entry: str(entry["icao"]))
        truncated = len(heard) > MAX_AIRCRAFT_PER_SNAPSHOT
        return heard[:MAX_AIRCRAFT_PER_SNAPSHOT], truncated

    def record(self, *, boot_id: str | None, clock_synced: bool) -> dict:
        now, mono = self.clock(), self.monotonic()
        interval = None if self._last_record is None else round(mono - self._last_record, 3)
        self._last_record = mono
        aircraft, truncated = self._aircraft()
        snapshot = {
            "schema": SCHEMA,
            "at_unix": round(now, 3),
            "monotonic": round(mono, 3),
            "boot_id": boot_id,
            "clock_synced": clock_synced,
            "interval_seconds": interval,
            "host": self.host.sample(),
            "diagnostics": compact_diagnostics(self.fetch_json(self.diagnostics_url)),
            "aircraft": aircraft,
            "aircraft_truncated": truncated,
        }
        self._write(snapshot, now)
        return snapshot

    def _write(self, snapshot: dict, now: float) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        day = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%d")
        line = json.dumps(snapshot, separators=(",", ":"), allow_nan=False)
        with (self.dir / f"{FILE_PREFIX}{day}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        self.enforce_retention()

    def files(self) -> list[Path]:
        return sorted(path for path in self.dir.glob(f"{FILE_PREFIX}*.jsonl") if path.is_file())

    def enforce_retention(self) -> None:
        files = self.files()
        if not files:
            return

        def day(path: Path):
            try:
                return datetime.strptime(path.stem.removeprefix(FILE_PREFIX), "%Y%m%d").date()
            except ValueError:
                return None

        # Age is measured against the newest file, not the clock: a Pi that booted with a
        # wrong clock must not delete its whole history.
        newest = max((d for d in map(day, files) if d is not None), default=None)
        for path in files[:-1]:
            if newest is not None and (d := day(path)) is not None and (newest - d).days >= self.max_days:
                path.unlink(missing_ok=True)
        files = self.files()
        total = sum(path.stat().st_size for path in files)
        for path in files[:-1]:  # never the file being written
            if total <= self.max_bytes:
                break
            total -= path.stat().st_size
            path.unlink(missing_ok=True)


def load_snapshots(directory: Path) -> list[dict]:
    """All readable snapshots, oldest file first; malformed lines are skipped."""
    snapshots = []
    for path in sorted(Path(directory).glob(f"{FILE_PREFIX}*.jsonl")):
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict) and item.get("schema") == SCHEMA:
                    snapshots.append(item)
    return snapshots


def fetch_json_url(url: str, timeout: float = 5.0):
    from urllib.request import ProxyHandler, build_opener
    try:
        with build_opener(ProxyHandler({})).open(url, timeout=timeout) as response:
            return json.load(response)
    except (OSError, ValueError):
        return None


def directory_for(log_dir: Path) -> Path:
    return Path(os.environ.get("NETRADAR_METRICS_DIR") or Path(log_dir) / "metrics")
