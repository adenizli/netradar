"""Dependency-free cross-team contracts with lossless v1.1 JSON event delivery."""
from copy import deepcopy
from dataclasses import asdict, dataclass, field
import json
from typing import Optional, Any


@dataclass(frozen=True)
class IqChunk:
    data: bytes
    start_sample_index: int
    sample_rate_hz: int = 2_000_000
    center_frequency_hz: int = 1_090_000_000

    def __post_init__(self):
        if len(self.data) % 2:
            raise ValueError("CU8 IQ data must contain pairs of I/Q bytes")
        if self.start_sample_index < 0 or self.sample_rate_hz <= 0:
            raise ValueError("Invalid sample index or sampling rate")

    @property
    def sample_count(self) -> int:
        return len(self.data) // 2


@dataclass(frozen=True)
class ModeSFrame:
    hex: str
    sample_index: int
    source: str = "rf"
    observed_at_unix_ms: Optional[int] = None

    def __post_init__(self):
        if len(self.hex) != 28:
            raise ValueError("MVP expects 112-bit / 28-character hex messages")
        try:
            bytes.fromhex(self.hex)
        except ValueError as exc:
            raise ValueError("Invalid hex") from exc
        if self.observed_at_unix_ms is not None and (
            type(self.observed_at_unix_ms) is not int or self.observed_at_unix_ms < 0
        ):
            raise ValueError("Observation time must be nonnegative integer milliseconds")
        if self.hex != self.hex.upper() or self.sample_index < 0:
            raise ValueError("Hex must be uppercase; sample index nonnegative")


VALIDATION_METHODS = ("crc24_clean", "crc24_single_bit_corrected")


@dataclass(frozen=True)
class ValidatedFrame:
    """A demodulated frame that passed the decoder's CRC/parity acceptance.

    ``frame`` carries the validated bytes with the reception's sample index,
    source and (only when measured) wall-clock time. ``received_hex`` keeps the
    bytes as demodulated; it differs from ``frame.hex`` only for a correction,
    which is never described as a clean reception. ``address_source`` states
    how the ICAO is known: ``aa_field`` means a DF17 frame announced it in its
    AA field and the CRC remainder vouches for it. Frames with valid CRC but an
    unsupported type code are still validated frames.
    """
    frame: ModeSFrame
    received_hex: str
    df: int
    icao: str
    address_source: str
    type_code: Optional[int]
    validation: str
    corrected_bit: Optional[int]
    capture_id: str
    sample_rate_hz: int

    def __post_init__(self):
        if not isinstance(self.frame, ModeSFrame):
            raise ValueError("Validated frame requires a ModeSFrame")
        if len(self.received_hex) != len(self.frame.hex) or self.received_hex != self.received_hex.upper():
            raise ValueError("Received hex must be uppercase and as long as the validated frame")
        bytes.fromhex(self.received_hex)
        if type(self.df) is not int or not 0 <= self.df <= 31:
            raise ValueError("Downlink format must be an integer 0-31")
        if len(self.icao) != 6 or self.icao != self.icao.upper():
            raise ValueError("ICAO should be 6 uppercase hex characters")
        int(self.icao, 16)
        if self.address_source != "aa_field":
            raise ValueError("Only AA-field addresses are validated frames")
        if self.validation not in VALIDATION_METHODS:
            raise ValueError("Unknown validation method")
        corrected = self.validation == "crc24_single_bit_corrected"
        if corrected != (self.corrected_bit is not None):
            raise ValueError("A corrected bit is required exactly for corrected frames")
        if corrected and not (type(self.corrected_bit) is int and 0 <= self.corrected_bit < len(self.frame.hex) * 4):
            raise ValueError("Corrected bit is out of range")
        if corrected == (self.received_hex == self.frame.hex):
            raise ValueError("Received and validated bytes differ exactly for corrected frames")
        if not isinstance(self.capture_id, str) or not self.capture_id:
            raise ValueError("Capture identity must be a nonempty string")
        if type(self.sample_rate_hz) is not int or self.sample_rate_hz <= 0:
            raise ValueError("Sample rate must be a positive integer")


@dataclass(frozen=True)
class DecodedEvent:
    icao: str
    event_type: str
    fields: dict[str, Any] = field(default_factory=dict)
    raw_frame: Optional[str] = None
    observed_at_unix_ms: Optional[int] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.observed_at_unix_ms is not None and (
            type(self.observed_at_unix_ms) is not int or self.observed_at_unix_ms < 0
        ):
            raise ValueError("Observation time must be nonnegative integer milliseconds")
        if not isinstance(self.fields, dict) or not isinstance(self.metadata, dict):
            raise ValueError("Event fields and metadata must be objects")
        if len(self.icao) != 6 or self.icao != self.icao.upper():
            raise ValueError("ICAO should be 6 uppercase hex characters")
        try:
            int(self.icao, 16)
        except ValueError as exc:
            raise ValueError("ICAO must be hex") from exc
        if self.event_type not in {"identification", "airborne_position", "airborne_velocity"}:
            raise ValueError("Unexpected event type")

    def to_dict(self) -> dict[str, Any]:
        """Return all fields, including future payload extensions, as a copy."""
        return {"schema_version": "1.1", **asdict(self)}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, allow_nan=False)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "DecodedEvent":
        if not isinstance(payload, dict):
            raise ValueError("Decoded event must be a JSON object")
        data = deepcopy(payload)
        version = data.pop("schema_version", "1.0")
        if version not in ("1.0", "1.1"):
            raise ValueError(f"Unsupported decoded event schema: {version}")
        # Reject values that cannot cross the JSON boundary without invalid numbers.
        json.dumps(data, allow_nan=False)
        return cls(**data)

    @classmethod
    def from_json(cls, payload: str) -> "DecodedEvent":
        return cls.from_dict(json.loads(payload))
