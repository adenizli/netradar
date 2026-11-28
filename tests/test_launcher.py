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
