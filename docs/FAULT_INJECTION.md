# Fault-injection checklist (issue #20)

Run these on the production station only as a deliberate session, during a soak
(`bash scripts/soak.sh start`). **Declare every fault first** with
`bash scripts/soak.sh fault "<label>"` and perform it within a minute. The soak report
treats a restart or downtime within 10 minutes after a declared fault as explained.
Anything else counts against the soak.

Before you start:

- [ ] `bash scripts/soak.sh status` shows the running soak and the pinned commit.
- [ ] `python3 tools/receiver_ready.py --timeout 60 --settle 20` exits 0.
- [ ] `pgrep -a rtl_sdr` shows exactly one process.
- [ ] Note the time, `supervisor.restarts_total` and the capture ID from
  `curl -s 127.0.0.1:8000/api/diagnostics`.

Do one fault at a time and wait for full recovery (readiness exit 0) before the next.

| # | Fault | How | Expected | Evidence to record |
| --- | --- | --- | --- | --- |
| 1 | Dongle unplugged | `soak.sh fault "unplug dongle"`, pull the RTL-SDR, wait 60 s, re-insert | Within ~10 s the pipeline exits (stall timeout or rtl_sdr error). The supervisor enters `backoff`. After re-insertion the receiver is live within the current backoff delay (≤ 5 min). No `rtl_sdr` survives the unplug. | `receiver-restarts.jsonl` lines, `supervisor` states, `journalctl --user-unit netradar.service`, kernel USB messages (`journalctl -k`), recovery time |
| 2 | Pipeline crash | `soak.sh fault "kill pipeline"`, then `pkill -9 -f 'netradar.pipeline --rtl-sdr'` | The supervisor restarts it after 5 s. FastAPI stays up. A new capture ID appears. | restart line (exit 137), capture change, readiness |
| 3 | Backend crash | `soak.sh fault "kill backend"`, then `pkill -9 -f 'uvicorn netradar.backend'` | The launcher exits, and systemd restarts the unit after 15 s. A new capture appears. | `systemctl --user show -p NRestarts netradar.service`, journal, recovery time |
| 4 | Service restart | `soak.sh fault "service restart"`, then `systemctl --user restart netradar.service` | Graceful drain (no undelivered events), back within ~10 s | journal lines "RTL-SDR: … dropped=0", "Aircraft HTTP: …" |
| 5 | Network loss | `soak.sh fault "network down"`, then disconnect the station's uplink (not university infrastructure) | The receiver keeps acquiring. The monitor logs the outage. No restart. | `olaylar.log`, unchanged capture ID |
| 6 | Reboot | `soak.sh fault "reboot"`, then `sudo reboot` | The receiver is live after boot without SSH. The monitor logs a clean reboot with its initiator. | `olaylar.log`, `boot_id` change in the metrics snapshots, recovery time |
| 7 | Power loss | `soak.sh fault "power cut"`, then pull the power supply, wait 1 min, restore | Boots by itself. The monitor logs an unclean stop and the downtime. Timestamps may be wrong until NTP sync. | `olaylar.log`, `rapor.md`, filesystem state (`fsck.repair=yes`) |

Faults 6 and 7 need physical or sudo access, and the reboot and power-cut checks are only
meaningful after `bash scripts/pi_install_service.sh --system` (persistent journal,
watchdog drop-in, system monitor). Without it the journal is volatile and the user-level
monitor starts only after the user manager comes up.

Not covered here: a hung kernel. The watchdog is armed by `--system`
(`RuntimeWatchdogSec=14s`); check it with `systemctl show -p RuntimeWatchdogUSec`.
Triggering it deliberately (for example with a sysrq crash) is out of scope for the
production station.

After the session:

- [ ] `bash scripts/soak.sh report --station-lat <lat> --station-lon <lon>`: the
  `fault_recovery` gate lists each fault with its recovery time.
- [ ] Attach `report.md` and the evidence above to issue #20.
