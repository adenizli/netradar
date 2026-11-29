# Operating the 24/7 receiver

How the Raspberry Pi station runs unattended, recovers from failures, takes updates
and keeps its records. Issue #20 tracks the acceptance work. The README covers first-time
installation (`bash scripts/pi_install_service.sh`).

## Process model

| Unit (scope) | What runs | Restart policy |
| --- | --- | --- |
| `netradar.service` (user, linger) | `start.sh --service` → FastAPI on `127.0.0.1:8000` + SDR supervisor → `netradar.pipeline --rtl-sdr` → `rtl_sdr` | systemd `Restart=always`, 15 s, if the launcher or FastAPI exits. The launcher restarts only the pipeline itself (below). |
| `netradar-update.timer` (user) | `scripts/pi_update.sh` every 2 min | one-shot |
| `netradar-monitor.service` (system, or user fallback) | `tools/station_monitor.py` with the system Python: power, shutdown, network, throttling and receiver events, metrics history | `Restart=always`, 10 s |
| systemd watchdog drop-in | `RuntimeWatchdogSec=14s` | the SoC watchdog reboots a hung kernel/systemd |

Exactly one process owns the dongle:

- **Launcher ownership is an exclusive `flock(2)`** on `.netradar-run/launcher.lock`,
  taken atomically on fd 9 by both `--pi` and `--service`. The file is never unlinked
  or replaced. The kernel releases the lock however the launcher exits, including
  SIGKILL. uvicorn, the pipeline and the loop's `sleep` close fd 9, so an orphaned child
  can never hold it.
- `.netradar-run/pi/{pid,session}` is metadata for `--stop-pi` and diagnosis, not
  ownership. A launcher that holds the lock moves leftover metadata to
  `.netradar-run/pi.stale.<epoch>.<pid>` (five newest kept) and never signals the
  recorded PID. A live launcher from before the lock existed (its command line is
  `start.sh --pi|--service`) is respected.
- A backend already answering on `127.0.0.1:8000` (for example, an orphan in manual
  mode) blocks start-up.
- Before every SDR start or supervised restart, the launcher checks `pgrep -x rtl_sdr`.
  `--pi` refuses; `--service` backs off (exit code 75 in the restart log) until the
  device is free. The pipeline runs in its own process group, and the supervisor reaps
  that whole group before every restart.

Field tools (`gain_sweep`, `field_baseline`) need the service stopped first (see
Maintenance).

### Incident 2026-11-28: PID reuse blocked the receiver

`netradar.service` exited with status 1 on every start. `.netradar-run/pi/pid` from a
Nov 22 session held PID 1084. After a reboot, that PID belonged to an unrelated uvicorn
web app (`netradar-web.service`, port 5173). The old launcher only checked `kill -0`,
saw a live PID and refused forever. Recovery: stop the service, confirm no `rtl_sdr` or
pipeline runs, move `.netradar-run/pi` aside (`mv .netradar-run/pi
.netradar-run/pi.stale.$(date +%s)`), start the service. Never kill the recorded PID.
The flock ownership above makes this recovery automatic.

The station does not depend on the Mac. `./start.sh` on the Mac only opens an SSH
tunnel and the Vite UI when the service is installed. Closing it, or shutting the Mac
down, does not touch the receiver.

## Failure handling

| Failure | Detection | Recovery | Evidence so far |
| --- | --- | --- | --- |
| `rtl_sdr` exits (device missing, busy, USB error) | pipeline raises with the stderr tail, exit 2 | supervisor backoff 5→10→…→300 s; reset after 300 s healthy | unit + launcher tests with fake `rtl_sdr` |
| IQ stalls while `rtl_sdr` stays alive (USB stall, unplug) | no IQ bytes for 10 s (`--stall-timeout-seconds`) | pipeline exits 2 → supervisor restart | tests with a silent fake; **not yet reproduced on the Pi** |
| Pipeline crash or OOM kill | launcher sees the child gone | process group reaped, backoff restart | launcher test (SIGKILL) |
| Live delivery to FastAPI fails or backs up | `LiveDelivery` error → pipeline exits | supervisor restart; FastAPI keeps its state | existing #9 tests |
| FastAPI dies | launcher's 1 s check | launcher exits → systemd restarts the unit after 15 s | — |
| Kernel or systemd hang | hardware watchdog | reboot | installed by PR #29, **not yet verified on the Pi** |
| Power loss | — | Pi 4 boots when power returns; linger starts the user units | PR #29, **not yet verified on the Pi** |
| Internet or Mac gone | monitor logs network outages | none needed: the receiver is local | — |
| Bad deployment | readiness gate after restart | automatic rollback, commit marked bad | updater tests |

Degraded states are explicit in `GET /api/diagnostics`. `receiver_state` describes the
producer capture (`receiver_down`, `receiver_silent`, `no_valid_traffic`, …).
`supervisor.state` is `backoff` while a restart is pending, with
`consecutive_failures`, `last_exit_code` and `restart_delay_seconds`. Restarts never
stop: an unattended station must come back once the dongle is re-seated. The backoff
caps the rate at one attempt per 5 minutes.

Persistent history, outside the Git checkout:

| File | Written by | Retention |
| --- | --- | --- |
| `~/.local/state/netradar/receiver-restarts.jsonl` | supervisor, one line per pipeline exit | rotated at 256 KiB (one `.1` kept) |
| `~/.local/state/netradar/deployments.jsonl` | updater, one line per attempt | rotated at 256 KiB |
| `~/netradar-logs/{olaylar.log,events.jsonl,rapor.md}` | station monitor | rotated at 2 MiB |
| system journal | everything (`journalctl --user -u netradar`) | persistent, capped at 100 MB |
| `~/netradar-logs/metrics/metrics-YYYYMMDD.jsonl` | station monitor, one snapshot per minute | 14 days (relative to the newest file) and 128 MB, whichever is smaller |

Timestamps are Unix seconds from the Pi clock. The Pi has no RTC, so lines written
before NTP sync can be wrong. Restart lines also carry `boot_id` and `uptime_seconds`
to order them within a boot.

## Metrics history

`netradar-monitor.service` keeps a persistent, bounded history so trends survive receiver
restarts, updates and reboots (`tools/metrics_history.py`, system Python only). Each
minute it appends one JSON line (`schema: netradar.metrics_snapshot/1`) containing:

- `host`: CPU utilization since the previous snapshot, load, available memory, free disk
  on the log file system, and SoC temperature;
- `diagnostics`: receiver state, heartbeat age, `build`, `supervisor`, backend counters
  (including `aircraft_tracked`/`aircraft_evicted`), producer and backend CPU seconds and
  RSS, the throttling mask, and for the current capture its ID, source, elapsed time,
  every cumulative stage counter (acquisition, DSP, decoder, delivery), IQ and delivery
  queue gauges, distinct-ICAO windows and p50/p95/p99 latencies. It is null when the
  backend does not answer, which is itself a recorded gap;
- `aircraft`: aircraft the backend updated since the previous snapshot, with
  `[lat, lon, altitude_ft]` only when the position itself was updated within the
  interval. Stale fixes are never recorded as fresh.

Counters are cumulative per `capture_id` and restart at zero with every receiver start.
Compute rates from consecutive snapshots of the same capture, and sum across captures.
`at_unix` comes from the Pi clock (see `clock_synced`). `monotonic` and `boot_id` order
lines within a boot. A snapshot is about 2–5 KB, roughly 3–7 MB per day. Options:
`--metrics-interval`, `--metrics-max-days`, `--metrics-max-mb`, `--no-metrics`
(edit the `ExecStart` of the monitor unit).

Live values stay available as Prometheus text at `/metrics` (low cardinality, no ICAO
labels). To graph them remotely, scrape through the SSH tunnel from a Mac or server running
Prometheus/Grafana. Nothing heavier than the monitor runs on the Pi itself.

## Inspecting the station

Remote access uses the SSH alias `netradar-pi`.

```bash
ssh netradar-pi 'XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user status netradar.service netradar-monitor.service netradar-update.timer --no-pager'
ssh netradar-pi 'journalctl --user-unit netradar.service -n 50 --no-pager'   # receiver logs
ssh netradar-pi 'journalctl --user-unit netradar-update.service -n 30 --no-pager'
ssh netradar-pi 'cd netradar && python3 tools/receiver_ready.py --timeout 60 --settle 20'
ssh netradar-pi 'pgrep -a rtl_sdr; vcgencmd get_throttled; vcgencmd measure_temp'
```

Raspberry Pi OS keeps the journal in RAM by default. Per-user journal files then do not
exist and `journalctl --user` reports "No journal files". `--user-unit` reads the
user units' lines from the system journal (the `netradar` user is in `adm`). The
persistent, size-capped journal is part of `pi_install_service.sh --system`.

## Installing without sudo

`bash scripts/pi_install_service.sh --user-only` installs the user units and runs the
station monitor as a user service (`deploy/systemd/netradar-monitor-user.service`). It
never calls sudo. `bash scripts/pi_install_service.sh --system`, run from a terminal
because it asks for the password, adds the system monitor (and removes the user one),
the persistent journal and the hardware watchdog drop-in. The user-level monitor cannot
observe the very end of a shutdown or early boot as precisely as the system unit.

## Updates

### Policy

- The Pi follows a **channel branch**, by default `stable`. `stable` moves only when a
  developer promotes a commit that is already on `main` (merged through review):

  ```bash
  scripts/promote_stable.sh <commit>      # on the Mac: tests in a clean worktree, shows the log, asks
  ```

  `stable` only fast-forwards, and the promote script refuses to rewind it.
- Following `main` directly is an explicit opt-in (`--channel main`, which writes
  `NETRADAR_UPDATE_BRANCH=main` to `~/.config/netradar.env`). Disable automatic
  updates entirely with `NETRADAR_AUTO_UPDATE=0` in the same file.
- Each candidate is validated in `.netradar-run/candidate` (a separate `git worktree`)
  before the live checkout changes: `bash -n` for all scripts, `compileall`,
  `tools/verify_fixtures.py` and a synthetic IQ replay through `netradar.pipeline`. All
  of it runs at `nice 19`. A failure marks the commit bad and leaves the live
  checkout untouched.
- After a runtime change the updater restarts the unit and runs
  `tools/receiver_ready.py --expect-commit <new>`. The check passes only when the
  backend reports the new commit, the supervisor is `running`, the capture is live
  `rf`, IQ arrives at ≥ 95% of the sample rate over 20 s, and the IQ queue dropped zero
  samples.
- Rollback: if the receiver was ready before and is not after, or the API answered
  before and does not after, the updater resets to the previous commit, restarts and
  records the commit as bad. If neither was ready before (for example, dongle
  unplugged), the new commit stays and the result is recorded as
  `deployed_receiver_not_ready`.
- Updates never overwrite local edits, diverged branches or untracked files. Settings
  (`~/.config/netradar.env`), logs, state and field captures (`.netradar-run/`, ignored by
  Git) are outside what `git merge --ff-only` and `git reset --keep` can touch.

### Releasing to production

1. Merge the reviewed PR to `main` (run the full validation locally; the repository
   has no CI).
2. On the Mac: `NETRADAR_PROMOTE_REMOTE=netradar bash scripts/promote_stable.sh <merged-commit>`.
   On a clone where the GitHub remote is the upstream of `main`, the remote is found
   automatically.
3. The Pi deploys on its next timer run when `NETRADAR_AUTO_UPDATE` is not `0`.
   Otherwise deploy deliberately with
   `NETRADAR_AUTO_UPDATE=1 bash scripts/pi_update.sh` on the Pi.

Dependencies: when `requirements*.txt` changes, the candidate's packages are installed
into `.netradar-run/venv-candidate`, never into the running `.venv`. Activation renames
`.venv` to `.netradar-run/venv-previous` and the candidate to `.venv`; rollback renames
them back.

### Legacy updater migration (one-time)

A Pi still running the pre-stable updater follows `main`. Before merging:

1. Write `NETRADAR_UPDATE_BRANCH=stable` to `~/.config/netradar.env`. The old updater
   honours this variable and skips, because the checkout is on `main`. Add
   `NETRADAR_AUTO_UPDATE=0` to also freeze the new updater.
   Stop the legacy timer for the migration: `systemctl --user stop netradar-update.timer`.
   The old updater ignores `NETRADAR_AUTO_UPDATE` and the update lock, and would follow
   `stable` the old way once the checkout is on it.
2. After promotion, point the checkout at the channel without changing files:
   `git fetch origin && git switch -C stable HEAD && git branch --set-upstream-to=origin/stable`
   (what `--channel stable` does in the new installer).
3. Run the *new* updater from the promoted commit, so the first deployment already uses
   candidate validation and receiver readiness:
   `git show origin/stable:scripts/pi_update.sh > .netradar-run/pi_update_bootstrap.sh &&
   NETRADAR_AUTO_UPDATE=1 bash .netradar-run/pi_update_bootstrap.sh`
4. Install the updated units: `bash scripts/pi_install_service.sh --user-only` (or the
   full installer with sudo). This re-enables and starts the timer, now running the new
   updater, which honours `NETRADAR_AUTO_UPDATE=0`.

An updater killed mid-deployment (timeout, power cut) leaves
`.netradar-run/deploy-pending`. The next run restarts the service and finishes the
readiness check, or rolls back. Transient validation errors (worktree or dependency
installation, for example while PyPI is unreachable) are retried after 30 minutes and
never mark the commit bad.

### Procedures

```bash
# On the Pi: which revision runs, which channel, recent deployments and restarts
bash scripts/pi_install_service.sh --status
curl -s 127.0.0.1:8000/api/diagnostics | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["build"], d["supervisor"])'

# Move the Pi to the stable channel (no file changes; stable must contain the running commit)
bash scripts/pi_install_service.sh --channel stable

# Is the receiver really working? (same check as the updater)
python3 tools/receiver_ready.py --timeout 60 --settle 20

# Deploy now instead of waiting for the timer
systemctl --user start netradar-update.service && journalctl --user -u netradar-update -n 30

# Manual rollback to a known-good commit (then mark the bad one so the timer skips it).
# If the bad release changed requirements, also restore the previous environment first:
#   mv .venv .netradar-run/venv-failed && mv .netradar-run/venv-previous .venv
git reset --keep <good-commit> && systemctl --user restart netradar.service
echo <bad-commit> > .netradar-run/bad-commit
python3 tools/receiver_ready.py --timeout 120 --settle 20
```

First migration: once this change reaches a Pi that still follows `main`, the old
updater deploys it once. From then on the updater logs that the Pi is on `main` while
the channel is `stable`, and stops updating. Promote a commit with
`scripts/promote_stable.sh`, then run `--channel stable` on the Pi (or opt in to `main`).

## Maintenance

- **Experiments that need the dongle** (`tools/gain_sweep.py`, `tools/field_baseline.py`):
  `systemctl --user stop netradar.service`, run the experiment, then
  `systemctl --user start netradar.service`. Never start a second `rtl_sdr` while the
  service runs.
- **Change gain or PPM:** edit `~/.config/netradar.env` (`NETRADAR_GAIN_DB=33.8`), then
  `systemctl --user restart netradar.service`.
- **Reboot:** `sudo reboot`. The monitor records who rebooted and the downtime.
- **Replace the dongle:** unplug and plug in again. The pipeline stalls or exits, then
  the supervisor retries with backoff. Check `--status` for the restart lines.

## 24-hour soak

The soak runs on the production service with real RF and only reads what the station
already records. On the Pi:

```bash
# Optional: freeze the commit for the run (NETRADAR_AUTO_UPDATE=0 in ~/.config/netradar.env)
bash scripts/soak.sh start                 # requires receiver readiness; records commit, config, host
bash scripts/soak.sh fault "unplug dongle" # BEFORE each deliberate fault, then perform it
bash scripts/soak.sh status
bash scripts/soak.sh report --station-lat <lat> --station-lon <lon>   # any time; PASS only after 24 h
```

`report.json` and `report.md` land in `~/netradar-logs/soak/<id>/`. Station coordinates are
passed only at report time and are not stored in the repository. The report contains the
commit(s) and receiver configuration; availability and telemetry gaps (from snapshot
spacing, reboots flagged); restarts with exit codes; acquired, emitted and processed
samples against the expected `elapsed × 2 MS/s`; application drops and DSP gaps;
preamble, DF17, CRC clean/corrected/rejected, unsupported DF/TC, CPR and delivery
outcomes; unique and positioned ICAOs; range max/p50/p95 by 30° sector and altitude band;
hourly CPU, temperature and RSS; throttling flags; deployments; and station events.

| Gate | Rule |
| --- | --- |
| `duration` | ≥ 24 h observed, within 2 snapshot intervals (gaps over 2 min do not count) |
| `pinned_revision` | one clean commit observed, no deployment or rollback inside the window |
| `iq_sample_loss` | zero application-queue drops and DSP gaps over ≥ 99% of the required time in capture evidence |
| `acquisition_throughput` | acquired samples ≥ 95% of elapsed × sample rate (upstream/USB loss) |
| `receiver_availability` | receiver live ≥ 99% of observed time outside declared fault windows |
| `delivery_losses` | zero rejected, undelivered or unconfirmed backend deliveries |
| `unexplained_restarts` | every supervisor restart, and every capture change without one (whole-service restart), within 10 min after a declared fault |
| `bounded_memory_storage` | producer and backend RSS growth ≤ 25% (last tenth vs first tenth), ≤ 4,096 tracked aircraft, ≥ 1 GiB free disk |
| `fault_recovery` | a live receiver state within 10 min of each declared fault (1-minute resolution) |
| `no_stale_positions_as_fresh`, `regression_tests` | NOT_MEASURED here: enforced by code and unit tests; run the suites for the soaked commit |

The verdict is PASS only when every gate above except the last row passes. Missing time or a missing fault
injection gives INCOMPLETE, never PASS. Limits: counters after a capture's last snapshot
(≤ 1 min before a crash) are not observed, but the restart log still records the crash.
Positions are sampled once per aircraft per minute, so the range figures are lower
bounds of what the decoder resolved.

Suggested fault injections (declare each one first): unplug and re-plug the dongle;
`pkill -9 -f netradar.pipeline`; `pkill -9 -f uvicorn`; `sudo reboot`. A pulled power
plug cannot be declared in advance. Record it with `soak.sh fault` just before pulling.

## Validated-frame journal (opt-in, not enabled)

`netradar.pipeline --journal-dir DIR` keeps CRC-validated frames in bounded,
rotating JSONL segments for later re-decoding ([FRAME_JOURNAL.md](FRAME_JOURNAL.md)).
The station does not use it: `start.sh`, the units and `netradar.env` pass no
journal option. Enabling it on the Pi needs a reviewed launcher change, a
one-hour live acceptance run, and a journal directory outside the checkout,
for example `~/.local/state/netradar/journal`. The pipeline refuses a
directory inside the checkout. Journal failures never stop the receiver: they
show up as `netradar_journal_*` drop counters and `netradar_journal_writer_state`.

## Known limitations

- Restarts never give up, and the backoff caps at 5 minutes, so a re-seated dongle can
  take up to 5 minutes to be picked up.
- A live-delivery failure ends the capture and restarts the pipeline (the fail-fast
  design from #9), so every backend hiccup starts a new capture.
- Timestamps come from the Pi clock, which has no battery. Lines written before NTP sync
  can be wrong. Restart lines carry `boot_id` and uptime.
- Pre-deploy validation runs a short, niced replay on the Pi. Its effect on live IQ has
  not been measured beyond the readiness gate.
- No push alerts: events are logged, not sent anywhere.
- `netradar-web.service` (a separate web app on port 5173, not part of this repository)
  runs from the same `~/netradar/.venv`. A release that changes `requirements*.txt`
  swaps that directory. The running web app keeps working, but after its next restart it
  uses the new environment, so any extra package installed only for it would be gone.
  Give it its own virtualenv before such a release.
- The monitor checks every 30 s and records a snapshot once at least 60 s have passed.
  Network probes take a few seconds, so snapshots are in practice about 66 s apart, well
  within the soak report's 120 s gap tolerance.
- Without `--system`, the journal stays volatile and the watchdog is the OS default.

## Still to verify on the real station

The step-by-step procedure, with expected results and evidence, is in
[FAULT_INJECTION.md](FAULT_INJECTION.md).

These are implemented and tested with fakes, but have no real-device evidence yet. Do
not close #20 before they pass:

1. Unplug the dongle while running: the restart appears within ~10 s plus the backoff,
   no `rtl_sdr` is left over (`pgrep -a rtl_sdr`), and the receiver recovers after
   re-plugging.
2. `kill -9` the pipeline and `kill -9` FastAPI: supervisor and systemd restart
   respectively.
3. `sudo reboot` and a pulled plug: the receiver is live without SSH, and the monitor
   logs the cause.
4. Hardware watchdog actually armed (`systemctl show -p RuntimeWatchdogUSec`).
5. A promoted commit deploys through the readiness gate, and a deliberately bad commit
   on a test channel is rolled back.
6. The 24-hour soak with real RF (#20 acceptance).
