# Differential benchmark against a reference decoder (issue #14)

`python -m tools.diffbench` runs NetRadar's production DSP and decoder and a
pinned, independent reference decoder over **the same recorded CU8 bytes**. It
then reports, separately, where the two disagree on detection, CRC correction,
protocol coverage and position resolution. The reference is a verification
oracle only. It is not installed on the station, not imported by `netradar/`,
and never replaces NetRadar's acquisition, DSP or decoder.

```sh
tools/build_reference_decoder.sh            # once: pinned, hash-verified build
.venv/bin/python -m tools.diffbench --capture fixtures/synthetic_adsb_2msps.cu8
.venv/bin/python -m tools.diffbench --capture snippet.cu8   # sidecar from field_baseline
.venv/bin/python -m tools.diffbench --capture old.iq --sample-rate-hz 2000000 \
    --center-frequency-hz 1090000000                         # no sidecar: state the format
```

Results go to `.netradar-run/diffbench/<UTC time>-<sha>/` (ignored by Git) or
`--output-dir`: `report.json`, `report.md`, the normalized frame records of
each run (`netradar-frames.jsonl`, `reference-<mode>-frames.jsonl`), and each
decoder's stderr. Never commit IQ recordings or these outputs.

Exit status: `0` report complete; `2` invalid input (odd byte count, unknown
sample format, a sidecar that contradicts the command line, or a capture
without stated rate and frequency); `3` a decoder run failed, timed out, or the
capture changed during the run (the report is still written); `4` the reference
is missing, unpinned, or cannot read these exact bytes. A missing reference is
never replaced by synthetic reference output.

## Choice of reference

| Implementation | Version checked | Offline input | 2.0 MS/s CU8 as recorded? |
| --- | --- | --- | --- |
| **dump1090-mutability** | **v1.14** (tag, tarball SHA-256 `050870db…fb73a`) | `--ifile FILE` (UC8) | **Yes**: `demod_2000.c` is its native demodulator |
| dump1090-fa | 11.1 (Homebrew and tag source) | `--ifile`, `--iformat UC8/SC16/SC16Q11` | No: `Modes.sample_rate = 2400000` is hard-coded (`dump1090.c:156`), only `demod_2400.c` exists, no rate option |
| readsb | v3.16.21 | `--device-type ifile --ifile` | No: `Modes.sample_rate = 2400000` (`readsb.c:350`), only `demod_2400.c` |

dump1090-fa and readsb would demodulate NetRadar's 2.0 MS/s bytes with
2.4 MS/s timing. A valid comparison with them would need a resampled (converted)
input. It would no longer be identical-input, so it is not implemented. Their
profiles exist only to fail explicitly (exit `4`) with the reason above.
dump1090-mutability is archived (last push 2019) but is the direct ancestor of
dump1090-fa's Mode S decoding and reads our bytes without conversion. Its
`--oversample` 2.4 MS/s mode is not used because NetRadar accepts only 2.0 MS/s.

`tools/build_reference_decoder.sh [DIR]` downloads the v1.14 tarball, checks
its SHA-256, builds `dump1090` with the system C compiler and writes
`build.json` (source hash, binary hash, compiler, flags, platform) next to it.
librtlsdr headers are needed only because `dump1090.c` includes them. The
benchmark always uses `--ifile` and never opens an SDR. On the Pi, do not run a
benchmark while it could compete with the receiver for CPU during a soak.

## Reference interface as used

```
dump1090 --ifile CAPTURE.cu8 --mlat --no-fix   # run "nofix": CRC-clean frames only
dump1090 --ifile CAPTURE.cu8 --mlat --fix      # run "fix": plus 1-bit corrections
```

- **Input:** unsigned 8-bit interleaved I/Q at 2.0 MS/s, read directly from
  the capture path. The capture SHA-256 is checked again after all runs.
- **No network:** no `--net*` option is passed, so no sockets are opened. The
  child gets a minimal environment, no stdin and its own process group, and
  has a wall-clock limit (`--timeout-seconds`, default 900). After a timeout or
  failure the whole group is killed and reaped.
- **Version:** `--help` must report `dump1090-mutability v1.14`
  (`--allow-unpinned-reference` overrides). The binary's SHA-256 is recorded.
- **Output (verbose with `--mlat`):** per message, `@TTTTTTTTTTTT<hex>;`
  (a 48-bit 12 MHz counter), then `CRC:`, optional `No. of bit errors fixed: N`,
  `RSSI: x dBFS`, and format details including CPR positions.
- **Timing convention:** `timestamp = (preamble_sample + 256) × 6`, where 256
  is the trailing buffer the demodulator prepends (16 + 224 + 16 samples,
  `demod_2000.c`). This was derived from the source and verified on all
  fixtures (residual 0 samples). A timestamp that is not a whole sample is
  recorded as untimed. It is never rounded into an invented index.
- **Recording boundary:** `readDataFromFile` silently drops a final partial
  262,144-byte buffer, and the reference cannot report a preamble in the last
  256 samples of the final full buffer. Both decoders are compared only below
  `min(full_buffers × 131072 − 256, samples − 239) − tolerance`. NetRadar
  receptions after that point are counted as outside the compared region, not
  as NetRadar-only. The input is never padded.
- **CRC correction:** the default (`nofix`) applies none. `--fix` corrects
  single-bit errors without NetRadar's "ICAO heard clean in the last 60 s"
  condition. The reference does not print the received (pre-correction) bytes,
  so `received_hex` is null for it.
- **Signal:** `RSSI` is the mean pulse magnitude relative to digital full
  scale. It is recorded as `dBFS` with that method and is never relabeled as
  RF power. NetRadar records carry no signal value, because its DSP exposes
  none yet.

## Normalized records (`netradar.diffbench-frame/1`)

One JSON object per reported frame, for either decoder:

| Field | Meaning |
| --- | --- |
| `decoder`, `run`, `capture_sha256`, `seq` | Who reported it, which run (`netradar`, `nofix`, `fix`), input identity, output order |
| `hex`, `bits`, `df`, `type_code` | Validated bytes (after any correction), 56/112, DF, TC for DF17/18 |
| `icao`, `address_source` | `aa_field` (DF11/17/18 announce it). `parity_overlay` (DF0/4/5/16/20/21: recovered from parity, not independently verified). `unavailable` |
| `crc`, `corrected_bits` | `clean`, `corrected` (with bit count), `iid_overlay` (DF11 with interrogator ID), `parity_overlay` |
| `received_hex` | Demodulated bytes before correction. Null if the decoder does not expose them |
| `sample_index`, `timing` | Preamble start in 2.0 MS/s capture samples and how it was obtained. Null and `unavailable` when not exposed |
| `signal` | `{value, unit, method}` or null |
| `position` | `{latitude, longitude, method}` when that decoder resolved one for this frame, else null |

Null always means "not exposed by this decoder", never zero.

## Matching

1. **Reports to receptions.** NetRadar's detector can report one RF burst at
   adjacent sample offsets. Identical bytes whose preamble starts are less than
   240 samples (one 120 µs frame) apart are one reception: a transponder
   cannot overlap its own frames, and another aircraft's frame differs in its
   address. A clean report outranks a corrected duplicate of the same burst.
   The count of collapsed duplicates is reported.
2. **Timed occurrence matching (default).** Per byte string, receptions are
   paired in time order when their starts differ by at most
   `--tolerance-samples` (default 8 = 4 µs, at most 119). This is a maximum
   matching on a line. Repeated identical messages from one aircraft are
   hundreds of milliseconds apart and stay separate receptions. The median and
   range of the timing residual are reported as a check on the convention.
3. **Same burst, different bytes.** A one-sided NetRadar reception and a
   one-sided reference reception within the tolerance are reported as a
   conflict, not explained away.
4. **Aggregate multiset (fallback).** If the reference gives no usable
   timestamps (or `--matching multiset`), occurrences are counted per byte
   string. The report labels this method and states that it cannot show the
   two decoders heard the same burst.

## Report sections

- `netradar`: reported frames by CRC status, receptions inside and outside the
  compared region, collapsed duplicates, DF distribution. `netradar_funnel` is
  the complete loss-funnel snapshot (DSP and decoder stages) of the same run.
- `reference_nofix.df17_crc_clean_detection`: **the common, policy-free
  subset.** Zero-remainder DF17 on both sides: shared, NetRadar-only,
  reference-only, same burst with different bytes, type codes of each group,
  and bounded examples (`--example-limit`).
- `reference_fix.df17_with_correction`: clean plus corrected DF17 under each
  decoder's own correction policy, with the shared pairs broken down by CRC
  status (for example `netradar_corrected/reference_corrected`).
- `icaos_df17`: DF17 ICAO sets, shared and one-sided.
- `protocol_coverage`: reference receptions by DF, receptions in formats
  NetRadar does not decode, and ICAOs the reference saw only via DF11/DF18.
  These are not counted against NetRadar's detector.
- `positions`: for matched frames, how many each side resolved and the maximum
  and median disagreement in km. NetRadar uses global CPR pairs only, while the
  reference may also decode locally.
- `ground_truth` (synthetic sidecars only): found, missed (by DF) and extra
  receptions against generator truth. The truth is used for evaluation and is
  never decoder input.
- `performance`: per run, exit status, wall time, user and system CPU, peak
  RSS (from `wait4`), and capture duration divided by wall time. NetRadar's
  run also gives processing time excluding interpreter start-up. Figures are
  for the reported host only.
- `comparison_digest`: SHA-256 of the comparison section. Identical inputs
  give the same digest, so a changed digest flags a behavioral change.

The reference is not ground truth. A NetRadar-only reception is not
automatically a false positive, and a reference-only reception is not a proven
missed transmission. Inspect examples and the funnel before tuning DSP.

## Results so far (local MacBook M1, not the Raspberry Pi)

| Capture | Duration | Result |
| --- | ---: | --- |
| `fixtures/synthetic_adsb_2msps.cu8` (7 ideal frames) | 0.28 s | DF17 clean: 6 shared, 0/0 one-sided, residual 0. Frame 7 (sample 530,000) lies in the reference's discarded partial buffer and is excluded |
| Scenario capture in `tests/test_diffbench.py` | 1.5 s | Repeats, unsupported TC31: 4 shared clean. Known-ICAO 1-bit error: corrected by both. Unknown-ICAO 1-bit error: reference-only under `--fix` (policy difference). 2-bit error and noise: neither. DF11 and DF18: protocol coverage |
| Dense synthetic load (`python -m tools.diffbench.synthetic`, 100 frames/s) | 60 s | 5,999/5,999 shared in the compared region. NetRadar ≈ 1.4 s wall, 1.4 s CPU, 40 MiB RSS (≈ 41× real time). Reference ≈ 0.7 s, 0.7 s CPU, 6.7 MiB (≈ 85×). Digest identical over 3 runs |
| `adsb.iq` (historical real capture, no sidecar, 5 s, byte σ 0.72) | 5 s | Both decoders report 0 frames in both reference modes. The capture is near-silent, and NetRadar's 333 DF17 prefixes all fail the tie rule |

**Real-air acceptance is pending.** No local capture with live traffic
exists, and the station is not used to make one during the soak. Run the
benchmark on `tools/field_baseline.py` snippets (they carry sidecars) when an
authorized capture is available, ideally including empty and noisy windows.
