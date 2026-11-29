"""Immutable benchmark input: one CU8 file identified by SHA-256."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path

CU8 = "cu8"


def sha256_file(path: Path, block: int = 4 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(block):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class Capture:
    path: Path
    sha256: str
    size_bytes: int
    sample_format: str
    sample_rate_hz: int
    center_frequency_hz: int
    source: str  # "synthetic" when the sidecar says so, otherwise "replay"
    metadata_origin: str  # "sidecar", "command_line" or "default_assumption"
    sidecar: dict | None

    @property
    def complex_samples(self) -> int:
        return self.size_bytes // 2

    @property
    def duration_seconds(self) -> float:
        return self.complex_samples / self.sample_rate_hz

    def describe(self) -> dict:
        data = asdict(self)
        data["path"] = str(self.path)
        data["complex_samples"] = self.complex_samples
        data["duration_seconds"] = self.duration_seconds
        sidecar = data.pop("sidecar")
        data["sidecar_kind"] = sidecar.get("kind") if sidecar else None
        return data

    def expected_frames(self) -> list[dict] | None:
        """Ground truth for evaluation only; never passed to a decoder."""
        if self.sidecar and self.sidecar.get("kind") == "synthetic_baseband_iq":
            return self.sidecar.get("expected_frames")
        return None


def load_capture(path: Path, *, sample_rate_hz: int | None = None,
                 center_frequency_hz: int | None = None) -> Capture:
    """Describe a CU8 recording; reject inputs whose format cannot be stated."""
    path = Path(path).resolve()
    if not path.is_file():
        raise ValueError(f"Capture {path} is not a regular file")
    sidecar_path = path.with_suffix(".json")
    sidecar = None
    if sidecar_path.is_file() and sidecar_path != path:
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        if not isinstance(sidecar, dict):
            raise ValueError(f"Sidecar {sidecar_path} is not a JSON object")
    fmt = (sidecar or {}).get("sample_format", "cu8_interleaved_iq")
    if fmt != "cu8_interleaved_iq":
        raise ValueError(f"Unsupported sample format {fmt!r}; the benchmark compares CU8 only")
    size = path.stat().st_size
    if size == 0 or size % 2:
        raise ValueError(f"CU8 capture must contain whole I/Q pairs (got {size} bytes)")
    origin = "default_assumption"
    rate = (sidecar or {}).get("sample_rate_hz")
    frequency = (sidecar or {}).get("center_frequency_hz")
    if rate is not None or frequency is not None:
        origin = "sidecar"
    if sample_rate_hz is not None or center_frequency_hz is not None:
        if (rate is not None and sample_rate_hz is not None and rate != sample_rate_hz) or (
            frequency is not None and center_frequency_hz is not None and frequency != center_frequency_hz
        ):
            raise ValueError("Command-line sample rate/frequency contradict the capture sidecar")
        origin = "command_line"
    rate = sample_rate_hz or rate or 2_000_000
    frequency = center_frequency_hz or frequency or 1_090_000_000
    for name, value in (("sample rate", rate), ("center frequency", frequency)):
        if type(value) is not int or value <= 0:
            raise ValueError(f"Invalid {name}: {value!r}")
    source = "synthetic" if (sidecar or {}).get("kind") == "synthetic_baseband_iq" else "replay"
    return Capture(path=path, sha256=sha256_file(path), size_bytes=size, sample_format=CU8,
                   sample_rate_hz=rate, center_frequency_hz=frequency, source=source,
                   metadata_origin=origin, sidecar=sidecar)
