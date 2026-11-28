"""Checks for one-command launcher (no SDR or SSH needed)."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]

# util-linux flock(1) on an inherited fd: the lock belongs to the shared open file
# description, so it outlives this helper exactly like the real command (macOS lacks it).
FAKE_FLOCK = f"""#!{sys.executable}
import fcntl, sys
args = sys.argv[1:]
fd = int([a for a in args if a.isdigit()][-1])
try:
    fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if "-n" in args else 0))
except OSError:
    sys.exit(1)
"""

# Stand-ins for uvicorn and the SDR pipeline. Each records its PID and whether it
# inherited the launcher's lock descriptor (fd 9).
FAKE_VENV_PYTHON = f"""#!{sys.executable}
from pathlib import Path
import os, signal, sys, time
root = Path(os.environ["NETRADAR_TEST_DIR"])
if sys.argv[1] == "-c":
    sys.exit(0)
role = "api" if sys.argv[2] == "uvicorn" else "producer"
try:
    os.fstat(9)
    (root / f"{{role}}-inherited-lock").touch()
except OSError:
    pass
(root / f"{{role}}.pid").write_text(str(os.getpid()))
def stop(*_args):
    if role == "api":
        (root / "api-active").unlink(missing_ok=True)
    sys.exit(0 if role == "api" else 130)
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
if role == "api":
    (root / "api-active").touch()
while True:
    time.sleep(.05)
"""


class ReceiverLockTest(unittest.TestCase):
    """Receiver ownership is an flock on .netradar-run/launcher.lock, not a PID file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        shutil.copy(ROOT / "start.sh", self.root)
        for name, body in (("uname", "#!/bin/sh\necho Linux\n"), ("rtl_sdr", "#!/bin/sh\nexit 0\n"),
                           ("curl", '#!/bin/sh\ntest -f "$NETRADAR_TEST_DIR/api-active"\n'),
                           ("setsid", f"#!{sys.executable}\nimport os, sys\nos.setsid()\n"
                                      "os.execvp(sys.argv[1], sys.argv[1:])\n"),
                           ("flock", FAKE_FLOCK)):
            self.executable(f"bin/{name}", body)
        self.executable(".venv/bin/python", FAKE_VENV_PYTHON)
        self.env = {**os.environ, "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
                    "NETRADAR_TEST_DIR": str(self.root), "NETRADAR_STATE_DIR": str(self.root / "state"),
                    "NETRADAR_RESTART_BASE_SECONDS": "1"}
        self.processes = []
        self.addCleanup(self.stop_all)

    def executable(self, path, body):
        full = self.root / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(body)
        full.chmod(0o700)

    def spawn(self, args, **kwargs):
        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kwargs)
        self.processes.append(process)
        return process

    def launcher(self, mode="--service", session="0123456789abcdef" * 2):
        return self.spawn(["bash", "start.sh", mode], cwd=self.root,
                          env={**self.env, "NETRADAR_SESSION_ID": session})

    def stop_all(self):
        for name in ("api.pid", "producer.pid"):
            path = self.root / name
            if path.exists():
                try:
                    os.kill(int(path.read_text()), signal.SIGKILL)
                except (ProcessLookupError, ValueError):
                    pass
        for process in self.processes:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)

    def wait_for(self, predicate, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(.05)
        return predicate()

    def running(self):
        return self.wait_for(lambda: (self.root / "producer.pid").exists())

    def lock_is_free(self):
        import fcntl
        with open(self.root / ".netradar-run" / "launcher.lock", "a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return False
            fcntl.flock(handle, fcntl.LOCK_UN)
            return True

    def legacy_state(self, pid):
        state = self.root / ".netradar-run" / "pi"
        state.mkdir(parents=True)
        (state / "pid").write_text(f"{pid}\n")
        (state / "session").write_text("a7f7ae13bd688e4d77865f12e463faba\n")
        return state

    def stop(self, launcher):
        launcher.send_signal(signal.SIGTERM)
        return launcher.communicate(timeout=10)

    def test_pid_reused_by_unrelated_process_does_not_block_and_is_not_signalled(self):
        unrelated = self.spawn(["sleep", "60"])  # e.g. another web app that got the old PID
        self.legacy_state(unrelated.pid)
        launcher = self.launcher()
        self.assertTrue(self.running())
        self.assertIsNone(unrelated.poll())
        stale = list((self.root / ".netradar-run").glob("pi.stale.*"))
        self.assertEqual(len(stale), 1)
        self.assertEqual((stale[0] / "pid").read_text().strip(), str(unrelated.pid))
        self.assertEqual((self.root / ".netradar-run/pi/pid").read_text().strip(), str(launcher.pid))
        self.stop(launcher)
        self.assertIsNone(unrelated.poll())

    def test_stale_metadata_from_dead_launcher_is_set_aside(self):
        self.legacy_state(2 ** 22 - 7)  # almost certainly unused
        launcher = self.launcher()
        self.assertTrue(self.running())
        self.stop(launcher)
        self.assertEqual(len(list((self.root / ".netradar-run").glob("pi.stale.*"))), 1)

    def test_only_five_stale_records_are_kept(self):
        runtime = self.root / ".netradar-run"
        for epoch in range(1_700_000_000, 1_700_000_007):
            (runtime / f"pi.stale.{epoch}").mkdir(parents=True)
        self.legacy_state(2 ** 22 - 7)
        launcher = self.launcher()
        self.assertTrue(self.running())
        self.stop(launcher)
        kept = sorted(path.name for path in runtime.glob("pi.stale.*"))
        self.assertEqual(len(kept), 5)
        self.assertNotIn("pi.stale.1700000000", kept)

    def test_concurrent_launchers_have_exactly_one_owner(self):
        first, second = self.launcher(), self.launcher()
        self.assertTrue(self.running())
        losers = [p for p in (first, second) if self.wait_for(lambda p=p: p.poll() is not None, 5)]
        self.assertEqual(len(losers), 1)
        _, stderr = losers[0].communicate()
        self.assertIn("zaten çalışıyor", stderr)
        winner = second if losers[0] is first else first
        self.assertIsNone(winner.poll())
        self.stop(winner)

    def test_normal_shutdown_releases_lock_and_metadata(self):
        launcher = self.launcher()
        self.assertTrue(self.running())
        self.assertFalse(self.lock_is_free())
        self.stop(launcher)
        self.assertEqual(launcher.returncode, 143)
        self.assertTrue(self.lock_is_free())
        self.assertFalse((self.root / ".netradar-run/pi").exists())
        self.assertTrue((self.root / ".netradar-run/launcher.lock").exists())  # never unlinked
        (self.root / "producer.pid").unlink()
        again = self.launcher()
        self.assertTrue(self.running())
        self.stop(again)

    def test_children_do_not_inherit_the_lock(self):
        launcher = self.launcher()
        self.assertTrue(self.running())
        self.assertTrue(self.wait_for(lambda: (self.root / "api.pid").exists()))
        self.assertFalse((self.root / "api-inherited-lock").exists())
        self.assertFalse((self.root / "producer-inherited-lock").exists())
        self.stop(launcher)

    def test_killed_launcher_releases_lock_and_orphans_are_detected(self):
        launcher = self.launcher()
        self.assertTrue(self.running())
        launcher.kill()  # SIGKILL: no cleanup runs; children are orphaned (no systemd here)
        launcher.wait(timeout=5)  # orphans still hold its output pipes, so do not read them
        # Released by the kernel once short-lived helpers (curl, ps) are gone, never held by orphans.
        self.assertTrue(self.wait_for(self.lock_is_free, timeout=3))
        # The orphaned backend still answers on :8000, so a new launcher refuses to start a second one.
        refused = self.launcher()
        _, stderr = refused.communicate(timeout=10)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("8000", stderr)
        for name in ("api.pid", "producer.pid"):
            os.kill(int((self.root / name).read_text()), signal.SIGKILL)
            (self.root / name).unlink()
        (self.root / "api-active").unlink(missing_ok=True)
        recovered = self.launcher()
        self.assertTrue(self.running())
        self.stop(recovered)

    def test_live_legacy_launcher_is_respected(self):
        legacy = self.spawn(["bash", "-c", 'exec -a "start.sh --service" sleep 60'])
        self.assertTrue(self.wait_for(lambda: "start.sh --service" in subprocess.run(
            ["ps", "-p", str(legacy.pid), "-o", "args="], capture_output=True, text=True).stdout))
        self.legacy_state(legacy.pid)
        launcher = self.launcher()
        _, stderr = launcher.communicate(timeout=10)
        self.assertNotEqual(launcher.returncode, 0)
        self.assertIn("Kilit öncesi", stderr)
        self.assertIsNone(legacy.poll())
        self.assertTrue((self.root / ".netradar-run/pi/pid").exists())  # legacy metadata untouched

    def test_busy_dongle_is_not_shared(self):
        # Linux `pgrep -x rtl_sdr` matches the executable name; macOS cannot run a renamed
        # system binary, so the dongle holder is reported through a fake pgrep here.
        busy = self.root / "rtl_sdr_busy"
        self.executable("bin/pgrep", '#!/bin/sh\n[ "$1" = -x ] && [ "$2" = rtl_sdr ] && '
                                     '[ -f "$NETRADAR_TEST_DIR/rtl_sdr_busy" ] && '
                                     '{ cat "$NETRADAR_TEST_DIR/rtl_sdr_busy"; exit 0; }\nexit 1\n')
        busy.write_text("4242\n")
        pi = self.launcher(mode="--pi")
        _, stderr = pi.communicate(timeout=10)
        self.assertNotEqual(pi.returncode, 0)
        self.assertIn("RTL-SDR meşgul", stderr)
        self.assertFalse((self.root / "producer.pid").exists())
        service = self.launcher()
        status = self.root / ".netradar-run" / "supervisor.json"
        self.assertTrue(self.wait_for(lambda: status.exists() and json.loads(status.read_text())["state"] == "backoff"))
        self.assertEqual(json.loads(status.read_text())["last_exit_code"], 75)
        self.assertFalse((self.root / "producer.pid").exists())
        busy.unlink()
        self.assertTrue(self.running())  # the supervisor starts it once the dongle is free
        self.stop(service)


class LauncherTest(unittest.TestCase):
    def test_bash_syntax(self):
        subprocess.run(["bash", "-n", "start.sh"], cwd=ROOT, check=True)

    def test_help(self):
        output = subprocess.check_output(
            ["bash", "start.sh", "--help"], cwd=ROOT, text=True
        )
        self.assertIn("./start.sh", output)
        self.assertNotIn("--demo", output)

    def test_demo_flag_is_rejected(self):
        result = subprocess.run(
            ["bash", "start.sh", "--demo"], cwd=ROOT, capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Bilinmeyen argüman", result.stderr)

    def test_missing_session_stop_is_harmless(self):
        subprocess.run(
            ["bash", "start.sh", "--stop-pi", "00000000000000000000000000000000"],
            cwd=ROOT, check=True,
        )

    def test_supervisor_backoff_is_bounded_and_resets_after_a_healthy_run(self):
        script = (ROOT / "start.sh").read_text()
        start = script.index("schedule_restart() {")
        body = script[start:script.index("\n}\n", start) + 3]
        runs = "1 1 1 1 1 1 1 1 400 1"  # the 9th run lasted longer than HEALTHY_RUN
        program = body + f"""
record_restart() {{ :; }}
write_supervisor_status() {{ :; }}
info() {{ :; }}
RESTART_BASE=5 RESTART_MAX=300 HEALTHY_RUN=300 RESTARTS=0 CONSECUTIVE=0
for LAST_RUN in {runs}; do schedule_restart; printf '%s ' "$RESTART_IN"; done
echo "$RESTARTS"
"""
        result = subprocess.run(["bash", "-c", program], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.split(), ["5", "10", "20", "40", "80", "160", "300", "300", "5", "10", "10"])

    def test_pi_launcher_stops_children_in_order_and_service_supervises_the_producer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copy(ROOT / "start.sh", root)
            (root / "bin").mkdir()
            (root / ".venv/bin").mkdir(parents=True)

            def executable(path, contents):
                full_path = root / path
                full_path.write_text(contents)
                full_path.chmod(0o700)

            executable("bin/uname", "#!/bin/sh\necho Linux\n")
            executable("bin/rtl_sdr", "#!/bin/sh\nexit 0\n")
            executable("bin/curl", '#!/bin/sh\ntest -f "$NETRADAR_TEST_DIR/api-active"\n')
            executable("bin/setsid", f"#!{sys.executable}\nimport os, sys\nos.setsid()\nos.execvp(sys.argv[1], sys.argv[1:])\n")
            executable("bin/flock", FAKE_FLOCK)
            executable(".venv/bin/python", f"#!{sys.executable}\n" + r'''
from pathlib import Path
import os
import signal
import sys
import time

root = Path(os.environ["NETRADAR_TEST_DIR"])
api = root / "api-active"
if sys.argv[1] == "-c":
    sys.exit(0)

if sys.argv[2] == "uvicorn":
    def terminate(*_args):
        api.unlink()
        sys.exit(0)
    signal.signal(signal.SIGTERM, terminate)
    api.touch()
else:
    def drain(*_args):
        time.sleep(1.3)
        (root / "delivery-result").write_text("drained" if api.exists() else "backend stopped")
        sys.exit(130)
    signal.signal(signal.SIGINT, drain)
    (root / "producer-active").write_text(str(os.getpid()))

while True:
    time.sleep(.1)
''')
            session = "0123456789abcdef" * 2
            state_dir = root / "state"
            env = {**os.environ, "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
                   "NETRADAR_TEST_DIR": directory, "NETRADAR_SESSION_ID": session,
                   "NETRADAR_STATE_DIR": str(state_dir), "NETRADAR_RESTART_BASE_SECONDS": "1"}
            for mode in ("--pi", "--service"):
                with self.subTest(mode=mode):
                    producer = root / "producer-active"
                    producer.unlink(missing_ok=True)
                    launcher = subprocess.Popen(["bash", "start.sh", mode], cwd=root, env=env,
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    try:
                        deadline = time.monotonic() + 5
                        while (not producer.exists() and launcher.poll() is None
                               and time.monotonic() < deadline):
                            time.sleep(.02)
                        self.assertTrue(producer.exists())
                        if mode == "--pi":
                            subprocess.run(["bash", "start.sh", "--stop-pi", session], cwd=root,
                                           env=env, check=True, timeout=8)
                            launcher.communicate(timeout=3)
                            self.assertEqual((root / "delivery-result").read_text(), "drained")
                        else:
                            # The supervisor restarts a crashed producer while FastAPI stays up.
                            status_file = root / ".netradar-run" / "supervisor.json"
                            first = int(producer.read_text())
                            self.assertEqual(json.loads(status_file.read_text())["state"], "running")
                            os.kill(first, signal.SIGKILL)
                            deadline = time.monotonic() + 8
                            while time.monotonic() < deadline:
                                restarted = producer.read_text() if producer.exists() else ""
                                if restarted and int(restarted) != first:
                                    break
                                time.sleep(.05)
                            self.assertNotEqual(int(producer.read_text()), first)
                            self.assertIsNone(launcher.poll())
                            self.assertTrue((root / "api-active").exists())
                            status = json.loads(status_file.read_text())
                            self.assertEqual((status["mode"], status["state"]), ("service", "running"))
                            self.assertEqual((status["restarts_total"], status["consecutive_failures"]), (1, 1))
                            self.assertEqual(status["last_exit_code"], 137)
                            ledger = (state_dir / "receiver-restarts.jsonl").read_text().splitlines()
                            self.assertEqual(len(ledger), 1)
                            self.assertEqual(json.loads(ledger[0])["exit_code"], 137)
                            self.assertEqual(json.loads(ledger[0])["restart_delay_seconds"], 1)
                            launcher.send_signal(signal.SIGTERM)
                            stdout, _ = launcher.communicate(timeout=8)
                            self.assertEqual(launcher.returncode, 143)
                            self.assertIn("1 s sonra yeniden başlatılacak", stdout)
                            self.assertEqual((root / "delivery-result").read_text(), "drained")
                            self.assertEqual(json.loads(status_file.read_text())["state"], "stopping")
                        self.assertFalse((root / "api-active").exists())
                    finally:
                        if launcher.poll() is None:
                            launcher.terminate()
                        launcher.communicate(timeout=24)
