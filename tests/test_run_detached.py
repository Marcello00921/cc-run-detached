# -*- coding: utf-8 -*-
"""Tests for run_detached. Short canaries (each under ~20 s). Run: python -m unittest"""
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import run_detached as rd  # noqa: E402

PY = sys.executable
SCRIPT = str(ROOT / "run_detached.py")


def kill_tree(pid: int) -> None:
    """How a process tree is killed: `taskkill /T /F` on Windows, a process-group kill on POSIX."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30)
    else:
        try:
            os.killpg(os.getpgid(pid), 9)
        except Exception:
            pass


class RunDetachedTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="run_detached_test_")
        self._old = {k: os.environ.get(k) for k in ("RUN_DETACHED_HOME", rd._NO_DETACH_ENV)}
        os.environ["RUN_DETACHED_HOME"] = self.home
        os.environ.pop(rd._NO_DETACH_ENV, None)
        # A cleanup, not tearDown: tearDown runs before the cleanups, so it deleted the status files that
        # each test's `rd.stop` cleanup needs, and an endless job kept writing after the suite ended.
        self.addCleanup(self._remove_home)

    def _remove_home(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.home, ignore_errors=True)

    def test_launch_returns_while_command_runs(self):
        # State, not wall-clock: a loaded machine can take seconds just to start Python.
        self.assertEqual(rd.launch("bg", [PY, "-c", "import time; time.sleep(60)"], quiet=True), rd.RC_FINISHED)
        st = rd.status("bg")
        self.assertEqual(st["state"], "running", "--launch blocked until the command ended")
        if os.name == "nt":
            kill_tree(st["child_pid"])
        else:
            os.kill(st["child_pid"], 9)
        self.assertEqual(rd.wait("bg", 30, quiet=True), rd.RC_FAILED)

    def test_finished_rc0(self):
        self.assertEqual(rd.launch("ok", [PY, "-c", "import time; time.sleep(1)"], quiet=True), rd.RC_FINISHED)
        self.assertEqual(rd.wait("ok", 30, quiet=True), rd.RC_FINISHED)
        st = rd.status("ok")
        self.assertEqual((st["state"], st["rc"]), ("finished", 0))

    def test_env_prefix_runs_without_env_on_path(self):
        """`env [-u NAME] NAME=value cmd` must run even when no `env` executable is on PATH (Windows outside
        Git Bash: PowerShell, cmd, Task Scheduler). Before 0.1.2 the watcher failed with WinError 2."""
        code = "import os, sys; sys.exit(0 if os.environ.get('FOO') == 'a=b' and 'DROPME' not in os.environ else 5)"
        old_path, old_drop = os.environ.get("PATH", ""), os.environ.get("DROPME")
        os.environ["PATH"] = os.path.dirname(PY)  # no Git Bash usr/bin, no coreutils
        os.environ["DROPME"] = "1"
        try:
            rd.launch("envpfx", ["env", "-u", "DROPME", "FOO=a=b", PY, "-c", code], quiet=True)
            self.assertEqual(rd.wait("envpfx", 30, quiet=True), rd.RC_FINISHED, rd.status("envpfx"))
        finally:
            os.environ["PATH"] = old_path
            if old_drop is None:
                os.environ.pop("DROPME", None)
            else:
                os.environ["DROPME"] = old_drop

    def test_env_prefix_translation(self):
        self.assertEqual(rd.strip_env_prefix(["env", "-u", "X", "K=a=b", "python", "Z=1"], {"X": "1", "P": "2"}),
                         (["python", "Z=1"], {"P": "2", "K": "a=b"}))
        self.assertEqual(rd.strip_env_prefix(["python", "K=1"], {}), (["python", "K=1"], {}))
        # options this translator does not know (-i, --) are left to the real env, unchanged
        self.assertEqual(rd.strip_env_prefix(["env", "-i", "python"], {"P": "2"}), (["env", "-i", "python"], {"P": "2"}))
        self.assertEqual(rd.strip_env_prefix(["env", "K=1"], {}), (["env", "K=1"], {}))

    def test_failed_rc3_and_log(self):
        rd.launch("rc3", [PY, "-c", "import sys; print('exiting with 3'); sys.exit(3)"], quiet=True)
        self.assertEqual(rd.wait("rc3", 30, quiet=True), rd.RC_FAILED)
        st = rd.status("rc3")
        self.assertEqual((st["state"], st["rc"]), ("failed", 3))
        self.assertIn("exiting with 3", pathlib.Path(st["log"]).read_text(encoding="utf-8"))

    def test_wait_timeout_returns_running(self):
        rd.launch("slow", [PY, "-c", "import time; time.sleep(8)"], quiet=True)
        t0 = time.time()
        self.assertEqual(rd.wait("slow", 1, quiet=True), rd.RC_RUNNING)
        self.assertLess(time.time() - t0, 5, "--timeout is not hard")
        self.assertEqual(rd.wait("slow", 30, quiet=True), rd.RC_FINISHED)

    def test_slow_watcher_is_not_reported_as_failed(self):
        """The watcher records its pid 15 s after --launch (a starved machine). --launch must
        report it as launched, and the command must run to completion. With the old fixed
        10 s window (RUN_DETACHED_CONFIRM_S=10) this test fails."""
        os.environ[rd._WATCHER_DELAY_ENV] = "15"
        try:
            rc = rd.launch("slowstart", [PY, "-c", "print('slow ok')"], quiet=True)
        finally:
            os.environ.pop(rd._WATCHER_DELAY_ENV, None)
        self.assertEqual(rc, rd.RC_FINISHED, "a watcher that is slow to start was reported as failed")
        self.assertEqual(rd.wait("slowstart", 60, quiet=True), rd.RC_FINISHED)

    def test_unknown_and_invalid_names(self):
        self.assertEqual(rd.wait("does_not_exist", 1, quiet=True), rd.RC_USAGE)
        with self.assertRaises(SystemExit):
            rd.launch("../escape", [PY, "-c", "pass"], quiet=True)

    def test_cli_status_and_list(self):
        r = subprocess.run([PY, SCRIPT, "--launch", "cli", "--", PY, "-c", "print('hi')"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = subprocess.run([PY, SCRIPT, "--wait", "cli", "--timeout", "30"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("FINISHED", r.stdout)
        r = subprocess.run([PY, SCRIPT, "--list"], capture_output=True, text=True, timeout=60)
        self.assertIn("cli", r.stdout)

    def _survives_tree_kill(self, name: str) -> bool:
        """A launcher (the role of the agent's background shell) calls --launch and stays alive;
        we kill its whole process tree. Returns whether the command still ran to completion."""
        marker = pathlib.Path(self.home) / (name + "_marker.txt")
        cmd = [PY, "-c", "import time,pathlib; time.sleep(12); pathlib.Path(%r).write_text('alive')" % str(marker)]
        code = ("import subprocess,sys,time; subprocess.run([sys.executable, %r, '--launch', %r, '--'] + %r); "
                "time.sleep(120)" % (SCRIPT, name, cmd))
        extra = {} if os.name == "nt" else {"start_new_session": True}
        launcher = subprocess.Popen([PY, "-c", code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    env=dict(os.environ), **extra)
        status_file = pathlib.Path(self.home) / name / "status.json"
        child = None
        for _ in range(150):  # wait until the command is up before killing
            try:
                child = json.loads(status_file.read_text(encoding="utf-8")).get("child_pid")
            except Exception:
                child = None
            if child:
                break
            time.sleep(0.1)
        self.assertTrue(child, "the command did not start within 15 s")
        kill_tree(launcher.pid)
        try:
            launcher.wait(timeout=15)
        except Exception:
            pass
        rc = rd.wait(name, 40, quiet=True)
        return marker.exists() and rc == rd.RC_FINISHED

    def test_survives_launcher_tree_kill(self):
        self.assertTrue(self._survives_tree_kill("survive"),
                        "killed the launcher's tree and the command did NOT survive")

    def test_negative_control_plain_child_dies(self):
        """Proves the survival test can fail: as a plain child, the command dies with the tree."""
        os.environ[rd._NO_DETACH_ENV] = "1"
        try:
            self.assertFalse(self._survives_tree_kill("control"),
                             "negative control survived: the survival test does not discriminate")
        finally:
            os.environ.pop(rd._NO_DETACH_ENV, None)
        st = rd.status("control")
        self.assertEqual(st.get("state"), "failed")

    def _start_long(self, name: str) -> dict:
        self.assertEqual(rd.launch(name, [PY, "-c", "import time; time.sleep(60)"], quiet=True), rd.RC_FINISHED)
        for _ in range(150):
            st = rd.status(name)
            if st.get("child_pid"):
                self.addCleanup(rd.stop, name)
                return st
            time.sleep(0.1)
        self.fail("the command did not start within 15 s")

    def _kill_watcher_only(self, st: dict) -> None:
        os.kill(st["pid"], signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
        for _ in range(100):
            if rd.born(st["pid"]) != st["born"]:
                return
            time.sleep(0.1)
        self.fail("the watcher did not die")

    def test_orphaned_command_is_reported_and_not_duplicated(self):
        st = self._start_long("orphan")
        self._kill_watcher_only(st)
        now = rd.status("orphan")
        self.assertEqual((now["state"], rd.rc_of(now)), ("orphaned", rd.RC_RUNNING))
        self.assertEqual(rd.launch("orphan", [PY, "-c", "pass"], quiet=True), rd.RC_USAGE)
        self.assertEqual(rd.stop("orphan"), rd.RC_FINISHED)
        self.assertIsNone(rd.born(st["child_pid"]))
        self.assertEqual(rd.status("orphan")["state"], "failed")

    def test_stop_running_job(self):
        st = self._start_long("stopme")
        self.assertEqual(rd.stop("stopme"), rd.RC_FINISHED)
        self.assertIsNone(rd.born(st["child_pid"]))
        self.assertIsNone(rd.born(st["pid"]))
        after = rd.status("stopme")
        self.assertEqual((after["state"], after["reason"]), ("failed", "stopped with --stop"))

    def test_stop_never_kills_a_reused_pid(self):
        """The recorded pid now belongs to another process (here: this test)."""
        folder = pathlib.Path(self.home) / "reused"
        folder.mkdir()
        (folder / "status.json").write_text(json.dumps(
            {"name": "reused", "state": "running", "pid": os.getpid(), "born": "0",
             "child_pid": os.getpid(), "child_born": "0"}), encoding="utf-8")
        self.assertEqual(rd.stop("reused"), rd.RC_FINISHED)

    def test_stop_does_not_claim_a_job_without_identity_is_stopped(self):
        """A job started by 0.1.x (no creation time) whose watcher is alive."""
        folder = pathlib.Path(self.home) / "old"
        folder.mkdir()
        (folder / "status.json").write_text(json.dumps(
            {"name": "old", "state": "running", "pid": os.getpid()}), encoding="utf-8")
        self.assertEqual(rd.stop("old"), rd.RC_FAILED)

    def test_status_in_utf8_mode_has_no_traceback(self):
        """A localized Windows `tasklist` answers in the OEM code page."""
        st = self._start_long("utf8")
        self._kill_watcher_only(st)
        r = subprocess.run([PY, "-X", "utf8", SCRIPT, "--status", "utf8"], capture_output=True, timeout=200)
        self.assertNotIn(b"Traceback", r.stderr)

    def _await(self, condition, seconds=30):
        end = time.time() + seconds
        while time.time() < end:
            if condition():
                return True
            time.sleep(0.2)
        return False

    def test_max_log_mb_stops_a_crash_loop(self):
        """A supervisor that restarts a failing child forever never exits on its own."""
        loop = ("import subprocess, sys\n"
                "while True:\n"
                "    subprocess.run([sys.executable, '-c', 'print(\"x\" * 200000); raise SystemExit(1)'])")
        rd.launch("loop", [PY, "-c", loop], quiet=True, max_log_mb=0.5)
        self.addCleanup(rd.stop, "loop")
        self.assertEqual(rd.wait("loop", 60, quiet=True), rd.RC_FAILED)
        st = rd.status("loop")
        self.assertIn("over --max-log-mb 0.5", st["reason"])
        self.assertIsNone(rd.born(st["child_pid"]), "the command is still alive")
        size = os.path.getsize(st["log"])
        time.sleep(2)
        self.assertEqual(os.path.getsize(st["log"]), size, "something is still writing to the log")
        self.assertIn("over --max-log-mb", pathlib.Path(st["log"]).read_text(encoding="utf-8")[-200:])

    @unittest.skipUnless(os.name == "nt", "a process group already covers this on POSIX")
    def test_limit_reaches_a_grandchild_whose_parent_exited(self):
        """`taskkill /T` walks parent links, so it cannot find this one; the job object does."""
        pidfile = pathlib.Path(self.home) / "grandchild.txt"
        grand = "import os, time; open(%r, 'w').write(str(os.getpid())); time.sleep(60)" % str(pidfile)
        middle = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', %r])" % grand
        code = "import subprocess, sys, time; subprocess.run([sys.executable, '-c', %r]); time.sleep(60)" % middle
        rd.launch("grand", [PY, "-c", code], quiet=True, max_hours=8 / 3600)
        self.assertTrue(self._await(lambda: pidfile.exists() and pidfile.read_text()))
        pid = int(pidfile.read_text())
        self.addCleanup(lambda: rd.born(pid) and kill_tree(pid))
        self.assertIsNotNone(rd.born(pid))
        self.assertEqual(rd.wait("grand", 40, quiet=True), rd.RC_FAILED)
        self.assertTrue(self._await(lambda: rd.born(pid) is None, 5), "the grandchild survived the limit")

    def test_the_same_loop_without_a_limit_keeps_running(self):
        """Negative control: without the limit nothing stops the job."""
        code = "import time\nwhile True:\n    print('x' * 200000, flush=True); time.sleep(0.1)"
        rd.launch("free", [PY, "-c", code], quiet=True)
        self.addCleanup(rd.stop, "free")
        log = pathlib.Path(self.home) / "free" / "log.txt"
        self.assertTrue(self._await(lambda: log.stat().st_size > 1_500_000))
        self.assertEqual(rd.status("free")["state"], "running")

    def test_max_hours_stops_a_silent_job(self):
        rd.launch("silent", [PY, "-c", "import time; time.sleep(90)"], quiet=True, max_hours=2 / 3600)
        self.addCleanup(rd.stop, "silent")
        self.assertEqual(rd.wait("silent", 40, quiet=True), rd.RC_FAILED)
        st = rd.status("silent")
        self.assertIn("still running after --max-hours", st["reason"])
        self.assertIsNone(rd.born(st["child_pid"]))

    def test_a_job_within_its_limits_keeps_its_own_exit_code(self):
        rd.launch("fine", [PY, "-c", "import time, sys; time.sleep(2); sys.exit(7)"], quiet=True,
                  max_hours=1, max_log_mb=1)
        self.assertEqual(rd.wait("fine", 40, quiet=True), rd.RC_FAILED)
        st = rd.status("fine")
        self.assertEqual((st["rc"], st.get("reason")), (7, None))

    def test_max_log_mb_does_not_count_an_older_run(self):
        folder = pathlib.Path(self.home) / "again"
        folder.mkdir()
        (folder / "log.txt").write_bytes(b"x" * 2_000_000)
        rd.launch("again", [PY, "-c", "import time; time.sleep(2)"], quiet=True, max_log_mb=1)
        self.assertEqual(rd.wait("again", 40, quiet=True), rd.RC_FINISHED, rd.status("again"))

    def test_one_action_per_call(self):
        """A permission rule for `--status *` or `--wait *` must not let a launch through."""
        marker = pathlib.Path(self.home) / "smuggled.txt"
        run = ["--", PY, "-c", "open(%r, 'w')" % str(marker)]
        for args in (["--status", "x", "--launch", "y"] + run, ["--wait", "x", "--launch=y"] + run,
                     ["--wait", "x", "--_run", "y"], ["--status", "x", "--stop", "y"], ["--status", "x"] + run,
                     ["--launch", "y", "--max-hours", "0"] + run, ["--launch", "y", "--max-log-mb", "nan"] + run,
                     ["--status", "x", "--max-hours", "1"]):
            r = subprocess.run([PY, SCRIPT] + args, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, rd.RC_USAGE, args)
        self.assertFalse(marker.exists())
        self.assertFalse((pathlib.Path(self.home) / "y").exists())

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_cmd_file_on_path_starts(self):
        """`--launch build -- npm run build`: npm is npm.cmd, which CreateProcess does not find."""
        tools = pathlib.Path(self.home) / "tools"
        tools.mkdir()
        (tools / "fakenpm.cmd").write_text("@echo ran %1 %2\r\n@exit /b 5\r\n", encoding="ascii")
        old = os.environ["PATH"]
        os.environ["PATH"] = str(tools) + os.pathsep + old
        try:
            rd.launch("npm", ["fakenpm", "run", "build"], quiet=True)
        finally:
            os.environ["PATH"] = old
        rd.wait("npm", 40, quiet=True)
        st = rd.status("npm")
        self.assertEqual(st["rc"], 5, st)
        self.assertIn("ran run build", pathlib.Path(st["log"]).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
