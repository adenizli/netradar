# Validated-frame journal (issue #23)

The journal keeps every Mode S frame that NetRadar's decoder validates,
including CRC-valid DF17 type codes that the decoder does not decode yet. The
frames can later be re-decoded by a newer parser, searched and exported. It
records compact frame records, never raw IQ. It is **opt-in** and is **not
enabled on the production station**: `start.sh`, systemd units and
`~/.config/netradar.env` are unchanged. Raspberry Pi acceptance is still
pending (see the end of this page).

## Where it sits in the pipeline

```
IQ → DSP preambles/PPM → ModeSFrame candidates → ADSBDecoder CRC acceptance ──► validated_sink ──► FrameJournal.submit
                                                        │                              (bounded queue)
                                                        └─► type-code dispatch → DecodedEvent → backend
```

`ADSBDecoder(validated_sink=journal.submit)` calls the sink after CRC
acceptance and **before** type-code dispatch (contract `ValidatedFrame`, see
[CONTRACTS.md](CONTRACTS.md#b2-decoder---validated-frame-consumers)). This
journals:

- CRC-clean DF17 frames (`validation: crc24_clean`).
- Single-bit corrections accepted by the existing policy for an aircraft
  heard clean within 60 s (`crc24_single_bit_corrected`). These keep the
  demodulated `received_hex` and the validated `hex` separately, plus the
  corrected bit. They are never labeled clean.
- CRC-valid frames whose type code produces no `DecodedEvent` (for example TC
  5–8, 28, 29, 31). The decoder still counts them as `unsupported_tc`.

The journal never records rejected candidates. CRC-invalid noise, two-bit
errors, single-bit errors from unknown aircraft and other downlink formats
never reach the sink and are never associated with an ICAO. Journaling at the
`DecodedEvent` layer would lose the unsupported type codes and the
received/validated distinction.

The DSP can report one RF burst at two adjacent sample offsets. Both reports
are validated and journaled as separate records because the journal keeps
exactly what the decoder accepted. `stats` reports identical bytes less than
one frame (240 samples) apart as `same_bytes_within_one_frame`.

## Enabling it

```sh
.venv/bin/python -m netradar.pipeline --iq CAPTURE.cu8 \
  --journal-dir "${XDG_STATE_HOME:-$HOME/.local/state}/netradar/journal"
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--journal-dir` | off | Directory for segments. It must be outside the NetRadar checkout; the pipeline refuses a path inside it so that deployments (`git`) cannot remove it. |
| `--journal-max-bytes` | 200 MiB | Budget for **every file in the directory**: active segment, closed segments, temporaries, lock file and foreign files. |
| `--journal-max-age-hours` | 24 | Closed segments older than this are deleted. |
| `--journal-segment-bytes` | 8 MiB | Rotate the active segment at this size; at most a quarter of the budget. |
| `--journal-queue-records` | 4096 | Bounded in-memory queue (≈ 1 KiB per queued frame). |
| `--journal-drain-timeout-seconds` | 5 | Bounded shutdown drain. |
| `--journal-no-compress` | off | Keep closed segments as plain JSONL instead of gzip. |

The defaults are engineering starting points, not measured optima. They must
be checked against real traffic and SD-card behavior on the Pi.

## Record schema `netradar.frame-journal/1`

Each segment starts with one `segment` header record, followed by one
`frame` record per line. Keys are fixed. A value that NetRadar does not
measure is `null` with an explicit source, never zero.

```json
{"schema":"netradar.frame-journal/1","kind":"frame","capture_id":"…","source":"rf","seq":41,
 "sample_index":123456789,"sample_rate_hz":2000000,
 "observed_at_unix_ms":null,"observed_at_source":"unavailable",
 "decoded_at_unix_ms":1795976828355,"decoded_at_source":"host_wall_clock",
 "bits":112,"df":17,"tc":31,"icao":"4840D6","address_source":"aa_field",
 "hex":"8D4840D6F8230002004AB8…","received_hex":"8D4840D6F8230002004AB8…",
 "validation":"crc24_clean","corrected_bit":null,
 "config_id":"015abd7f5cc57a2d","decoder_revision":"98ef40d…","signal":null}
```

- `capture_id`, `source` (`rf`, `replay`, `synthetic`) and `sample_index`
  (complex samples since capture start, the preamble position) identify the
  reception. `seq` numbers every validated frame offered to the journal in
  this capture. Gaps in `seq` are frames that were validated but not stored
  (dropped, or removed by retention).
- `observed_at_unix_ms` is present only when the capture has a measured
  sample-zero anchor (`--capture-start-unix-ms`). Otherwise it is `null` with
  `observed_at_source: unavailable`. `decoded_at_unix_ms` is the host clock
  when the decoder validated the frame. It lags RF reception by the IQ queue
  dwell and is not an RF timestamp.
- `address_source: aa_field` means the DF17 AA field announced the ICAO and
  the CRC remainder vouches for it.
- `signal` is `null`: NetRadar's DSP does not yet measure per-frame amplitude
  (#21). A future value must state its method and units. It must not present
  relative digital amplitude as calibrated dBm.
- `config_id` is the first 16 hex digits of SHA-256 over the canonical receiver
  configuration. The segment header carries the full `receiver_config`
  (input, sample rate, center frequency, chunk size, DSP tie limit and, for
  live RTL-SDR, gain, PPM and device index) and `decoder_revision` (commit,
  dirty flag, and whether they came from the launcher environment or `git`).

Readers skip and count any record whose `schema` is not supported. They never
reinterpret it.

## Writer, queue and failure semantics

- `submit()` is O(1). It takes the host time, assigns `seq`, appends to a
  bounded deque and returns. It never blocks on I/O and never raises; any
  internal error is logged and swallowed.
- Overflow policy: **drop newest**. A full queue counts `dropped_queue_full`
  while the writer is healthy, and `dropped_writer_unavailable` while it is
  starting, degraded, failed or closed.
- One daemon writer thread takes up to 512 records, or what has accumulated
  for 1 s, serializes them and appends them with a single `os.write` loop. There
  is no per-frame `fsync`. Segments are `fsync`ed when they rotate or close.
- Storage errors (ENOSPC, EACCES, EIO, a held directory lock) and unexpected
  writer exceptions put the writer into `degraded`. It closes the segment,
  counts `write_failures`, counts the batch's unwritten records as
  `dropped_write_failed`, and retries with backoff from 0.5 s to 30 s.
  After a failure it never appends to the damaged segment again. On a short
  write, only complete lines count as `persisted`, and readers skip the torn
  tail. Should the writer thread itself die, the state becomes `failed` and
  later frames are counted as `dropped_writer_unavailable`. None of this
  stops or slows RF acquisition.
- Shutdown drains the queue within `--journal-drain-timeout-seconds`. Records
  still queued, or in a write stuck past the bound, are counted as
  `dropped_shutdown`. An abandoned in-flight batch may still reach disk later,
  so `dropped_shutdown` is an upper bound.
- Exclusive use: the writer holds `flock` on `.journal.lock`. A second writer
  on the same directory stays degraded and drops records. It does not
  interleave with the first.

Accounting invariants (tested, and checked by the backend on every telemetry
update):

```
eligible = enqueued + dropped_queue_full + dropped_writer_unavailable
enqueued = persisted + pending + dropped_write_failed + dropped_shutdown
```

The journal retains every validated frame under the measured normal load. It
is **not lossless under arbitrary load or storage failure**: losses are bounded
by the queue and always counted.

## Storage, rotation and retention

Files are named `frames-<created ms>-<pid>-<sequence>.jsonl`. Every process
start opens a new segment. A segment from an earlier process is never appended
to. A closed segment is gzip-compressed to `….jsonl.gz.tmp`, fsynced, renamed
into place and then the plain file is unlinked. Compression streams in 256 KiB
blocks, so memory stays bounded.

Retention runs at startup, after each rotation, when the byte budget is
exceeded and every 30 s:

1. Closed segments whose modification time is older than the maximum age are
   deleted. When the wall clock has stepped backwards, a segment's
   modification time can lie in the future. Its age then counts as 0 and the
   segment is kept, so a backward clock step never deletes data early. A
   forward step can delete closed segments early. The byte budget is still
   enforced either way, and the active segment is never deleted.
2. While all files in the directory exceed the byte budget, the oldest closed
   segments (by modification time, then name) are deleted.

Between checks, the directory can exceed the budget by at most one write batch
plus, during compression, one compressed copy of a segment.

Crash and restart recovery, on the next start:

- Leftover `*.tmp` files are removed.
- A plain segment whose `.gz` already exists is removed. The rename had
  completed.
- Other plain segments from crashed writers are compressed. An unterminated
  trailing line is dropped and counted (`recovered_partial_bytes`).
- Readers (`tools.frame_journal`) skip and count partial trailing lines,
  corrupt lines and unsupported schemas. They can read while the writer is
  active. A file deleted by retention during a read is counted as vanished.

The journal belongs outside the checkout. The suggested
`~/.local/state/netradar/journal` sits next to the launcher's existing state
files. Deployments and `git clean` cannot remove it.

### Why JSONL segments rather than SQLite WAL

Measured locally (macOS, Apple M1) with the same 13,486 records in 512-record
batches:

| Storage | CPU to write | Bytes kept | Bytes written (lower bound) |
| --- | ---: | ---: | ---: |
| JSONL segment | 0.070 s | 8.44 MB | 8.44 MB in 27 appends |
| + gzip on rotation | +0.044 s | 0.45 MB | 8.44 + 0.45 MB |
| SQLite WAL, no index | 0.074 s | 3.96 MB | 8.22 MB (db + WAL peak) |
| SQLite WAL, 3 indexes | 0.091 s | 5.06 MB | 9.54 MB (db + WAL peak) |

- Write amplification and SD wear are similar while writing: WAL pages are
  written again at checkpoint. Appended JSONL is purely sequential and touches
  no index pages.
- With SQLite, retention means `DELETE`, which leaves free pages to reuse or
  needs a `VACUUM` rewrite. With segments, retention is an `unlink`.
- Crash recovery is simpler with segments: append-only files, a torn tail
  that readers can detect, and atomic rename for compression. SQLite is also
  crash-safe, but adds a dependency and makes operators work with an opaque
  file.
- SQLite's advantage is indexed queries. The journal's queries are offline
  operator commands over at most the byte budget, and a linear scan is
  adequate there.

The synthetic load reuses 40 ICAOs and compresses about 18×. Expect a lower
ratio on real traffic; this must be measured on the Pi.

## Operator commands

All commands are offline and read-only, except `export`, which writes only its
`--output` file. `JOURNAL` is the journal directory or an exported file.

```sh
python -m tools.frame_journal stats JOURNAL [--json]
python -m tools.frame_journal query JOURNAL --icao 4840D6 --tc 31 --limit 50
python -m tools.frame_journal query JOURNAL --since 2026-11-29T10:00:00+03:00 --until 2026-11-29T11:00:00+03:00
python -m tools.frame_journal export JOURNAL --capture-id ID --output /tmp/window.jsonl --limit 10000
python -m tools.frame_journal replay JOURNAL --output /tmp/replay.jsonl
python -m tools.frame_journal compare /tmp/replay-old.jsonl /tmp/replay-new.jsonl
```

- Filters: `--icao`, `--capture-id`, `--source`, `--df`, `--tc`, `--validation`,
  `--since` (inclusive) and `--until` (exclusive). Times are Unix ms or
  ISO-8601 with an offset. `--time-field decoded` (the default) uses the host
  clock. `--time-field observed` uses measured capture time and never matches
  records without it.
- `export` is bounded by `--limit` (at most 1,000,000). It writes an `export`
  header with its filters, the `segment` header (receiver configuration) of
  each included capture, the frames and an `export_end` record with the count
  and whether `--limit` truncated it. It refuses to overwrite a file without
  `--force` and refuses to write into the journal directory.
- `replay` feeds the frames, in journal order, into a fresh `ADSBDecoder` per
  original capture. This is the production decoder; no second decoder is
  involved. By default it uses the received bytes, so CRC acceptance and the
  correction policy run again. `--bytes validated` replays the corrected bytes
  instead and is reported as a validation change. Events have
  `source: replay`, a new `replay-…` capture ID and
  `metadata.replay = {of_capture_id, of_source, of_seq, of_decoder_revision,
  journal_validation, input_bytes}`. Replay never contacts a backend and never
  touches live aircraft state or live metrics. A summary on stderr counts
  frames whose validation is the same, has changed, or no longer holds.
- `compare` matches events by original capture, `seq` and event type. It
  reports `same`, `changed`, `only_a` and `only_b`, with examples.
  `--fail-on-difference` exits 1 when they differ.

## Observability

The optional `journal` metrics stage (counters, queue, batch write latency,
storage and writer health) is described in [METRICS.md](METRICS.md#frame-journal).
The pipeline prints a one-line `Frame journal:` summary to stderr at exit.

## Measured overhead (development machine, not a Raspberry Pi)

`tools/journal_overhead.py` alternates journal-off and journal-on runs of the
real pipeline on identical synthetic CU8 bytes. Each run is a fresh process.
Measured: macOS 26.5.2, Apple M1, Python 3.11.5, 6 pairs per load, 30 s of
2 MS/s IQ processed faster than real time. Medians:

| Load | Validated frames | CPU off → on (s) | Wall off → on (s) | Peak RSS off → on (MiB) | Paired CPU Δ | Persisted / dropped | Queue high water | Bytes/frame on disk (uncompressed) | Batch write p95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 500 frames/s (10% corrupted) | 13,486 | 2.003 → 2.132 | 2.112 → 2.174 | 37.2 → 43.0 | +0.149 s (+7.6%) | 13,486 / 0 in all runs | 514–515 / 4096 | 33.8 (625.8) | 3.8–6.5 ms |
| 50 frames/s (10% corrupted) | 1,359 | 0.663 → 0.699 | 0.666 → 0.731 | 36.1 → 40.1 | +0.028 s (+4.1%) | 1,359 / 0 in all runs | 512 / 4096 | 625.2 (not rotated, plain) | 2.8–3.5 ms |

- The cost per validated frame is roughly 10–20 µs of CPU on the M1. At the
  station's observed live rate (2,894 decoded events in 30 min, see
  [FIELD_BASELINE.md](FIELD_BASELINE.md)), that is far below 0.1% of a core
  here.
- The percentages above are relative to replay, which runs about 15× faster
  than real time. Relative to the Pi's ~28% real-time producer CPU, the share
  is much smaller.
- Peak RSS grows by about 4–6 MiB: the gzip, json and thread machinery, plus
  up to one batch of queued frames.
- Replay delivers frames faster than real time, so the queue fills to one
  batch (512) before each write. At real-time rates it should stay far lower.
- Paired CPU differences vary between −0.13 and +0.47 s from run to run on
  this machine. Treat the medians as indicative.

## Privacy and access

The journal contains ICAO addresses, positions and identities that aircraft
broadcast, with reception times at this station. It stays on the receiver
host with `0640` segment permissions in a per-user state directory. It is not
served by the backend, and no API exposes it; access is for the local operator.
Retention is bounded by age and bytes as configured above. The journal holds
only what was received. It does not add or infer origin, destination, operator
or aircraft model.

## Remaining acceptance (open)

- **One-hour live Pi test.** Not run. It must show no additional IQ sample
  drops or DSP gaps from journaling, and acceptable CPU, RSS, queue high water
  and write latency at real traffic. Compare against a journal-off hour at the
  same gain.
- Storage bounded on the Pi's SD card: real bytes per frame, the real
  compression ratio, rotation and retention timing.
- Survives a restart on the Pi (crash recovery observed on real files).
- Valid unsupported-TC frames present in a real-RF journal, CRC-invalid noise
  absent, and replay re-decoding them.
- `start.sh` deliberately has no journal option yet. Running the live
  acceptance needs a reviewed change, for example an opt-in
  `NETRADAR_JOURNAL_DIR` passed to the pipeline, and a planned maintenance
  window. It is not part of this change.
