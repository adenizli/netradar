"""Bounded, non-blocking journal of CRC-validated Mode S frames (issue #23).

The decoder hands every validated frame to ``FrameJournal.submit`` (its
``validated_sink``) before type-code dispatch. ``submit`` only appends to a
bounded in-memory queue; a dedicated writer thread serializes batches into
compact JSON Lines segments, rotates and optionally gzip-compresses them, and
enforces retention by age and by bytes. The journal never raises into the
decoder, never blocks RF processing on disk I/O and never grows memory beyond
its queue capacity: when it cannot keep up or storage fails it drops records
and counts them.

Accounting (process lifetime, mirrored per capture in FunnelMetrics):
  eligible = enqueued + dropped_queue_full + dropped_writer_unavailable
  enqueued = persisted + pending + dropped_write_failed + dropped_shutdown
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import errno
import fcntl
import gzip
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import TYPE_CHECKING, Callable, Iterator

from netradar.contracts import ValidatedFrame

if TYPE_CHECKING:
    from netradar.metrics import FunnelMetrics

log = logging.getLogger(__name__)

SCHEMA = "netradar.frame-journal/1"
SUPPORTED_SCHEMAS = frozenset((SCHEMA,))
LOCK_NAME = ".journal.lock"
SEGMENT_RE = re.compile(r"^frames-(\d{13})-(\d+)-(\d{6})\.jsonl(\.gz)?$")
TMP_SUFFIX = ".tmp"
DEFAULT_MAX_BYTES = 200 * 1024 * 1024
DEFAULT_MAX_AGE_SECONDS = 24 * 3600
DEFAULT_SEGMENT_BYTES = 8 * 1024 * 1024
DEFAULT_QUEUE_RECORDS = 4096
MAINTENANCE_SECONDS = 30.0
MAX_BACKOFF_SECONDS = 30.0


def default_journal_dir() -> Path:
    """Operator default outside any checkout, next to the launcher's state."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "netradar" / "journal"


def config_id(receiver_config: dict) -> str:
    """Stable short identifier of a receiver configuration."""
    canonical = json.dumps(receiver_config, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def frame_record(validated: ValidatedFrame, *, seq: int, decoded_at_unix_ms: int,
                 config: str, decoder_revision: str | None) -> dict:
    """The versioned journal record for one validated frame. Never invents data."""
    frame = validated.frame
    return {
        "schema": SCHEMA,
        "kind": "frame",
        "capture_id": validated.capture_id,
        "source": frame.source,
        "seq": seq,
        "sample_index": frame.sample_index,
        "sample_rate_hz": validated.sample_rate_hz,
        "observed_at_unix_ms": frame.observed_at_unix_ms,
        "observed_at_source": "unavailable" if frame.observed_at_unix_ms is None else "capture_start_anchor",
        "decoded_at_unix_ms": decoded_at_unix_ms,
        "decoded_at_source": "host_wall_clock",
        "bits": len(frame.hex) * 4,
        "df": validated.df,
        "tc": validated.type_code,
        "icao": validated.icao,
        "address_source": validated.address_source,
        "hex": frame.hex,
        "received_hex": validated.received_hex,
        "validation": validated.validation,
        "corrected_bit": validated.corrected_bit,
        "config_id": config,
        "decoder_revision": decoder_revision,
        # NetRadar's DSP does not yet measure per-frame signal; null means
        # unsupported, not zero. A future value must state method and units.
        "signal": None,
    }


@dataclass(frozen=True)
class JournalConfig:
    directory: Path
    max_bytes: int = DEFAULT_MAX_BYTES
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS
    segment_bytes: int = DEFAULT_SEGMENT_BYTES
    queue_records: int = DEFAULT_QUEUE_RECORDS
    batch_records: int = 512
    flush_interval_seconds: float = 1.0
    drain_timeout_seconds: float = 10.0
    compress: bool = True

    def __post_init__(self):
        object.__setattr__(self, "directory", Path(self.directory))
        for name in ("max_bytes", "max_age_seconds", "segment_bytes", "queue_records", "batch_records"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"Journal {name} must be a positive integer")
        if self.segment_bytes * 4 > self.max_bytes:
            raise ValueError("Journal segment size must be at most a quarter of the byte budget")
        for name in ("flush_interval_seconds", "drain_timeout_seconds"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or not 0 < value < float("inf"):
                raise ValueError(f"Journal {name} must be positive and finite")


COPY_BLOCK_BYTES = 256 * 1024


def _complete_length(handle) -> int:
    """Length of the file up to and including its last newline."""
    size = os.fstat(handle.fileno()).st_size
    position = size
    while position > 0:
        start = max(0, position - COPY_BLOCK_BYTES)
        handle.seek(start)
        block = handle.read(position - start)
        newline = block.rfind(b"\n")
        if newline >= 0:
            return start + newline + 1
        position = start
    return 0


def _segment_files(directory: Path) -> list[Path]:
    """Our segment files, oldest creation first (by name: time, pid, sequence)."""
    try:
        names = [entry.name for entry in os.scandir(directory) if entry.is_file()]
    except FileNotFoundError:
        return []
    return [directory / name for name in sorted(names) if SEGMENT_RE.match(name)]


class FrameJournal:
    """Opt-in validated-frame journal; ``submit`` is the decoder's sink."""

    def __init__(self, config: JournalConfig, *, capture_id: str, receiver_config: dict,
                 decoder_revision: dict | None = None, metrics: "FunnelMetrics | None" = None,
                 write: Callable[[int, bytes], int] = os.write,
                 wall_clock_ns: Callable[[], int] = time.time_ns):
        self.config = config
        self.capture_id = capture_id
        self.receiver_config = receiver_config
        self.config_id = config_id(receiver_config)
        self.decoder_revision = decoder_revision or {"commit": None, "dirty": None, "source": "unavailable"}
        self._commit = self.decoder_revision.get("commit")
        self._metrics = metrics
        self._write_fn = write
        self._wall_ns = wall_clock_ns
        self._cond = threading.Condition()
        self._pending: deque = deque()
        self._inflight = 0
        self._seq = 0
        self._closing = False
        self._abandoned = False
        self._state = "starting"
        self.last_error: str | None = None
        self.counts = dict.fromkeys((
            "eligible", "enqueued", "persisted", "dropped_queue_full", "dropped_writer_unavailable",
            "dropped_write_failed", "dropped_shutdown", "write_failures", "rotations",
            "retention_deletions", "retention_deleted_bytes",
        ), 0)
        self.high_water = 0
        self.recovered_partial_bytes = 0
        self.recovered_temp_files = 0
        self.bytes_written = 0
        self._fd: int | None = None
        self._partial = 0
        self._lock_fd: int | None = None
        self._segment: Path | None = None
        self._segment_bytes = 0
        self._segment_seq = 0
        self._disk_bytes: int | None = None
        self._segments: int | None = None
        self._first_pending_at = 0.0
        self._retry_at = 0.0
        self._backoff = 0.5
        self._next_maintenance = 0.0
        self._started_ms = wall_clock_ns() // 1_000_000
        self._report_queue()
        self._report_storage()
        self._thread = threading.Thread(target=self._run, name="netradar-frame-journal", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------ producer side

    @property
    def state(self) -> str:
        return self._state

    def submit(self, validated: ValidatedFrame) -> None:
        """Enqueue one validated frame. O(1), never blocks on I/O, never raises."""
        try:
            decoded_at = self._wall_ns() // 1_000_000
            with self._cond:
                seq = self._seq
                self._seq += 1
                self.counts["eligible"] += 1
                if self._state in ("failed", "closed") or self._closing:
                    outcome = "dropped_writer_unavailable"
                elif len(self._pending) >= self.config.queue_records:
                    outcome = "dropped_queue_full" if self._state == "healthy" else "dropped_writer_unavailable"
                else:
                    outcome = "enqueued"
                    if not self._pending:
                        self._first_pending_at = time.monotonic()
                    self._pending.append((validated, seq, decoded_at))
                    self.high_water = max(self.high_water, len(self._pending))
                    if len(self._pending) >= self.config.batch_records:
                        self._cond.notify()
                self.counts[outcome] += 1
                depth = len(self._pending)
            self._observe({"eligible": 1, outcome: 1})
            if self._metrics is not None:
                self._metrics.observe_queue(stage="journal", depth=depth, capacity=self.config.queue_records)
        except Exception:  # The RF path must never fail because of the journal.
            log.exception("Frame journal submit failed")

    def pending(self) -> int:
        with self._cond:
            return len(self._pending) + self._inflight

    def close(self, timeout: float | None = None) -> dict:
        """Drain within the bound, then count anything left as dropped_shutdown."""
        timeout = self.config.drain_timeout_seconds if timeout is None else timeout
        with self._cond:
            self._closing = True
            self._cond.notify_all()
        self._thread.join(timeout)
        with self._cond:
            leftover = len(self._pending)
            if self._thread.is_alive():
                # The writer is stuck in I/O. Its in-flight batch may still reach
                # disk later; it is counted as dropped and not counted again.
                leftover += self._inflight
                self._inflight = 0
                self._abandoned = True
            self._pending.clear()
            if leftover:
                self.counts["dropped_shutdown"] += leftover
            self._state = "closed"
        if leftover:
            self._observe({"dropped_shutdown": leftover})
        self._report_queue()
        self._report_storage()
        return self.summary()

    def summary(self) -> dict:
        with self._cond:
            return {
                "state": self._state, **self.counts, "pending": len(self._pending) + self._inflight,
                "queue_high_water": self.high_water, "queue_capacity": self.config.queue_records,
                "bytes_written": self.bytes_written, "disk_bytes": self._disk_bytes,
                "segments": self._segments, "last_error": self.last_error,
            }

    # ------------------------------------------------------------------ metrics

    def _observe(self, counters: dict | None = None, duration_ns: int | None = None) -> None:
        if self._metrics is None:
            return
        try:
            self._metrics.observe("journal", counters=counters, duration_ns=duration_ns)
        except Exception:  # A finished collector must not break the journal.
            pass

    def _report_queue(self) -> None:
        if self._metrics is None:
            return
        try:
            with self._cond:
                depth = len(self._pending)
            self._metrics.observe_queue(stage="journal", depth=depth, capacity=self.config.queue_records)
        except Exception:
            pass

    def _report_storage(self) -> None:
        if self._metrics is None:
            return
        try:
            self._metrics.observe_journal_storage(
                state=self._state, disk_bytes=self._disk_bytes, segments=self._segments,
                max_bytes=self.config.max_bytes, max_age_seconds=self.config.max_age_seconds,
            )
        except Exception:
            pass

    def _set_state(self, state: str, error: str | None = None) -> None:
        with self._cond:
            if self._state == "closed":
                return
            self._state = state
            if error is not None:
                self.last_error = error
        self._report_storage()

    # ------------------------------------------------------------------ writer thread

    def _run(self) -> None:
        try:
            self._loop()
        except BaseException as exc:  # noqa: BLE001 - record any writer death explicitly
            log.exception("Frame journal writer stopped")
            with self._cond:
                lost = len(self._pending) + self._inflight
                self._pending.clear()
                self._inflight = 0
                self.counts["dropped_write_failed"] += lost
                self._state = "failed"
                self.last_error = f"writer stopped: {exc!r}"
            if lost:
                self._observe({"dropped_write_failed": lost})
            self._report_storage()
        finally:
            self._close_segment()
            self._release_lock()

    def _loop(self) -> None:
        self._try_open_storage()
        while True:
            with self._cond:
                while True:
                    now = time.monotonic()
                    if self._closing:
                        break
                    if self._pending and now >= self._retry_at and (
                        len(self._pending) >= self.config.batch_records
                        or now - self._first_pending_at >= self.config.flush_interval_seconds
                    ):
                        break
                    if now >= self._next_maintenance:
                        break
                    deadline = self._next_maintenance
                    if self._pending:
                        deadline = min(deadline, max(self._retry_at,
                                                     self._first_pending_at + self.config.flush_interval_seconds))
                    self._cond.wait(max(0.0, deadline - now))
                if self._closing and not self._pending:
                    return
                batch = []
                if self._pending and (self._closing or time.monotonic() >= self._retry_at):
                    while self._pending and len(batch) < self.config.batch_records:
                        batch.append(self._pending.popleft())
                    self._inflight = len(batch)
                    if self._pending:
                        self._first_pending_at = time.monotonic()
            self._report_queue()
            if batch:
                self._write_batch(batch)
            if time.monotonic() >= self._next_maintenance:
                self._next_maintenance = time.monotonic() + MAINTENANCE_SECONDS
                self._maintain()

    def _try_open_storage(self) -> bool:
        if self._lock_fd is not None:
            return True
        try:
            directory = self.config.directory
            directory.mkdir(parents=True, exist_ok=True)
            fd = os.open(directory / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                raise
            self._lock_fd = fd
            self._recover()
            self._maintain()
            self._set_state("healthy")
            return True
        except OSError as exc:
            self._fail(f"cannot open journal directory: {exc}")
            return False

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None

    def _recover(self) -> None:
        """Remove interrupted temporaries and finish segments of crashed writers."""
        directory = self.config.directory
        for entry in os.scandir(directory):
            if entry.name.startswith("frames-") and entry.name.endswith(TMP_SUFFIX):
                os.unlink(entry.path)
                self.recovered_temp_files += 1
        for path in _segment_files(directory):
            if path.suffix == ".jsonl":
                compressed = path.with_name(path.name + ".gz")
                if compressed.exists():
                    path.unlink()  # The rename of the .gz completed; the plain copy is redundant.
                elif self.config.compress:
                    self._compress(path)

    def _fail(self, error: str) -> None:
        self.counts["write_failures"] += 1
        self._observe({"write_failures": 1})
        self._retry_at = time.monotonic() + self._backoff
        self._backoff = min(self._backoff * 2, MAX_BACKOFF_SECONDS)
        log.warning("Frame journal degraded: %s", error)
        self._set_state("degraded", error)
        self._close_segment()

    def _open_segment(self) -> None:
        created = self._wall_ns() // 1_000_000
        self._segment_seq += 1
        name = f"frames-{created:013d}-{os.getpid()}-{self._segment_seq:06d}.jsonl"
        path = self.config.directory / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o640)
        self._fd, self._segment, self._segment_bytes = fd, path, 0
        header = {
            "schema": SCHEMA, "kind": "segment", "capture_id": self.capture_id,
            "created_at_unix_ms": created, "created_at_source": "host_wall_clock",
            "process_started_at_unix_ms": self._started_ms, "pid": os.getpid(),
            "config_id": self.config_id, "receiver_config": self.receiver_config,
            "decoder_revision": self.decoder_revision,
        }
        data = (json.dumps(header, separators=(",", ":"), allow_nan=False) + "\n").encode()
        written = self._write_all(data)
        self._segment_bytes += written
        if self._disk_bytes is not None:
            self._disk_bytes += written
        if self._segments is not None:
            self._segments += 1

    def _write_all(self, data: bytes) -> int:
        """Write everything or raise; ``self._partial`` holds bytes written before an error."""
        view = memoryview(data)
        written = 0
        try:
            while written < len(data):
                count = self._write_fn(self._fd, view[written:])
                if count <= 0:
                    raise OSError(errno.EIO, "short write")
                written += count
                self._partial = written
        finally:
            self.bytes_written += written
        return written

    def _close_segment(self, *, sync: bool = True) -> Path | None:
        path, fd = self._segment, self._fd
        self._fd = self._segment = None
        if fd is not None:
            try:
                if sync:
                    os.fsync(fd)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        return path

    def _write_batch(self, batch: list) -> None:
        started = time.monotonic_ns()
        lines = []
        for validated, seq, decoded_at in batch:
            try:
                lines.append(json.dumps(frame_record(
                    validated, seq=seq, decoded_at_unix_ms=decoded_at, config=self.config_id,
                    decoder_revision=self._commit), separators=(",", ":"), allow_nan=False) + "\n")
            except Exception as exc:  # A malformed record must not stop the journal.
                lines.append(None)
                self.last_error = f"unserializable frame: {exc!r}"
        data = "".join(line for line in lines if line is not None).encode()
        bad = sum(line is None for line in lines)
        persisted = 0
        written = 0
        error = None
        already_counted = data_started = False
        try:
            if self._lock_fd is None and not self._try_open_storage():
                already_counted = True  # _try_open_storage recorded the failure.
                raise OSError(errno.EAGAIN, self.last_error or "journal unavailable")
            if self._fd is None:
                self._open_segment()
            self._partial = 0
            data_started = True
            written = self._write_all(data)
            persisted = len(batch) - bad
        except Exception as exc:  # noqa: BLE001 - OSError (ENOSPC, EACCES, EIO) or a writer bug
            written = self._partial if data_started else 0
            # Only complete lines count; the reader skips an unterminated tail.
            persisted = bytes(data[:written]).count(b"\n")
            error = f"write failed: {exc}" if isinstance(exc, OSError) else f"writer exception: {exc!r}"
        duration = time.monotonic_ns() - started
        with self._cond:
            if self._abandoned:
                return
            self._inflight = 0
            failed = len(batch) - persisted
            self.counts["persisted"] += persisted
            self.counts["dropped_write_failed"] += failed
        self._segment_bytes += written
        if self._disk_bytes is not None:
            self._disk_bytes += written
        counters = {"persisted": persisted}
        if failed:
            counters["dropped_write_failed"] = failed
        self._observe(counters, duration_ns=duration)
        if error is not None or bad:
            if already_counted:
                return
            self._fail(error if error is not None else self.last_error)
            return
        self._backoff = 0.5
        if self._state != "healthy":
            self._set_state("healthy")
        if self._segment_bytes >= self.config.segment_bytes:
            self._rotate()
        elif self._disk_bytes is not None and self._disk_bytes > self.config.max_bytes:
            self._maintain()
        else:
            self._report_storage()

    def _rotate(self) -> None:
        path = self._close_segment()
        self.counts["rotations"] += 1
        self._observe({"rotations": 1})
        if path is not None and self.config.compress:
            self._compress(path)
        self._maintain()

    def _compress(self, path: Path) -> None:
        """gzip a closed segment; drop an unterminated trailing line first."""
        target = path.with_name(path.name + ".gz")
        temporary = path.with_name(target.name + TMP_SUFFIX)
        try:
            with open(path, "rb") as source:
                end = _complete_length(source)
                self.recovered_partial_bytes += os.fstat(source.fileno()).st_size - end
                source.seek(0)
                with open(temporary, "wb") as raw:
                    with gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=6, mtime=0) as packed:
                        remaining = end
                        while remaining:  # Stream: memory stays bounded by the copy block.
                            block = source.read(min(COPY_BLOCK_BYTES, remaining))
                            if not block:
                                break
                            packed.write(block)
                            remaining -= len(block)
                    raw.flush()
                    os.fsync(raw.fileno())
            os.utime(temporary, ns=(os.stat(path).st_atime_ns, os.stat(path).st_mtime_ns))
            os.replace(temporary, target)
            path.unlink()
        except OSError as exc:
            # The plain segment stays readable; retry compression at next startup.
            try:
                temporary.unlink()
            except OSError:
                pass
            log.warning("Could not compress journal segment %s: %s", path.name, exc)

    def _maintain(self) -> None:
        """Retention by age (closed segments) and by bytes (every file in the directory)."""
        directory = self.config.directory
        try:
            now_ns = self._wall_ns()
            closed = []
            total = 0
            segments = 0
            for entry in os.scandir(directory):
                if not entry.is_file(follow_symlinks=False):
                    continue
                stat = entry.stat(follow_symlinks=False)
                total += stat.st_size
                if SEGMENT_RE.match(entry.name):
                    segments += 1
                    if self._segment is None or entry.path != str(self._segment):
                        closed.append((stat.st_mtime_ns, entry.name, stat.st_size))
            closed.sort()
            deleted = deleted_bytes = 0
            for mtime_ns, name, size in list(closed):
                # Clock moved backwards: a future mtime has age 0 and is kept.
                age = max(0, now_ns - mtime_ns) / 1e9
                if age > self.config.max_age_seconds or total > self.config.max_bytes:
                    try:
                        os.unlink(directory / name)
                    except FileNotFoundError:
                        pass
                    total -= size
                    segments -= 1
                    deleted += 1
                    deleted_bytes += size
            self._disk_bytes, self._segments = total, segments
            if deleted:
                self.counts["retention_deletions"] += deleted
                self.counts["retention_deleted_bytes"] += deleted_bytes
                self._observe({"retention_deletions": deleted, "retention_deleted_bytes": deleted_bytes})
        except OSError as exc:
            log.warning("Frame journal retention failed: %s", exc)
        self._report_storage()


# ---------------------------------------------------------------------- reading


@dataclass
class ReadStats:
    files: int = 0
    frames: int = 0
    segment_headers: int = 0
    partial_trailing_lines: int = 0
    invalid_lines: int = 0
    unsupported_schema: int = 0
    unreadable_files: int = 0
    vanished_files: int = 0

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def journal_inputs(path: Path) -> list[Path]:
    """A journal directory's segments, or a single exported/segment file."""
    path = Path(path)
    if not path.is_dir():
        return [path]
    files = _segment_files(path)
    names = {file.name for file in files}
    # Compression renames X.jsonl.gz into place before unlinking X.jsonl.
    return [file for file in files if file.name + ".gz" not in names]


def iter_records(path: Path, stats: ReadStats | None = None) -> Iterator[dict]:
    """Yield supported records from a journal directory or export file.

    A trailing line without newline (a write in progress or interrupted by a
    crash) is skipped and counted, as are corrupt lines and unknown schemas.
    """
    stats = stats if stats is not None else ReadStats()
    for file in journal_inputs(path):
        try:
            if file.name.endswith(".gz"):
                with gzip.open(file, "rb") as handle:
                    data = handle.read()
            else:
                data = file.read_bytes()
        except FileNotFoundError:
            compressed = file.with_name(file.name + ".gz")
            try:
                with gzip.open(compressed, "rb") as handle:
                    data = handle.read()  # Compressed while we were listing.
            except (OSError, EOFError):
                stats.vanished_files += 1  # Retention removed it while we were reading.
                continue
        except (OSError, EOFError) as exc:
            log.warning("Unreadable journal file %s: %s", file, exc)
            stats.unreadable_files += 1
            continue
        stats.files += 1
        lines = data.split(b"\n")
        if lines and lines[-1]:
            stats.partial_trailing_lines += 1
        for line in lines[:-1]:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                stats.invalid_lines += 1
                continue
            if not isinstance(record, dict):
                stats.invalid_lines += 1
                continue
            if record.get("schema") not in SUPPORTED_SCHEMAS:
                stats.unsupported_schema += 1
                continue
            kind = record.get("kind")
            if kind == "frame":
                stats.frames += 1
            elif kind == "segment":
                stats.segment_headers += 1
            yield record
