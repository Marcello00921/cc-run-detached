# -*- coding: utf-8 -*-
"""Tests for run_detached. Short canaries (each under ~20 s). Run: python -m unittest"""
import contextlib
import io
import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import run_detached as rd  # noqa: E402
from tests import leftovers  # noqa: E402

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


@contextlib.contextmanager
def held(path):
    """Windows: keep the file open with no sharing. Everybody else gets the same PermissionError as
    during a swap, for as long as the test wants instead of for a moment."""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    for _ in range(200):
        h = k.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)  # GENERIC_READ, no share, OPEN_EXISTING
        if h != wintypes.HANDLE(-1).value:
            break
        time.sleep(0.02)
    else:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        k.CloseHandle(h)


IN_USE = "only Windows refuses to open or replace a file that is in use"


class RunDetachedTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="run_detached_test_")
        self._old = {k: os.environ.get(k) for k in ("RUN_DETACHED_HOME", rd._NO_DETACH_ENV)}
        os.environ["RUN_DETACHED_HOME"] = self.home
        os.environ.pop(rd._NO_DETACH_ENV, None)
        # A cleanup, not tearDown: tearDown runs before the cleanups, so it deleted the status files that
        # each test's `rd.stop` cleanup needs, and an endless job kept writing after the suite ended.
        # Registered first, so it runs last. It stops every job that is left, whatever the test did.
        self.addCleanup(self._remove_home)

    def _remove_home(self):
        try:
            leftovers.clean(self.home)
        finally:
            for k, v in self._old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def _hold_for(self, path, seconds):
        """Hold the file from another thread. Returns once it is held."""
        ready = threading.Event()

        def run():
            with held(path):
                ready.set()
                time.sleep(seconds)
        t = threading.Thread(target=run)
        t.start()
        self.addCleanup(t.join)
        self.assertTrue(ready.wait(60), "could not hold the status file")

    def _job_file(self, name, **status):
        folder = pathlib.Path(self.home) / name
        folder.mkdir()
        path = folder / "status.json"
        path.write_text(json.dumps(dict(status, name=name)), encoding="utf-8")
        return path

    def _cli(self, *args):
        return subprocess.run([PY, SCRIPT] + list(args), capture_output=True, text=True, timeout=60)

    def _shown_tail(self, path):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rd.show({"name": "job", "state": "finished", "log": str(path)})
        return out.getvalue().splitlines()[1:]  # omit the status header

    def test_log_tail_matches_splitlines(self):
        path = pathlib.Path(self.home) / "log.txt"
        self.assertEqual(self._shown_tail(path), [])  # missing log
        # The last 8 KiB start in the middle of the euro sign on the fifth line from the end.
        boundary = b"old\n" + "€".encode() + b"\n2\n3\n4\n5".rjust(8192 - 2, b"x")
        split_crlf = b"old\n1\r" + b"\n" + b"\n3\n4\n5".rjust(8192 - 1, b"x")
        for data in (b"", b"one\ntwo\n", b"0\n1\n2\n3\n4\n5", b"0\n1\n\n3\n\n\n",
                     b"0\r\n1\r\n2\r\n3\r\n4\r\n5\r\n", b"0\r1\r2\r3\r4\r5\r",
                     b"bad \xff\nlast", boundary, split_crlf):
            with self.subTest(prefix=data[:12]):
                path.write_bytes(data)
                lines = data.decode("utf-8", errors="replace").splitlines()
                self.assertEqual(self._shown_tail(path), ["    | " + line[:200] for line in lines[-5:]])

    def test_log_tail_reads_only_a_bounded_suffix(self):
        class CountedLog(io.BytesIO):
            bytes_read = 0

            def read(self, size=-1):
                data = super().read(size)
                self.bytes_read += len(data)
                return data

        for suffix, limit in ((b"\n1\n2\n3\n4\n5\n", 8192), (b"", 256 * 1024)):
            with self.subTest(suffix=suffix):
                log = CountedLog(b"x" * (2 * 1024 * 1024) + suffix)
                with mock.patch.object(pathlib.Path, "open", return_value=log):
                    tail = self._shown_tail("log.txt")
                self.assertLessEqual(log.bytes_read, limit)
                self.assertTrue(tail)
                if suffix:
                    self.assertEqual(tail, ["    | " + n for n in "12345"])
                else:
                    self.assertEqual(tail, ["    | ..." + "x" * 197])

    def test_a_read_refused_for_a_moment_is_not_an_unknown_name(self):
        self._job_file("busy", state="finished", rc=0)
        real, refused = pathlib.Path.read_text, []

        def read_text(path, *a, **k):
            if path.name == "status.json" and len(refused) < 3:
                refused.append(path)
                raise PermissionError(13, "Permission denied")
            return real(path, *a, **k)
        with mock.patch.object(pathlib.Path, "read_text", read_text):
            self.assertEqual(rd.wait("busy", 10, quiet=True), rd.RC_FINISHED)
            self.assertEqual(len(refused), 3)
            refused.clear()  # --status reads once; the loop of --wait would hide a missing retry
            self.assertEqual(rd.status("busy").get("state"), "finished")
            self.assertEqual(len(refused), 3)

    def test_an_unknown_name_is_answered_without_waiting(self):
        with mock.patch.object(rd.time, "sleep", side_effect=AssertionError("it waited")):
            self.assertEqual(rd.wait("does_not_exist", 60, quiet=True), rd.RC_USAGE)
            self.assertEqual(rd.status("does_not_exist"), {})

    @unittest.skipUnless(os.name == "nt", IN_USE)
    def test_wait_while_the_status_file_is_in_use(self):
        self._hold_for(self._job_file("inuse", state="finished", rc=0), 1)
        self.assertEqual(rd.wait("inuse", 10, quiet=True), rd.RC_FINISHED)

    @unittest.skipUnless(os.name == "nt", IN_USE)
    def test_launch_does_not_start_a_second_copy_while_the_status_file_is_in_use(self):
        st = self._start_long("one")
        self._hold_for(pathlib.Path(self.home) / "one" / "status.json", 1)
        self.assertEqual(rd.launch("one", [PY, "-c", "pass"], quiet=True), rd.RC_USAGE)
        self.assertEqual(rd.status("one")["child_pid"], st["child_pid"])

    @unittest.skipUnless(os.name == "nt", IN_USE)
    def test_a_status_file_that_stays_in_use(self):
        """Nothing may say that the job does not exist, or act as if it did not."""
        with held(self._job_file("stuck", state="finished", rc=0)):
            self.assertEqual(rd.wait("stuck", 0.5, quiet=True), rd.RC_RUNNING)
            st = rd.status("stuck")
            self.assertEqual((st["state"], rd.rc_of(st)), ("unreadable", rd.RC_RUNNING))
            self.assertEqual(rd.stop("stuck"), rd.RC_FAILED)
            self.assertEqual(rd.launch("stuck", [PY, "-c", "pass"], quiet=True), rd.RC_USAGE)
        self.assertEqual(rd.status("stuck")["state"], "finished")

    @unittest.skipUnless(os.name == "nt", IN_USE)
    def test_the_exit_code_is_recorded_after_the_status_file_was_in_use(self):
        """The watcher gave up after 5 s, and a command that had finished was reported as failed."""
        go = pathlib.Path(self.home) / "go"
        code = "import os, time\nwhile not os.path.exists(%r): time.sleep(0.1)" % str(go)
        rd.launch("late", [PY, "-c", code], quiet=True)
        st = rd.status("late")
        with held(pathlib.Path(self.home) / "late" / "status.json"):
            go.write_text("")
            self.assertTrue(self._await(lambda: rd.born(st["child_pid"]) is None), "the command did not end")
            time.sleep(8)
        self.assertEqual(rd.wait("late", 30, quiet=True), rd.RC_FINISHED, rd.status("late"))

    def test_a_failing_test_leaves_nothing_behind(self):
        seen = {}

        class Fails(RunDetachedTest):
            def runTest(self):
                rd.launch("endless", [PY, "-c", "while True: print('x' * 1000)"], quiet=True)
                seen.update(rd.status("endless"), home=self.home)
                self.fail("on purpose")
        # If the cleanup under test does not work, this one still ends the job.
        self.addCleanup(lambda: rd.same_process(seen.get("child_pid"), seen.get("child_born"))
                        and rd.kill_tree(seen["child_pid"]))
        result = unittest.TestResult()
        Fails().run(result)
        self.assertEqual((len(result.failures), result.errors), (1, []))
        self.assertIsNone(rd.born(seen["child_pid"]), "the command is still running")
        self.assertIsNone(rd.born(seen["pid"]), "the watcher is still running")
        self.assertFalse(os.path.exists(seen["home"]))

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

    def test_cli_launch_reports_start_failure_and_allows_retry(self):
        r = self._cli("--launch", "typo", "--", "no-such-command-xyz", "CANARY-abc123")
        output = r.stdout + r.stderr
        self.assertEqual(r.returncode, rd.RC_FAILED, output)
        self.assertIn(rd.status("typo")["reason"], output)
        self.assertNotIn("launched", output)
        self.assertNotIn("CANARY-abc123", output)

        retry = self._cli("--launch", "typo", "--", PY, "-c", "pass")
        self.assertEqual(retry.returncode, rd.RC_FINISHED, retry.stdout + retry.stderr)
        self.assertEqual(rd.wait("typo", 30, quiet=True), rd.RC_FINISHED)

    def test_cli_launch_succeeds_when_command_exits_nonzero_immediately(self):
        r = self._cli("--launch", "quick", "--", PY, "-c", "raise SystemExit(7)")
        self.assertEqual(r.returncode, rd.RC_FINISHED, r.stdout + r.stderr)
        self.assertIn("launched", r.stdout)
        self.assertEqual(rd.wait("quick", 30, quiet=True), rd.RC_FAILED)
        self.assertEqual(rd.status("quick")["rc"], 7)

    def test_cli_status_and_list(self):
        r = subprocess.run([PY, SCRIPT, "--launch", "cli", "--", PY, "-c", "print('hi')"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = subprocess.run([PY, SCRIPT, "--wait", "cli", "--timeout", "30"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("FINISHED", r.stdout)
        r = subprocess.run([PY, SCRIPT, "--list"], capture_output=True, text=True, timeout=60)
        self.assertIn("cli", r.stdout)

    def test_bad_confirmation_does_not_affect_other_commands(self):
        with mock.patch.dict(os.environ, RUN_DETACHED_CONFIRM_S="2m"):
            for args, code, output in ((["--list", "--json"], 0, "[]"),
                                       (["--status", "missing", "--json"], 2, "null"),
                                       (["--wait", "missing", "--timeout", "1"], 2, None),
                                       (["--stop", "missing"], 2, None)):
                with self.subTest(args=args):
                    r = self._cli(*args)
                    self.assertEqual(r.returncode, code, r.stderr)
                    self.assertEqual(r.stderr, "")
                    if output is not None:
                        self.assertEqual(json.loads(r.stdout), json.loads(output))

    def test_confirmation_timeout_values(self):
        for value, seconds in ((None, 120), ("2m", 120), ("0", 120), ("-5", 120),
                               ("nan", 120), ("inf", 120), ("", 120), ("bad\n\x1b", 120),
                               ("10", 10), ("0.5", 0.5)):
            with self.subTest(value=value), mock.patch.dict(os.environ):
                if value is None:
                    os.environ.pop("RUN_DETACHED_CONFIRM_S", None)
                else:
                    os.environ["RUN_DETACHED_CONFIRM_S"] = value
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(rd._confirm_s(), seconds)
                if value is None or value in ("10", "0.5"):
                    self.assertEqual(err.getvalue(), "")
                else:
                    self.assertEqual(len(err.getvalue().splitlines()), 1)
                    self.assertIn(ascii(value), err.getvalue())
                    self.assertIn("120", err.getvalue())

    def test_invalid_confirmation_launch_runs_and_warns_only_on_stderr(self):
        for i, value in enumerate(("2m", "0", "-5", "nan", "inf", "10")):
            name = "confirm%d" % i
            with self.subTest(value=value), mock.patch.dict(os.environ, RUN_DETACHED_CONFIRM_S=value):
                r = self._cli("--launch", name, "--", PY, "-c", "print('done')")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                if value == "10":
                    self.assertEqual(r.stderr, "")
                else:
                    self.assertEqual(len(r.stderr.splitlines()), 1)
                    self.assertIn("RUN_DETACHED_CONFIRM_S", r.stderr)
                    self.assertIn(ascii(value), r.stderr)
                    self.assertIn("120", r.stderr)
                self.assertNotIn("RUN_DETACHED_CONFIRM_S", r.stdout)
                r = self._cli("--wait", name, "--timeout", "30")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(r.stderr, "")
                log = (pathlib.Path(self.home) / name / "log.txt").read_text(encoding="utf-8")
                self.assertIn("done", log)
                self.assertNotIn("RUN_DETACHED_CONFIRM_S", log)

    def test_cli_json_status_finished_failed_and_unknown(self):
        finished_log = pathlib.Path(self.home) / "finished.log"
        finished_log.write_bytes(b"done\n")
        self._job_file("finished", state="finished", rc=0, launched="launched-at",
                       ended="ended-at", log=str(finished_log),
                       cmd=["do-not-print", "--token", "secret-token"])
        r = self._cli("--status", "finished", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout), {
            "name": "finished", "state": "finished", "rc": 0,
            "started": "launched-at", "ended": "ended-at", "reason": None,
            "log": str(finished_log), "log_bytes": 5,
        })
        self.assertNotIn("do-not-print", r.stdout)
        self.assertNotIn("secret-token", r.stdout)

        failed_log = pathlib.Path(self.home) / "failed.log"
        failed_log.write_bytes(b"boom\n")
        self._job_file("failed", state="failed", rc=7, started="started-at",
                       ended="failed-at", reason="failed reason", log=str(failed_log),
                       cmd=["failed-command", "--token", "failed-secret"])
        r = self._cli("--status", "failed", "--json")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout), {
            "name": "failed", "state": "failed", "rc": 7,
            "started": "started-at", "ended": "failed-at", "reason": "failed reason",
            "log": str(failed_log), "log_bytes": 5,
        })
        self.assertNotIn("failed-command", r.stdout)
        self.assertNotIn("failed-secret", r.stdout)

        r = self._cli("--status", "unknown", "--json")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "null\n")

    def test_cli_json_list_empty_and_text_order(self):
        r = self._cli("--list", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout), [])

        for name in ("z-last", "a-first"):
            log = pathlib.Path(self.home) / (name + ".log")
            log.write_bytes(name.encode("utf-8"))
            self._job_file(name, state="finished", rc=0, launched=name + "-launched",
                           log=str(log), cmd=["command-" + name, "token-" + name])
        r = self._cli("--list", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        listed = json.loads(r.stdout)
        self.assertEqual([item["name"] for item in listed], ["a-first", "z-last"])
        for item in listed:
            self.assertEqual(set(item), {"name", "state", "rc", "started", "ended",
                                         "reason", "log", "log_bytes"})
            self.assertIsInstance(item["log_bytes"], int)
            status = self._cli("--status", item["name"], "--json")
            self.assertEqual(json.loads(status.stdout), item)
        self.assertNotIn("token-", r.stdout)
        self.assertNotIn("command-", r.stdout)

    def test_cli_json_list_preserves_name_for_empty_status(self):
        folder = pathlib.Path(self.home) / "broken"
        folder.mkdir()
        (folder / "status.json").write_text("", encoding="utf-8")

        r = self._cli("--list", "--json")

        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout), [{
            "name": "broken", "state": None, "rc": None, "started": None,
            "ended": None, "reason": None, "log": None, "log_bytes": None,
        }])

    def test_cli_json_rejects_launch_stop_and_wait(self):
        marker = pathlib.Path(self.home) / "should-not-start"
        self._job_file("victim", state="finished", rc=0)
        cases = [
            ["--launch", "json-launch", "--json", "--", PY, "-c", "open(%r, 'w')" % str(marker)],
            ["--stop", "victim", "--json"],
            ["--wait", "victim", "--json"],
        ]
        for args in cases:
            r = self._cli(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertNotIn("unrecognized arguments: --json", r.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse((pathlib.Path(self.home) / "json-launch").exists())
        self.assertEqual(rd.status("victim")["state"], "finished")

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
        self.addCleanup(launcher.wait)
        self.addCleanup(lambda: launcher.poll() is None and kill_tree(launcher.pid))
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
                # By pid: a second launch under this name would replace the status file.
                self.addCleanup(lambda: rd.same_process(st["child_pid"], st["child_born"])
                                and rd.kill_tree(st["child_pid"]))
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

    def _record_watcher(self, name, **fields):
        folder = pathlib.Path(self.home) / name
        folder.mkdir()
        st = {"name": name, "state": "running", "pid": os.getpid(), "rc": None, **fields}
        (folder / "status.json").write_text(json.dumps(st), encoding="utf-8")

    def test_status_reused_watcher_pid(self):
        self._record_watcher("stale", born="0")
        with mock.patch.object(rd, "born", return_value="1"):
            st = rd.status("stale")
            self.assertEqual((st["state"], rd.rc_of(st)), ("failed", rd.RC_FAILED))

    def test_launch_reused_watcher_pid_without_prior_status(self):
        self._record_watcher("restart", born="0")
        with mock.patch.object(rd, "born", return_value="1"):
            self.assertEqual(rd.launch("restart", [PY, "-c", "pass"], quiet=True), rd.RC_FINISHED)
        self.assertEqual(rd.wait("restart", 30, quiet=True), rd.RC_FINISHED)

    def test_unknown_watcher_identity_does_not_allow_duplicate_launch(self):
        for name, fields in (("legacy", {}), ("unknown", {"born": "0"})):
            self._record_watcher(name, **fields)
            with mock.patch.object(rd, "born", return_value=None):
                self.assertEqual(rd.status(name)["state"], "running")
                self.assertEqual(rd.launch(name, [PY, "-c", "pass"], quiet=True), rd.RC_USAGE)

    def _live_process(self):
        """Stands in for a watcher. Never this process: tearDown stops the watchers that are still alive."""
        p = subprocess.Popen([PY, "-c", "import time; time.sleep(60)"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p.pid

    @unittest.skipUnless(sys.platform.startswith("linux"), "only Linux works the date out from the clock")
    def test_clock_change_does_not_make_a_live_watcher_look_dead(self):
        pid = self._live_process()
        self._record_watcher("clock", pid=pid, born=rd.born(pid))
        with mock.patch.object(rd, "_ps_born", return_value="Fri Jan  1 00:00:02 2027"):  # ps after the change
            self.assertEqual(rd.status("clock")["state"], "running")
            self.assertEqual(rd.launch("clock", [PY, "-c", "pass"], quiet=True), rd.RC_USAGE)

    @unittest.skipUnless(sys.platform.startswith("linux"), "the saved form changed only on Linux")
    def test_job_started_by_an_older_version_is_still_recognized(self):
        pid = self._live_process()
        self._record_watcher("older", pid=pid, born=rd._ps_born(pid))
        self.assertEqual(rd.status("older")["state"], "running")
        self.assertTrue(rd.same_process(pid, rd._ps_born(pid)))
        self.assertFalse(rd.same_process(pid, "Fri Jan  1 00:00:02 2027"))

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

    def _everything_shown(self, name, cmd, cwd=None):
        """Launch, wait, and return (reason, all that --status prints plus the whole log)."""
        rd.launch(name, cmd, cwd=cwd, quiet=True)
        rd.wait(name, 40, quiet=True)
        st = rd.status(name)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rd.show(st)
        log = pathlib.Path(st["log"]).read_text(encoding="utf-8", errors="replace")
        return st.get("reason") or "", out.getvalue() + log

    def test_a_command_that_does_not_start_is_not_repeated(self):
        """POSIX puts the "program name" in the error: with one argument, that is the whole command."""
        mark = "CANARY-abc123"
        curl = "curl -H 'Authorization: Bearer %s' https://example.invalid" % mark
        for name, cmd, hint in (("one", [curl], "one argument"),
                                ("after_env", ["env", "A=1", curl], "one argument"),
                                ("long", [curl + "/" + "a" * 400], "one argument"),
                                ("variable", ["API_TOKEN=" + mark, "curl"], "env NAME=value"),
                                ("spaces", ["no such " + mark, "x"], "not shown")):
            with self.subTest(name):
                reason, shown = self._everything_shown(name, cmd)
                self.assertTrue(reason.startswith("could not start: ["), reason)
                self.assertIn(hint, reason)
                self.assertNotIn(mark, reason + shown)

    def test_a_command_that_starts_is_not_repeated(self):
        reason, shown = self._everything_shown("ok", [PY, "-c", "print('hi')", "CANARY-abc123"])
        self.assertEqual(reason, "")
        self.assertIn("hi", shown)
        self.assertNotIn("CANARY-abc123", shown)

    def test_the_reason_still_names_a_program_or_a_folder_that_is_missing(self):
        self.assertIn("'no-such-program'", self._everything_shown("typo", ["no-such-program", "all"])[0])
        gone = pathlib.Path(self.home) / "a folder"
        gone.mkdir()
        gone = gone.resolve()
        gone.rmdir()
        reason, _ = self._everything_shown("cwd", [PY, "-c", "pass"], cwd=str(gone))
        self.assertIn(repr(str(gone)), reason)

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
