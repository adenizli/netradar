"""Pi auto-update script against temporary git repos, with fake systemctl/curl/pip.

No Raspberry Pi, systemd or network needed: a bare repo stands in for GitHub.
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UPDATER = ROOT / "scripts" / "pi_update.sh"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
}

FAKE_SYSTEMCTL = """#!/bin/bash
echo "$*" >> "$FAKE/systemctl.log"
[ "$1" = "--user" ] && shift
case "$1" in
  is-active) state="$(cat "$FAKE/active")"; echo "$state"; [ "$state" = active ] ;;
  is-enabled) [ "$(cat "$FAKE/enabled")" = yes ] ;;
  restart)
    if [ -f "$PI_REPO/BROKEN" ]; then echo fail > "$FAKE/health"; else echo ok > "$FAKE/health"; fi
    # Receiver-aware fakes: BROKEN takes the API down, NO_IQ only the receiver.
    if [ -f "$PI_REPO/BROKEN" ]; then echo fail > "$FAKE/backend"; else echo ok > "$FAKE/backend"; fi
    if [ -f "$PI_REPO/BROKEN" ] || [ -f "$PI_REPO/NO_IQ" ]; then echo fail > "$FAKE/ready"; else echo ok > "$FAKE/ready"; fi
    git -C "$PI_REPO" rev-parse HEAD > "$FAKE/running"   # the launcher records HEAD at start
    echo active > "$FAKE/active" ;;
esac
"""
# util-linux flock(1) on an inherited fd (macOS has none); same semantics as the real one.
FAKE_FLOCK = f"""#!{sys.executable}
import fcntl, sys
args = sys.argv[1:]
fd = int([a for a in args if a.isdigit()][-1])
try:
    fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if "-n" in args else 0))
except OSError:
    sys.exit(1)
"""
FAKE_CURL = """#!/bin/bash
[ "$(cat "$FAKE/health")" = ok ]
"""
FAKE_PYTHON = """#!/bin/bash
echo "$*" >> "$FAKE/pip.log"
if [ "$1" = -m ] && [ "$2" = venv ]; then
  [ "$(cat "$FAKE/venv_rc" 2>/dev/null || echo 0)" = 0 ] || exit 1
  mkdir -p "$3/bin" && cp "$0" "$3/bin/python" && exit 0
fi
case "$*" in
  *compileall*|*verify_fixtures*|*netradar.pipeline*) exit "$(cat "$FAKE/validate_rc")" ;;
esac
exit "$(cat "$FAKE/pip_rc")"
"""
# Stands in for tools/receiver_ready.py via NETRADAR_READY_COMMAND.
FAKE_READY = """#!/bin/bash
echo "$*" >> "$FAKE/ready.log"
expect=""
while [ $# -gt 0 ]; do
  [ "$1" = --expect-commit ] && expect="$2"
  shift
done
if [ -n "$expect" ] && [ "$expect" != "$(cat "$FAKE/running")" ]; then exit 1; fi
case " $(tail -n 1 "$FAKE/ready.log") " in
  *" --backend-only "*) [ "$(cat "$FAKE/backend")" = ok ] ;;
  *) [ "$(cat "$FAKE/ready")" = ok ] ;;
esac
"""


def _executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class UpdaterFixture(unittest.TestCase):
    """A bare 'GitHub' repo, a teammate clone and a Pi clone with fake systemd tools."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="netradar-update-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {**os.environ, **GIT_ENV, "HOME": str(self.tmp)}
        self.origin = self.tmp / "origin.git"
        self.dev = self.tmp / "dev"      # a teammate pushing to "GitHub"
        self.pi = self.tmp / "pi"        # the Raspberry Pi checkout
        self.fake = self.tmp / "fake"
        self.fake.mkdir()

        self.git(self.tmp, "init", "--quiet", "--bare", "-b", "main", str(self.origin))
        self.git(self.tmp, "clone", "--quiet", str(self.origin), str(self.dev))
        self.git(self.dev, "checkout", "--quiet", "-b", "main")
        (self.dev / "scripts").mkdir()
        shutil.copy2(UPDATER, self.dev / "scripts" / "pi_update.sh")
        self.write(self.dev, ".gitignore", ".venv/\n.netradar-run/\n")
        self.write(self.dev, "netradar/app.py", "VERSION = 1\n")
        self.write(self.dev, "docs/NOTES.md", "notes\n")
        self.write(self.dev, "requirements-dev.txt", "numpy\n")
        # Mandatory validation inputs (the fake Python "runs" them).
        self.write(self.dev, "tools/verify_fixtures.py", "print('OK')\n")
        self.write(self.dev, "fixtures/synthetic_adsb_2msps.cu8", "iq\n")
        self.commit_and_push("initial")
        self.git(self.tmp, "clone", "--quiet", str(self.origin), str(self.pi))
        (self.fake / "running").write_text(self.git(self.pi, "rev-parse", "HEAD") + "\n")

        bin_dir = self.fake / "bin"
        _executable(bin_dir / "systemctl", FAKE_SYSTEMCTL)
        _executable(bin_dir / "curl", FAKE_CURL)
        _executable(bin_dir / "flock", FAKE_FLOCK)
        _executable(self.pi / ".venv" / "bin" / "python", FAKE_PYTHON)
        _executable(bin_dir / "fake_ready", FAKE_READY)
        self.fake_ready = str(bin_dir / "fake_ready")
        self.set_state(active="active", enabled="yes", health="ok", pip_rc="0", validate_rc="0",
                       ready="ok", backend="ok")
        self.env.update({
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE": str(self.fake), "PI_REPO": str(self.pi),
            "NETRADAR_HEALTH_TIMEOUT": "1", "NETRADAR_HEALTH_SETTLE": "0",
            # These cases exercise the original follow-main behaviour, now an explicit opt-in.
            "NETRADAR_UPDATE_BRANCH": "main",
        })

    # helpers
    def git(self, cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, env=self.env, check=True,
            capture_output=True, text=True,
        ).stdout.strip()

    def write(self, repo: Path, rel: str, content: str):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def commit_and_push(self, message: str) -> str:
        self.git(self.dev, "add", "-A")
        self.git(self.dev, "commit", "--quiet", "-m", message)
        self.git(self.dev, "push", "--quiet", "origin", "main")
        return self.git(self.dev, "rev-parse", "HEAD")

    def set_state(self, **values):
        for name, value in values.items():
            (self.fake / name).write_text(value + "\n")

    def run_update(self):
        return subprocess.run(
            ["bash", str(self.pi / "scripts" / "pi_update.sh")],
            cwd=self.pi, env=self.env, capture_output=True, text=True, timeout=60,
        )

    def pi_head(self) -> str:
        return self.git(self.pi, "rev-parse", "HEAD")

    def restarts(self) -> int:
        log = self.fake / "systemctl.log"
        return log.read_text().count("restart") if log.exists() else 0

    def pip_calls(self) -> str:
        log = self.fake / "pip.log"
        return log.read_text() if log.exists() else ""

    def history(self) -> list[dict]:
        path = self.tmp / ".local/state/netradar/deployments.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class PiUpdateTest(UpdaterFixture):
    """Original follow-main behaviour, now an explicit opt-in."""

    def test_no_new_commit_does_nothing(self):
        before = self.pi_head()
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pi_head(), before)
        self.assertEqual(self.restarts(), 0)

    def test_runtime_change_is_pulled_and_service_restarted(self):
        self.write(self.dev, "netradar/app.py", "VERSION = 2\n")
        new = self.commit_and_push("runtime change")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.pi_head(), new)
        self.assertEqual(self.restarts(), 1)
        self.assertIn("Güncelleme tamam", result.stdout)

    def test_docs_only_change_does_not_restart_receiver(self):
        self.write(self.dev, "docs/NOTES.md", "more notes\n")
        new = self.commit_and_push("docs")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pi_head(), new)
        self.assertEqual(self.restarts(), 0)

    def test_local_edits_on_pi_are_never_overwritten(self):
        before = self.pi_head()
        self.write(self.pi, "netradar/app.py", "VERSION = 'local experiment'\n")
        self.write(self.dev, "netradar/app.py", "VERSION = 2\n")
        self.commit_and_push("runtime change")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pi_head(), before)
        self.assertIn("local experiment", (self.pi / "netradar/app.py").read_text())
        self.assertIn("commit edilmemiş", result.stdout)
        self.assertEqual(self.restarts(), 0)

    def test_diverged_pi_branch_is_skipped(self):
        self.write(self.pi, "netradar/app.py", "VERSION = 'pi only'\n")
        self.git(self.pi, "commit", "--quiet", "-am", "pi-only commit")
        before = self.pi_head()
        self.write(self.dev, "netradar/app.py", "VERSION = 2\n")
        self.commit_and_push("runtime change")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pi_head(), before)
        self.assertIn("ayrışmış", result.stdout)

    def test_other_branch_is_skipped(self):
        self.git(self.pi, "checkout", "--quiet", "-b", "experiment")
        before = self.pi_head()
        self.write(self.dev, "netradar/app.py", "VERSION = 2\n")
        self.commit_and_push("runtime change")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pi_head(), before)
        self.assertIn("experiment", result.stdout)

    def test_broken_commit_is_rolled_back_and_not_retried(self):
        old = self.pi_head()
        self.write(self.dev, "BROKEN", "this release crashes\n")
        bad = self.commit_and_push("broken release")
        result = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.pi_head(), old)
        self.assertFalse((self.pi / "BROKEN").exists())
        self.assertEqual((self.pi / ".netradar-run/bad-commit").read_text().strip(), bad)
        self.assertEqual(self.restarts(), 2)  # new version, then the rollback
        self.assertEqual((self.fake / "health").read_text().strip(), "ok")

        again = self.run_update()  # same bad commit: do not try it again
        self.assertEqual(again.returncode, 0, again.stdout)
        self.assertEqual(self.pi_head(), old)
        self.assertEqual(self.restarts(), 2)

        self.git(self.dev, "rm", "--quiet", "BROKEN")
        fixed = self.commit_and_push("fix")
        result = self.run_update()  # a newer commit is tried as usual
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.pi_head(), fixed)
        self.assertFalse((self.pi / ".netradar-run/bad-commit").exists())

    def test_no_rollback_when_system_was_already_unhealthy(self):
        # e.g. no dongle: failing after the update is not proof the commit is bad
        self.set_state(health="fail")
        self.write(self.dev, "BROKEN", "x\n")
        new = self.commit_and_push("release while receiver is down")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.pi_head(), new)
        self.assertIn("geri alınmadı", result.stdout)

    def test_requirements_change_installs_dependencies(self):
        self.write(self.dev, "requirements-dev.txt", "numpy\nscipy\n")
        self.commit_and_push("new dependency")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("-m pip install --quiet -r requirements-dev.txt", self.pip_calls())
        self.assertEqual(self.restarts(), 1)

    def test_failed_dependency_install_rolls_back(self):
        old = self.pi_head()
        self.set_state(pip_rc="1")
        self.write(self.dev, "requirements-dev.txt", "does-not-exist-pkg\n")
        self.commit_and_push("bad dependency")
        result = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.pi_head(), old)

    def test_manually_stopped_service_is_not_started(self):
        self.set_state(active="inactive", enabled="no", health="fail")
        self.write(self.dev, "netradar/app.py", "VERSION = 2\n")
        new = self.commit_and_push("runtime change")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.pi_head(), new)
        self.assertEqual(self.restarts(), 0)


class ProductionPolicyTest(UpdaterFixture):
    """Stable channel, candidate validation and receiver-aware rollback."""

    def setUp(self):
        super().setUp()
        self.env["NETRADAR_READY_COMMAND"] = self.fake_ready

    def promote(self, commit: str):
        self.git(self.dev, "push", "--quiet", "--force", "origin", f"{commit}:refs/heads/stable")

    def use_stable_channel(self):
        self.env.pop("NETRADAR_UPDATE_BRANCH")
        self.promote(self.pi_head())
        self.git(self.pi, "fetch", "--quiet", "origin", "stable")
        self.git(self.pi, "checkout", "--quiet", "-b", "stable", "--track", "origin/stable")

    def test_default_channel_does_not_follow_main(self):
        self.env.pop("NETRADAR_UPDATE_BRANCH")
        before = self.pi_head()
        self.write(self.dev, "netradar/app.py", "VERSION = 2\n")
        self.commit_and_push("experimental main commit")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.pi_head(), before)
        self.assertIn("'stable' kanalını izliyor", result.stdout)
        self.assertIn("--channel stable", result.stdout)
        self.assertEqual(self.restarts(), 0)

    def test_stable_channel_deploys_only_promoted_commits(self):
        self.use_stable_channel()
        self.write(self.dev, "netradar/app.py", "VERSION = 2\n")
        promoted = self.commit_and_push("reviewed")
        self.write(self.dev, "netradar/app.py", "VERSION = 3\n")
        self.commit_and_push("not yet promoted")
        self.promote(promoted)
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.pi_head(), promoted)
        self.assertIn(f"--expect-commit {promoted}", (self.fake / "ready.log").read_text())
        self.assertEqual(self.history()[-1]["result"], "deployed")
        self.assertEqual(self.history()[-1]["channel"], "stable")
        self.assertEqual(self.history()[-1]["to"], promoted)

    def test_auto_update_can_be_disabled(self):
        self.env["NETRADAR_AUTO_UPDATE"] = "0"
        before = self.pi_head()
        self.write(self.dev, "netradar/app.py", "VERSION = 2\n")
        self.commit_and_push("runtime change")
        result = self.run_update()
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        self.assertEqual(self.pi_head(), before)

    def test_failed_validation_never_touches_live_checkout(self):
        before = self.pi_head()
        self.set_state(validate_rc="1")
        self.write(self.dev, "netradar/app.py", "VERSION = (\n")
        bad = self.commit_and_push("does not compile")
        result = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.pi_head(), before)
        self.assertEqual((self.pi / "netradar/app.py").read_text(), "VERSION = 1\n")
        self.assertIn("doğrulamadan geçmedi", result.stdout)
        self.assertEqual(self.restarts(), 0)
        self.assertEqual((self.pi / ".netradar-run/bad-commit").read_text().strip(), bad)
        self.assertEqual(self.history()[-1]["result"], "validation_failed")
        self.assertFalse((self.pi / ".netradar-run/candidate").exists())
        self.assertNotIn("candidate", self.git(self.pi, "worktree", "list"))

    def test_receiver_regression_is_rolled_back_even_though_api_answers(self):
        old = self.pi_head()
        self.write(self.dev, "NO_IQ", "the API is fine but no samples arrive\n")
        bad = self.commit_and_push("receiver regression")
        result = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.pi_head(), old)
        self.assertEqual(self.restarts(), 2)
        self.assertEqual((self.pi / ".netradar-run/bad-commit").read_text().strip(), bad)
        self.assertEqual(self.history()[-1]["result"], "rolled_back")

    def test_receiver_already_down_keeps_new_commit_if_api_works(self):
        self.set_state(ready="fail")  # e.g. dongle unplugged before the update
        self.write(self.dev, "NO_IQ", "x\n")
        new = self.commit_and_push("release while the dongle is out")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.pi_head(), new)
        self.assertIn("geri alınmadı", result.stdout)
        self.assertEqual(self.history()[-1]["result"], "deployed_receiver_not_ready")

    def test_update_that_rewrites_the_updater_itself_completes_safely(self):
        # The running updater must finish its own deployment when a commit replaces it.
        script = self.dev / "scripts" / "pi_update.sh"
        script.write_text("#!/usr/bin/env bash\n" + "#" * 20000 + "\necho CORRUPTED; exit 42\n")
        new = self.commit_and_push("rewrite the updater")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("CORRUPTED", result.stdout)
        self.assertEqual(self.pi_head(), new)
        self.assertIn("Güncelleme tamam", result.stdout)

    def test_rollback_still_works_after_a_docs_only_update_without_restart(self):
        # Docs-only updates move HEAD without restarting, so the running commit lags HEAD.
        self.write(self.dev, "docs/NOTES.md", "newer notes\n")
        docs = self.commit_and_push("docs only")
        self.assertEqual(self.run_update().returncode, 0)
        self.assertEqual(self.pi_head(), docs)
        self.assertEqual(self.restarts(), 0)
        self.write(self.dev, "NO_IQ", "x\n")
        self.commit_and_push("receiver regression")
        result = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.pi_head(), docs)
        self.assertEqual(self.history()[-1]["result"], "rolled_back")

    def venv_marker(self, where: Path) -> str | None:
        marker = where / "MARKER"
        return marker.read_text().strip() if marker.exists() else None

    def test_failed_candidate_dependencies_never_touch_the_live_venv(self):
        (self.pi / ".venv" / "MARKER").write_text("live\n")
        self.set_state(validate_rc="1")
        self.write(self.dev, "requirements-dev.txt", "numpy\nbroken-dependency\n")
        self.commit_and_push("bad dependency")
        result = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.venv_marker(self.pi / ".venv"), "live")
        self.assertFalse((self.pi / ".netradar-run/venv-candidate").exists())
        pip = self.pip_calls()
        self.assertIn(f"-m venv {self.pi}/.netradar-run/venv-candidate", pip)
        self.assertEqual(self.restarts(), 0)

    def test_dependency_update_swaps_environments_and_keeps_previous(self):
        (self.pi / ".venv" / "MARKER").write_text("live\n")
        self.write(self.dev, "requirements-dev.txt", "numpy\nscipy\n")
        new = self.commit_and_push("new dependency")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.pi_head(), new)
        self.assertIsNone(self.venv_marker(self.pi / ".venv"))  # the freshly built candidate env
        self.assertEqual(self.venv_marker(self.pi / ".netradar-run/venv-previous"), "live")

    def test_rollback_restores_previous_environment(self):
        (self.pi / ".venv" / "MARKER").write_text("live\n")
        old = self.pi_head()
        self.write(self.dev, "requirements-dev.txt", "numpy\nscipy\n")
        self.write(self.dev, "NO_IQ", "x\n")
        self.commit_and_push("new dependency breaks the receiver")
        result = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.pi_head(), old)
        self.assertEqual(self.venv_marker(self.pi / ".venv"), "live")
        self.assertIn("Önceki Python ortamı geri yüklendi", result.stdout)

    def test_missing_mandatory_validation_input_fails(self):
        self.git(self.dev, "rm", "--quiet", "fixtures/synthetic_adsb_2msps.cu8")
        before = self.pi_head()
        self.commit_and_push("fixture removed")
        result = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.pi_head(), before)
        self.assertIn("fixture", result.stdout)

    def test_concurrent_update_is_skipped(self):
        import fcntl
        self.write(self.dev, "netradar/app.py", "VERSION = 2\n")
        self.commit_and_push("runtime change")
        (self.pi / ".netradar-run").mkdir(exist_ok=True)
        with open(self.pi / ".netradar-run" / "update.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = self.run_update()
        self.assertEqual(result.returncode, 0)
        self.assertIn("Başka bir güncelleme çalışıyor", result.stdout)
        self.assertEqual(self.restarts(), 0)

    def test_bootstrap_from_revision_without_readiness_tool_verifies_new_commit(self):
        # Production starts from a revision without tools/receiver_ready.py; the new
        # commit must still be judged by the real readiness tool after the restart.
        self.env.pop("NETRADAR_READY_COMMAND")
        self.env["NETRADAR_DIAGNOSTICS_URL"] = "http://127.0.0.1:9/api/diagnostics"  # nothing listens
        self.write(self.dev, "tools/receiver_ready.py", (ROOT / "tools" / "receiver_ready.py").read_text())
        new = self.commit_and_push("introduce readiness tool")
        result = self.run_update()
        # No backend answers in this sandbox, before or after. The pre-update probe used the
        # candidate's own tool (not /healthz), so nothing got worse: the commit is kept and
        # the real tool's reason is recorded.
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.pi_head(), new)
        self.assertEqual(self.history()[-1]["result"], "deployed_receiver_not_ready")
        self.assertIn("unreachable", self.history()[-1]["reason"])

    def interrupted_after_merge(self, *files):
        """Simulate an updater killed right after it fast-forwarded the live checkout."""
        old = self.pi_head()
        for name in files:
            self.write(self.dev, name, "x\n")
        if not files:
            self.write(self.dev, "netradar/app.py", "VERSION = 2\n")
        new = self.commit_and_push("release")
        self.git(self.pi, "fetch", "--quiet", "origin", "main")
        self.git(self.pi, "merge", "--ff-only", "--quiet", new)
        (self.pi / ".netradar-run").mkdir(exist_ok=True)
        (self.pi / ".netradar-run" / "deploy-pending").write_text(f"{old} {new} 0 1 1 0\n")
        return old, new

    def test_interrupted_deployment_is_completed_on_next_run(self):
        _, new = self.interrupted_after_merge()
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("yarıda kesilmiş", result.stdout)
        self.assertEqual(self.pi_head(), new)
        self.assertEqual(self.restarts(), 1)
        self.assertEqual(self.history()[-1]["result"], "deployed_after_interruption")
        self.assertFalse((self.pi / ".netradar-run" / "deploy-pending").exists())

    def test_interrupted_bad_deployment_is_rolled_back_on_next_run(self):
        old, new = self.interrupted_after_merge("NO_IQ")
        result = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.pi_head(), old)
        self.assertEqual((self.pi / ".netradar-run/bad-commit").read_text().strip(), new)
        self.assertEqual(self.history()[-1]["result"], "rolled_back")

    def test_transient_dependency_failure_is_retried_later_not_blacklisted(self):
        self.set_state(venv_rc="1")
        self.write(self.dev, "requirements-dev.txt", "numpy\nscipy\n")
        new = self.commit_and_push("new dependency while PyPI is down")
        first = self.run_update()
        self.assertEqual(first.returncode, 1, first.stdout)
        self.assertIn("geçici", first.stdout)
        self.assertFalse((self.pi / ".netradar-run/bad-commit").exists())
        self.assertEqual(self.history()[-1]["result"], "validation_error")
        second = self.run_update()  # within the retry delay: no new attempt
        self.assertEqual((second.returncode, second.stdout), (0, ""))
        self.set_state(venv_rc="0")
        self.env["NETRADAR_RETRY_SECONDS"] = "0"
        retry = self.pi / ".netradar-run" / "retry-after"
        retry.write_text(f"{new} 0\n")  # the delay has passed
        third = self.run_update()
        self.assertEqual(third.returncode, 0, third.stdout + third.stderr)
        self.assertEqual(self.pi_head(), new)
        self.assertFalse(retry.exists())

    def test_broken_api_is_rolled_back_even_if_receiver_was_down(self):
        old = self.pi_head()
        self.set_state(ready="fail")
        self.write(self.dev, "BROKEN", "x\n")
        self.commit_and_push("API crashes")
        result = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.pi_head(), old)
        self.assertIn("API", result.stdout)


class ChannelSwitchTest(UpdaterFixture):
    """pi_install_service.sh --channel never changes files under the running service."""

    def setUp(self):
        super().setUp()
        self.env.pop("NETRADAR_UPDATE_BRANCH")
        self.env["NETRADAR_READY_COMMAND"] = self.fake_ready
        _executable(self.fake / "bin" / "uname", "#!/bin/sh\necho Linux\n")
        installer = self.pi / "scripts" / "pi_install_service.sh"
        shutil.copy2(ROOT / "scripts" / "pi_install_service.sh", installer)  # untracked on purpose
        self.installer = installer

    def channel(self, name):
        return subprocess.run(["bash", str(self.installer), "--channel", name], cwd=self.pi,
                              env=self.env, capture_output=True, text=True, timeout=30)

    def env_file(self) -> str:
        path = self.tmp / ".config" / "netradar.env"
        return path.read_text() if path.exists() else ""

    def test_missing_channel_is_refused(self):
        result = self.channel("stable")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("promote_stable.sh", result.stderr)
        self.assertEqual(self.git(self.pi, "symbolic-ref", "--short", "HEAD"), "main")

    def test_channel_behind_running_commit_is_refused(self):
        initial = self.pi_head()
        self.write(self.dev, "netradar/app.py", "VERSION = 2\n")
        self.commit_and_push("newer")
        self.git(self.pi, "pull", "--quiet", "--ff-only")
        self.git(self.dev, "push", "--quiet", "origin", f"{initial}:refs/heads/stable")
        result = self.channel("stable")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("geri alırdı", result.stderr)
        self.assertEqual(self.git(self.pi, "symbolic-ref", "--short", "HEAD"), "main")

    def test_switch_to_stable_keeps_files_and_then_follows_promotions(self):
        running = self.pi_head()
        self.git(self.dev, "push", "--quiet", "origin", f"{running}:refs/heads/stable")
        self.write(self.dev, "netradar/app.py", "VERSION = 2\n")
        promoted = self.commit_and_push("reviewed")
        self.git(self.dev, "push", "--quiet", "origin", f"{promoted}:refs/heads/stable")
        result = self.channel("stable")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.pi, "symbolic-ref", "--short", "HEAD"), "stable")
        self.assertEqual(self.pi_head(), running)  # nothing deployed by the switch itself
        self.assertEqual((self.pi / "netradar/app.py").read_text(), "VERSION = 1\n")
        self.assertNotIn("NETRADAR_UPDATE_BRANCH", self.env_file())
        update = self.run_update()
        self.assertEqual(update.returncode, 0, update.stdout + update.stderr)
        self.assertEqual(self.pi_head(), promoted)

    def test_switch_to_main_is_an_explicit_opt_in(self):
        self.git(self.dev, "push", "--quiet", "origin", "main:refs/heads/main")
        (self.tmp / ".config").mkdir()
        (self.tmp / ".config" / "netradar.env").write_text("NETRADAR_GAIN_DB=33.8\nNETRADAR_UPDATE_BRANCH=old\n")
        result = self.channel("main")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.env_file(), "NETRADAR_GAIN_DB=33.8\nNETRADAR_UPDATE_BRANCH=main\n")


class UserOnlyInstallTest(UpdaterFixture):
    """--user-only installs everything that needs no sudo, including a user-level monitor."""

    def test_user_only_install_never_calls_sudo(self):
        bin_dir = self.fake / "bin"
        _executable(bin_dir / "uname", "#!/bin/sh\necho Linux\n")
        _executable(bin_dir / "loginctl", "#!/bin/sh\necho yes\n")
        _executable(bin_dir / "sudo", '#!/bin/sh\necho "$*" >> "$FAKE/sudo.log"\nexit 1\n')
        installer = self.pi / "scripts" / "pi_install_service.sh"
        shutil.copy2(ROOT / "scripts" / "pi_install_service.sh", installer)
        units = self.pi / "deploy" / "systemd"
        shutil.copytree(ROOT / "deploy" / "systemd", units)
        result = subprocess.run(["bash", str(installer), "--user-only"], cwd=self.pi, env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.fake / "sudo.log").exists())
        user_units = self.tmp / ".config" / "systemd" / "user"
        monitor = (user_units / "netradar-monitor.service").read_text()
        self.assertIn(f'"{self.pi}/tools/station_monitor.py" --log-dir "{self.tmp}/netradar-logs"', monitor)
        self.assertNotIn("@", monitor.split("[Service]")[1])
        for unit in ("netradar.service", "netradar-update.service", "netradar-update.timer"):
            self.assertNotIn("@ROOT@", (user_units / unit).read_text())
        calls = (self.fake / "systemctl.log").read_text()
        self.assertIn("--user enable netradar-monitor.service", calls)
        self.assertIn("--system", result.stderr + result.stdout)


class PromoteStableTest(UpdaterFixture):
    """scripts/promote_stable.sh moves stable forward only, after tests, for main commits."""

    def setUp(self):
        super().setUp()
        shutil.copy2(ROOT / "scripts" / "promote_stable.sh", self.dev / "scripts" / "promote_stable.sh")
        self.write(self.dev, "tests/__init__.py", "")
        self.write(self.dev, "tests/test_ok.py", "import unittest\nclass T(unittest.TestCase):\n"
                   "    def test_ok(self):\n        self.assertTrue(True)\n")
        self.write(self.dev, "tools/verify_fixtures.py", "print('OK')\n")
        self.base = self.commit_and_push("add tests")
        venv = self.dev / ".venv" / "bin"
        venv.mkdir(parents=True)
        (venv / "python").symlink_to(sys.executable)
        self.env["NETRADAR_PROMOTE_REMOTE"] = "origin"

    def promote(self, commit, *extra):
        return subprocess.run(["bash", "scripts/promote_stable.sh", commit, *extra], cwd=self.dev,
                              env=self.env, capture_output=True, text=True, timeout=60, input="")

    def stable(self):
        return self.git(self.dev, "ls-remote", "origin", "refs/heads/stable").split("\t")[0]

    def test_promotes_tested_main_commit_with_confirmation(self):
        result = self.promote(self.base)  # no "e" on stdin: refused
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.stable(), "")
        result = self.promote(self.base, "--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.stable(), self.base)

    def test_refuses_commit_not_on_main_or_rewinding_stable(self):
        self.git(self.dev, "checkout", "--quiet", "-b", "feature")
        self.write(self.dev, "netradar/app.py", "VERSION = 99\n")
        self.git(self.dev, "commit", "--quiet", "-am", "unreviewed")
        feature = self.git(self.dev, "rev-parse", "HEAD")
        result = self.promote(feature, "--yes")
        self.assertIn("main üzerinde değil", result.stderr)
        self.git(self.dev, "checkout", "--quiet", "main")
        self.assertEqual(self.promote(self.base, "--yes").returncode, 0)
        older = self.git(self.dev, "rev-parse", "HEAD~1")
        result = self.promote(older, "--yes")
        self.assertIn("geri sarılmaz", result.stderr)
        self.assertEqual(self.stable(), self.base)

    def test_failing_tests_block_promotion(self):
        self.write(self.dev, "tests/test_ok.py", "import unittest\nclass T(unittest.TestCase):\n"
                   "    def test_bad(self):\n        self.fail('regression')\n")
        broken = self.commit_and_push("regression")
        result = self.promote(broken, "--yes")
        self.assertIn("Testler başarısız", result.stderr)
        self.assertEqual(self.stable(), "")


class DeployFilesTest(unittest.TestCase):
    def test_scripts_parse(self):
        for script in ("scripts/pi_update.sh", "scripts/pi_install_service.sh", "scripts/promote_stable.sh"):
            subprocess.run(["bash", "-n", script], cwd=ROOT, check=True)

    def test_units_point_at_repo_scripts(self):
        units = ROOT / "deploy" / "systemd"
        service = (units / "netradar.service").read_text()
        update = (units / "netradar-update.service").read_text()
        timer = (units / "netradar-update.timer").read_text()
        self.assertIn('ExecStart=/bin/bash "@ROOT@/start.sh" --service', service)
        self.assertIn("Restart=always", service)
        self.assertIn('ExecStart=/bin/bash "@ROOT@/scripts/pi_update.sh"', update)
        self.assertIn("OnUnitActiveSec=", timer)

    @unittest.skipIf(os.uname().sysname == "Linux", "would start the real receiver")
    def test_service_mode_is_a_known_launcher_argument(self):
        result = subprocess.run(
            ["bash", "start.sh", "--service"], cwd=ROOT, capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Linux", result.stderr)
        self.assertNotIn("Bilinmeyen argüman", result.stderr)


if __name__ == "__main__":
    unittest.main()
