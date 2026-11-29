"""External reference decoder adapter (verification oracle only, never a runtime dependency).

Each profile states the exact CLI, input format, sample rates and output
conventions that were verified against the pinned source. Profiles that cannot
read NetRadar's 2 MS/s CU8 bytes are kept as explicit incompatibilities rather
than silently fed a misinterpreted stream.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from tools.diffbench.capture import Capture
from tools.diffbench.process import run_bounded
from tools.diffbench.records import make_record


class IncompatibleInput(ValueError):
    """The reference cannot process these exact bytes."""


@dataclass(frozen=True)
class Profile:
    name: str
    pinned_version: str
    version_pattern: str
    sample_rates_hz: frozenset[int]
    modes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Mode S timestamp convention: 12 MHz ticks = (preamble_sample + offset) * ticks_per_sample.
    ticks_per_sample: int | None = None
    timestamp_offset_samples: int | None = None
    # The ifile reader drops a trailing partial buffer (bytes) and cannot detect a
    # message whose preamble starts within ``tail_samples`` of the last full buffer.
    buffer_bytes: int | None = None
    tail_samples: int = 0
    incompatibility: str | None = None
    evidence: tuple[str, ...] = ()


PROFILES = {
    "dump1090-mutability": Profile(
        name="dump1090-mutability",
        pinned_version="v1.14",
        version_pattern=r"dump1090-mutability (v[0-9][^ |]*)",
        sample_rates_hz=frozenset({2_000_000}),
        modes={"nofix": ("--no-fix",), "fix": ("--fix",)},
        ticks_per_sample=6,
        timestamp_offset_samples=256,
        buffer_bytes=16 * 16384,
        tail_samples=256,
        evidence=(
            "dump1090.c: --ifile reads unsigned 8-bit I/Q (UC8); demod_2000.c handles 2.0 MS/s natively",
            "dump1090.c modesInitConfig: nfix_crc defaults to 0 (no CRC correction); --fix enables 1-bit",
            "demod_2000.c: timestampMsg = timestampBlk + j*6, j counted after 256 trailing samples "
            "(MODES_PREAMBLE_SAMPLES 16 + MODES_LONG_MSG_SAMPLES 224 + 16)",
            "dump1090.c readDataFromFile: a final partial 262144-byte buffer is discarded",
            "--oversample (2.4 MS/s) is not used: NetRadar's DSP only accepts 2.0 MS/s",
        ),
    ),
    "dump1090-fa": Profile(
        name="dump1090-fa", pinned_version="11.1", version_pattern=r"dump1090-fa ([0-9][^ |]*)",
        sample_rates_hz=frozenset({2_400_000}),
        incompatibility=(
            "dump1090-fa 11.1 hard-codes Modes.sample_rate = 2400000 (dump1090.c:156) and ships only "
            "demod_2400.c; --ifile has no sample-rate option, so 2.0 MS/s bytes would be demodulated "
            "with the wrong timing. An identical-input comparison is impossible; a resampled "
            "comparison would be converted-input and is not implemented."
        ),
    ),
    "readsb": Profile(
        name="readsb", pinned_version="v3.16.21", version_pattern=r"readsb version: ([^ ]+)",
        sample_rates_hz=frozenset({2_400_000}),
        incompatibility=(
            "readsb 3.16.21 sets Modes.sample_rate = 2400000 (readsb.c:350) and ships only "
            "demod_2400.c, so it cannot read 2.0 MS/s CU8 as recorded. An identical-input "
            "comparison is impossible; a resampled comparison would be converted-input."
        ),
    ),
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ReferenceDecoder:
    def __init__(self, profile_name: str, executable: Path, *, allow_unpinned: bool = False):
        if profile_name not in PROFILES:
            raise ValueError(f"Unknown reference {profile_name!r}; known: {', '.join(PROFILES)}")
        self.profile = PROFILES[profile_name]
        self.executable = Path(executable).resolve()
        self.allow_unpinned = allow_unpinned
        self._identity: dict | None = None

    def check_compatible(self, capture: Capture) -> None:
        profile = self.profile
        if profile.incompatibility is not None:
            raise IncompatibleInput(profile.incompatibility)
        if capture.sample_format != "cu8":
            raise IncompatibleInput(f"{profile.name} reads UC8 only, not {capture.sample_format}")
        if capture.sample_rate_hz not in profile.sample_rates_hz:
            raise IncompatibleInput(
                f"{profile.name} profile handles {sorted(profile.sample_rates_hz)} S/s natively, "
                f"capture is {capture.sample_rate_hz} S/s; resampling would not be identical input")
        if capture.center_frequency_hz != 1_090_000_000:
            raise IncompatibleInput("Reference comparison expects a 1090 MHz capture")

    def identity(self) -> dict:
        """Executable path, hash, reported version and adjacent build provenance."""
        if self._identity is not None:
            return self._identity
        if not self.executable.is_file() or not os.access(self.executable, os.X_OK):
            raise FileNotFoundError(f"Reference executable {self.executable} is missing or not executable")
        try:
            result = subprocess.run([str(self.executable), "--help"], stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=10, env=_minimal_env())
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise IncompatibleInput(f"{self.executable} did not report its version: {exc}") from None
        banner = (result.stdout + result.stderr).decode("utf-8", "replace")
        match = re.search(self.profile.version_pattern, banner)
        version = match.group(1) if match else None
        if version != self.profile.pinned_version and not self.allow_unpinned:
            raise IncompatibleInput(
                f"{self.executable} reports version {version!r}, benchmark is pinned to "
                f"{self.profile.pinned_version}; rebuild with tools/build_reference_decoder.sh")
        build_file = self.executable.parent / "build.json"
        build = json.loads(build_file.read_text()) if build_file.is_file() else None
        binary_sha256 = _sha256(self.executable)
        if build is not None and build.get("binary_sha256") != binary_sha256:
            build = {**build, "warning": "binary hash differs from build.json"}
        self._identity = {
            "implementation": self.profile.name,
            "executable": str(self.executable),
            "executable_sha256": binary_sha256,
            "reported_version": version,
            "pinned_version": self.profile.pinned_version,
            "build": build,
            "evidence": list(self.profile.evidence),
        }
        return self._identity

    def coverage_end_sample(self, capture: Capture) -> int:
        """Exclusive upper bound of preamble sample indices this reference can report."""
        if self.profile.buffer_bytes is None:
            return capture.complex_samples
        full_buffers = capture.size_bytes // self.profile.buffer_bytes
        return max(0, full_buffers * (self.profile.buffer_bytes // 2) - self.profile.tail_samples)

    def argv(self, capture: Capture, mode: str) -> list[str]:
        if mode not in self.profile.modes:
            raise ValueError(f"{self.profile.name} modes are {', '.join(self.profile.modes)}")
        # No --net*: the reference opens no sockets; --mlat adds the 12 MHz timestamp.
        return [str(self.executable), "--ifile", str(capture.path), "--mlat", *self.profile.modes[mode]]

    def run(self, capture: Capture, mode: str, workdir: Path, timeout_seconds: float) -> dict:
        self.check_compatible(capture)
        self.identity()
        stdout = workdir / f"reference-{mode}.stdout.txt"
        stderr = workdir / f"reference-{mode}.stderr.txt"
        return run_bounded(self.argv(capture, mode), stdout_path=stdout, stderr_path=stderr,
                           timeout_seconds=timeout_seconds, cwd=workdir, env=_minimal_env())

    def parse(self, stdout_path: Path, *, run: str, capture_sha256: str) -> tuple[list[dict], dict]:
        """Normalize verbose mutability output into records; count unparsed lines."""
        records: list[dict] = []
        stats = {"messages": 0, "untimed": 0, "unparsed_headers": 0}
        block: dict | None = None

        def finish() -> None:
            if block is None:
                return
            hex_, ts = block["hex"], block["timestamp"]
            sample = timing = None
            if ts is not None and ts % self.profile.ticks_per_sample == 0:
                sample = ts // self.profile.ticks_per_sample - self.profile.timestamp_offset_samples
                timing = "mutability_12mhz_timestamp" if sample >= 0 else None
                sample = sample if sample >= 0 else None
            if sample is None:
                stats["untimed"] += 1
            bits = block["fixed"]
            df = int(hex_[:2], 16) >> 3
            if bits:
                crc = "corrected"
            elif df in (17, 18):
                crc = "clean"
            elif df == 11:
                crc = "iid_overlay" if block["crc"] not in (None, 0) else "clean"
            else:
                crc = "parity_overlay"
            signal = None
            if block["rssi"] is not None:
                signal = {"value": block["rssi"], "unit": "dBFS",
                          "method": "dump1090-mutability mean pulse magnitude, relative to digital "
                                    "full scale; not calibrated RF power"}
            records.append(make_record(
                decoder=self.profile.name, run=run, capture_sha256=capture_sha256, seq=len(records),
                hex_=hex_, crc=crc, corrected_bits=bits or None, received_hex=None,
                sample_index=sample, timing=timing or "unavailable", signal=signal,
                position=block["position"], overlay_icao=block["icao"],
            ))

        header = re.compile(r"^([@*])([0-9A-Fa-f]*);$")
        with stdout_path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                line = line.rstrip("\n")
                match = header.match(line)
                if match:
                    finish()
                    block = None
                    marker, payload = match.groups()
                    digits = 12 if marker == "@" else 0
                    stamp, hex_ = payload[:digits], payload[digits:]
                    if len(hex_) not in (14, 28):
                        stats["unparsed_headers"] += 1  # e.g. Mode A/C, never enabled here
                        continue
                    stats["messages"] += 1
                    block = {"hex": hex_.upper(), "timestamp": int(stamp, 16) if stamp else None,
                             "fixed": 0, "rssi": None, "crc": None, "icao": None, "position": None,
                             "cpr": None, "lat": None}
                    continue
                if block is None:
                    continue
                stripped = line.strip()
                if stripped.startswith("No. of bit errors fixed:"):
                    block["fixed"] = int(stripped.split(":")[1])
                elif stripped.startswith("RSSI:") and stripped.endswith("dBFS"):
                    block["rssi"] = float(stripped[5:-4])
                elif stripped.startswith("CRC:"):
                    block["crc"] = int(stripped[4:].strip(), 16)
                elif stripped.startswith("ICAO Address") and ":" in stripped:
                    block["icao"] = stripped.split(":", 1)[1].strip()[:6]
                elif stripped in ("Global CPR decoding used.", "Local CPR decoding used."):
                    block["cpr"] = "global_cpr" if stripped.startswith("Global") else "local_cpr"
                elif stripped.startswith("Latitude :") and block["cpr"] and "not decoded" not in stripped:
                    block["lat"] = float(stripped.split(":", 1)[1].split("(")[0])
                elif stripped.startswith("Longitude:") and block["lat"] is not None:
                    block["position"] = {"latitude": block["lat"],
                                         "longitude": float(stripped.split(":", 1)[1].split("(")[0]),
                                         "method": block["cpr"]}
            finish()
        return records, stats


def _minimal_env() -> dict[str, str]:
    """No proxies or locale surprises; the reference needs nothing from the environment."""
    return {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "TZ": "UTC"}
