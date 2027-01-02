# -*- coding: utf-8 -*-
"""run_detached: run a long command fully detached, with its status in a file.

Built for AI coding agents such as Claude Code, whose background shell commands stop at a
time limit (by default 30 minutes, at most 2 hours) or when the agent's session/process tree
goes away. Renders, long test series and builds outlive that limit and get cut off mid-way,
with no exit code.

How it works:
  * DOUBLE LAUNCH: `--launch` starts a short-lived starter process, which starts the watcher
    DETACHED and exits at once. The watcher is orphaned, so even a tree kill of the launcher
    (`taskkill /T` on Windows, a process-group kill on POSIX) does not reach it.
  * NO WINDOW (Windows): the watcher has no console (DETACHED_PROCESS) and the command runs
    with CREATE_NO_WINDOW, so no console window pops up.
  * The watcher runs the command, sends stdout+stderr to log.txt (PYTHONUNBUFFERED=1) and
    writes status.json: launching -> running -> finished (rc 0) | failed (rc != 0, or the
    watcher vanished without writing an rc).

    python run_detached.py --launch build --max-hours 6 --max-log-mb 200 -- make all
    python run_detached.py --status build
    python run_detached.py --wait build --timeout 270
    python run_detached.py --list
    python run_detached.py --stop build

--max-hours and --max-log-mb are optional. The watcher kills the command when it runs longer or
writes more than that, and records why: a job stuck in a crash loop never exits on its own.

Exit codes of --status / --wait: 0 finished (command rc 0) . 3 failed . 4 still running
(the timeout passed), or the watcher is gone but the command is still alive (state "orphaned"), or
the job exists but its status file could not be read (state "unreadable": ask again) .
2 unknown name / usage error.

State lives in $RUN_DETACHED_HOME, or by default in %LOCALAPPDATA%\\run-detached (Windows)
or $XDG_CACHE_HOME/run-detached (~/.cache/run-detached) elsewhere.
"""
import argparse
import errno
import json
import math
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import time

__version__ = "0.4.0"

if sys.stdout is not None:  # the detached watcher has no stdout
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

RC_FINISHED, RC_USAGE, RC_FAILED, RC_RUNNING = 0, 2, 3, 4
_BREAKAWAY = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB: leave the parent's job object, if allowed

# Negative control for the tests only: run the command as a NORMAL child of the launcher (what a
# plain background shell does). The survival test must fail with this set. Not a usage mode.
_NO_DETACH_ENV = "RUN_DETACHED_NO_DETACH"

# How long --launch waits for the watcher to record its pid before reporting a failure. It was a
# fixed 10 s: on a starved machine (a below-normal priority process can take well over 10 s just to
# start Python) the watcher recorded its pid at 19 s, --launch reported "failed" (rc 3) and the
# command then ran to completion with rc 0. Override with RUN_DETACHED_CONFIRM_S.
CONFIRM_S = 120.0

# How often the watcher compares a job with its limits.
LIMIT_CHECK_S = 0.5

# Windows refuses to open status.json while another process replaces it, and refuses to replace it while
# another process reads it. Both pass in milliseconds, so both sides try again, for up to this long.
READ_RETRY_S = 2.0
WRITE_RETRY_S = 5.0
WATCHER_RETRY_S = 60.0  # the watcher: nobody else can record the exit code

# Tests only: delay the watcher before it records its pid, to simulate a slow start.
_WATCHER_DELAY_ENV = "RUN_DETACHED_WATCHER_DELAY_S"


def base_dir() -> pathlib.Path:
    env = os.environ.get("RUN_DETACHED_HOME")
    if env:
        return pathlib.Path(env)
    if os.name == "nt":
        root = os.environ.get("LOCALAPPDATA") or str(pathlib.Path.home() / "AppData" / "Local")
    else:
        root = os.environ.get("XDG_CACHE_HOME") or str(pathlib.Path.home() / ".cache")
    return pathlib.Path(root) / "run-detached"


def _no_detach() -> bool:
    return os.environ.get(_NO_DETACH_ENV) == "1"


def detached_flags() -> int:
    """Windows flags that cut the link to the parent: DETACHED_PROCESS drops the inherited
    console; CREATE_NEW_PROCESS_GROUP makes it the root of its own group (Ctrl+C and the end of
    the parent session do not reach it)."""
    if os.name != "nt":
        return 0
    return (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))


def popen_detached(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=None, env=None):
    """Popen that does not die with its launcher. On Windows it also tries to leave the parent's
    job object (a job with KILL_ON_JOB_CLOSE kills its children); if the job forbids it, it
    starts without that flag. On POSIX it starts a new session."""
    if os.name != "nt":
        return subprocess.Popen(cmd, stdout=stdout, stderr=stderr, stdin=subprocess.DEVNULL,
                                cwd=cwd, env=env, close_fds=True, start_new_session=True)
    base = detached_flags()
    try:
        return subprocess.Popen(cmd, stdout=stdout, stderr=stderr, stdin=subprocess.DEVNULL,
                                cwd=cwd, env=env, creationflags=base | _BREAKAWAY, close_fds=True)
    except OSError:
        return subprocess.Popen(cmd, stdout=stdout, stderr=stderr, stdin=subprocess.DEVNULL,
                                cwd=cwd, env=env, creationflags=base, close_fds=True)


def alive(pid) -> bool:
    """The pid exists and (on Windows) is a python process: the OS reuses PIDs."""
    if not pid:
        return False
    if os.name != "nt":
        try:
            os.kill(int(pid), 0)
        except PermissionError:
            return True
        except OSError:
            return False
        return True
    # One query is not enough to declare the watcher dead: under heavy load `tasklist` can fail or
    # return garbage while the process is alive. Failure = unknown (treated as alive); dead only
    # when tasklist answers rc 0 without the pid, 3 times in a row.
    for attempt in range(3):
        try:
            r = subprocess.run(["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"],
                               capture_output=True, text=True, errors="replace", timeout=15)
        except Exception:
            return True
        out = (r.stdout or "").lower()
        if f'"{int(pid)}"' in out:
            return "python" in out
        if r.returncode != 0:
            return True
        if attempt < 2:
            time.sleep(1.0)
    return False


_BOOT = "boot "  # how a token made from /proc starts


def _proc_born(pid) -> str:
    """Linux: the boot and the clock tick in which the process started. `ps` prints that start as a date,
    which it works out from the system clock: when the clock is corrected, the date of a live process changes."""
    stat = pathlib.Path(f"/proc/{int(pid)}/stat").read_text(errors="replace")
    fields = stat.rpartition(")")[2].split()  # the program name, in parentheses, can hold spaces
    if fields[0] in "ZX":  # exited, not reaped yet
        return ""
    return f"{_BOOT}{pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()} {fields[19]}"


def _ps_born(pid):
    r = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(int(pid))], capture_output=True,
                       text=True, errors="replace", timeout=15, env=dict(os.environ, LC_ALL="C", TZ="UTC"))
    parts = r.stdout.split(None, 1)
    if len(parts) != 2 or parts[0].startswith("Z"):  # Z = exited, not reaped yet
        return None
    return parts[1].strip()


def born(pid):
    """A token for THIS process (its creation time), or None if the pid is not running. A bare pid
    is not enough to kill or to report on: the OS hands it to another process later."""
    if not pid:
        return None
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.OpenProcess.restype = wintypes.HANDLE
            h = k.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return None
            try:
                code = wintypes.DWORD()
                t = [wintypes.FILETIME() for _ in range(4)]
                if not k.GetExitCodeProcess(wintypes.HANDLE(h), ctypes.byref(code)) or code.value != 259:
                    return None  # 259 = STILL_ACTIVE
                if not k.GetProcessTimes(wintypes.HANDLE(h), *[ctypes.byref(x) for x in t]):
                    return None
                return str((t[0].dwHighDateTime << 32) | t[0].dwLowDateTime)
            finally:
                k.CloseHandle(wintypes.HANDLE(h))
        if sys.platform.startswith("linux"):
            try:
                return _proc_born(pid) or None
            except (OSError, IndexError):
                pass  # no /proc here, or the process is gone: ps answers both
        return _ps_born(pid)
    except Exception:
        return None


def _is_born(pid, token):
    """Is the live process the one the token was saved for? None = its creation time cannot be read."""
    current = born(pid)
    if current is None or current == token:
        return None if current is None else True
    if current.startswith(_BOOT) and not str(token).startswith(_BOOT):
        try:
            return _ps_born(pid) == token  # saved by 0.4.0 or older
        except Exception:
            return None
    return False


def _watcher_alive(st: dict) -> bool:
    pid = st.get("pid")
    if not alive(pid):
        return False
    recorded = st.get("born")
    if not recorded:
        return True  # legacy status without a creation time
    # A failed lookup does not prove the watcher is gone.
    return _is_born(pid, recorded) is not False


def same_process(pid, token) -> bool:
    return bool(token) and _is_born(pid, token) is True


def kill_tree(pid) -> None:
    """Kill the command and what it started."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))], capture_output=True, timeout=60)
        return
    try:
        if os.getpgid(pid) == pid:  # the command leads its own group (0.2.0+)
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def stop(name: str) -> int:
    """Stop a job, also one whose watcher already died. Only processes whose creation time matches
    the recorded one are killed. rc 0 = nothing left running, 3 = something is, 2 = unknown name."""
    folder = _folder(name)
    try:
        st = _read(folder / "status.json")
    except StatusUnreadable as e:
        print(f"  the status file of '{name}' could not be read now; nothing stopped, try again ({e})")
        return RC_FAILED
    if not st:
        print("  unknown name")
        return RC_USAGE
    if st.get("state") == "launching":
        print(f"  '{name}' is still starting; try --stop again in a moment")
        return RC_FAILED
    watcher, child = st.get("pid"), st.get("child_pid")
    was_watching = same_process(watcher, st.get("born"))
    was_running = same_process(child, st.get("child_born"))
    if not was_watching and not was_running:
        if st.get("state") == "running" and not st.get("born") and alive(watcher):
            print(f"  '{name}' seems to be running (watcher pid {watcher}) but has no recorded creation time; "
                  f"not killing it")
            return RC_FAILED
        print(f"  '{name}' is not running; nothing to stop")
        return RC_FINISHED
    if was_watching:  # first, so that it does not record the kill as the command's own exit code
        try:
            os.kill(int(watcher), signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
        except OSError:
            pass
    if same_process(child, st.get("child_born")):
        kill_tree(int(child))
    end = time.time() + 10
    while time.time() < end and (same_process(child, st.get("child_born"))
                                 or same_process(watcher, st.get("born"))):
        time.sleep(0.2)
    if same_process(child, st.get("child_born")) or same_process(watcher, st.get("born")):
        print(f"  could not stop '{name}' (watcher pid {watcher}, command pid {child})")
        return RC_FAILED
    try:
        st = _read(folder / "status.json") or st
    except StatusUnreadable:
        pass
    if st.get("state") != "finished":
        st.update(state="failed", rc=None, ended=_now(), reason="stopped with --stop")
        _write(folder / "status.json", st)
    print(f"  stopped '{name}'")
    return RC_FINISHED


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _folder(name: str) -> pathlib.Path:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", name or "") or name in (".", ".."):
        raise SystemExit("invalid name (letters, digits, _ . - only): %r" % name)
    return base_dir() / name


class StatusUnreadable(Exception):
    """The status file exists, but it could not be read now."""


def _read(p: pathlib.Path, retry_s: float = READ_RETRY_S) -> dict:
    """The job's status, or {} at once if there is none. "Could not read it now" is not "there is no
    such job": up to 0.3.0 both gave {}, so --wait could answer "unknown name" for a live job, and
    --launch could start a second copy of it."""
    end = time.monotonic() + retry_s
    while True:
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (FileNotFoundError, NotADirectoryError, ValueError):  # ValueError: not a status file
            return {}
        except OSError as e:
            if time.monotonic() >= end:
                raise StatusUnreadable(str(e)) from e
            time.sleep(0.02)


def _unreadable(name: str, e: Exception) -> dict:
    return {"name": name, "state": "unreadable", "rc": None,
            "reason": f"the job exists, but its status file could not be read now; ask again ({e})"}


def _write(p: pathlib.Path, d: dict, retry_s: float = WRITE_RETRY_S) -> None:
    """Atomic write. On Windows `os.replace` raises PermissionError while another process (a
    --wait) is reading the file; without the retry the watcher died on its final write and a
    finished command showed up as 'watcher vanished'."""
    tmp = p.with_suffix(".tmp.%d" % os.getpid())
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    end = time.monotonic() + retry_s
    while True:
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            if time.monotonic() >= end:
                tmp.unlink()
                raise
            time.sleep(0.05)


def strip_env_prefix(cmd: list, env: dict) -> tuple:
    """Apply a leading `env [-u NAME] [NAME=value] ...` here and return (cmd, env) without it.

    An agent's shell on Windows is often Git Bash, where `env FOO=1 make` works because env.exe
    is on its PATH. Launched from PowerShell, cmd or Task Scheduler, the watcher has another PATH
    and the same command fails with WinError 2 before it starts. Anything this does not understand
    (`-i`, `--`, no command after the assignments) is left to the real env, unchanged."""
    if not cmd or pathlib.PurePath(str(cmd[0])).name.lower() not in ("env", "env.exe"):
        return cmd, env
    new, i = dict(env), 1
    while i < len(cmd):
        c = str(cmd[i])
        if c == "-u" and i + 1 < len(cmd):
            new.pop(str(cmd[i + 1]), None)
            i += 2
        elif re.match(r"[A-Za-z_]\w*=", c):
            k, v = c.split("=", 1)
            new[k] = v
            i += 1
        else:
            break
    if i < len(cmd) and not str(cmd[i]).startswith("-"):
        return list(cmd[i:]), new
    return cmd, env


def resolve_on_path(cmd: list, env: dict) -> list:
    """Windows: find a bare command name on PATH, as the caller's shell does. CreateProcess alone does
    not find `npm` (it is npm.cmd), and takes System32's bash (WSL) before the Git Bash on PATH."""
    if os.name != "nt" or not cmd or pathlib.PurePath(cmd[0]).name != cmd[0]:
        return cmd
    found = shutil.which(cmd[0], path=env.get("PATH"))
    if found and found.lower().endswith((".exe", ".com", ".cmd", ".bat")):
        return [found] + list(cmd[1:])
    return cmd


def _job_for(p):
    """Windows: put the command in a job object, so that a limit ends everything it started. A tree
    kill misses a child born while it walks the tree, and any child whose parent already exited: a
    crash loop has both. Returns a handle, or None (then the limit falls back to the tree kill)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = wintypes.HANDLE
        job = k.CreateJobObjectW(None, None)
        if job and k.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(int(p._handle))):
            return job
    except Exception:
        pass
    return None


def _kill_job(job) -> bool:
    if not job:
        return False
    import ctypes
    from ctypes import wintypes
    return bool(ctypes.WinDLL("kernel32").TerminateJobObject(wintypes.HANDLE(job), 1))


def _wait_within_limits(p, log, st: dict, job=None):
    """Wait for the command. Returns (rc, None), or (None, reason) after killing it for going over
    --max-hours or --max-log-mb. The log size counts only what this run wrote: the same name reuses
    the file."""
    max_hours, max_mb = st.get("max_hours"), st.get("max_log_mb")
    if not max_hours and not max_mb:
        return p.wait(), None
    t0, size0 = time.monotonic(), os.fstat(log.fileno()).st_size
    while True:
        try:
            return p.wait(timeout=LIMIT_CHECK_S), None
        except subprocess.TimeoutExpired:
            pass
        written = (os.fstat(log.fileno()).st_size - size0) / 1e6
        if max_hours and time.monotonic() - t0 > max_hours * 3600:
            reason = f"stopped: still running after --max-hours {max_hours:g}"
        elif max_mb and written > max_mb:
            size = f"{written:.1f}" if written >= 1 else f"{written:.2g}"
            reason = f"stopped: wrote {size} MB, over --max-log-mb {max_mb:g}"
        else:
            continue
        if p.poll() is not None:  # it ended by itself between the two checks
            return p.returncode, None
        if not _kill_job(job):
            kill_tree(p.pid)
        try:
            p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            reason += f"; could not kill pid {p.pid}, it may still be running"
        return None, reason


def _start_error(e: OSError, cmd: list, cwd) -> str:
    """Why the command did not start, without the command itself. On POSIX the text of the error carries
    what was taken for the program name. When the whole command comes as one argument, that is all of it,
    with any token in it, and --status prints the reason."""
    code = f"WinError {e.winerror}" if getattr(e, "winerror", None) else f"Errno {e.errno}"
    text = f"could not start: [{code}] {e.strerror}"
    program = str(cmd[0])
    if cwd and not os.path.isdir(cwd):
        return f"{text}: {str(cwd)!r}"
    if re.fullmatch(r"[\w.+/\\:~-]+", program):
        return f"{text}: {program!r}"
    if e.errno in (errno.ENOENT, errno.ENAMETOOLONG):
        if re.match(r"[A-Za-z_]\w*=", program):
            return text + "; to set a variable, use: -- env NAME=value command"
        if len(cmd) == 1:
            return text + '; the command came as one argument: pass each word separately, or use: -- bash -c "..."'
    return text + " (program name not shown)"


def _run(name: str) -> int:
    """The watcher: runs the command and records its rc."""
    folder = _folder(name)
    st = _read(folder / "status.json", WATCHER_RETRY_S)
    cmd = st["cmd"]
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    env.pop(_NO_DETACH_ENV, None)
    delay = env.pop(_WATCHER_DELAY_ENV, None)
    if delay:
        time.sleep(float(delay))
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    st.update(state="running", pid=os.getpid(), born=born(os.getpid()), started=_now())
    with open(folder / "log.txt", "ab") as log:
        # Not the command: --status prints the end of the log, and a command line can carry a token.
        log.write(f"=== {_now()} . started\n".encode("utf-8"))
        log.flush()
        try:
            cmd, env = strip_env_prefix(cmd, env)
            cmd = resolve_on_path(cmd, env)
            p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 cwd=st.get("cwd") or None, env=env, creationflags=no_window,
                                 start_new_session=os.name != "nt" and not _no_detach())  # own group, for --stop
        except OSError as e:
            reason = _start_error(e, cmd, st.get("cwd"))
            log.write(f"{reason}\n".encode("utf-8"))
            st.update(state="failed", rc=None, ended=_now(), reason=reason)
            _write(folder / "status.json", st, WATCHER_RETRY_S)
            return RC_FAILED
        job = _job_for(p) if st.get("max_hours") or st.get("max_log_mb") else None
        st.update(child_pid=p.pid, child_born=born(p.pid))
        _write(folder / "status.json", st, WATCHER_RETRY_S)
        rc, reason = _wait_within_limits(p, log, st, job)
        if reason:
            log.write(f"\n=== {_now()} . {reason}\n".encode("utf-8"))
    st.update(state="finished" if rc == 0 else "failed", rc=rc, ended=_now())
    if reason:
        st["reason"] = reason
    _write(folder / "status.json", st, WATCHER_RETRY_S)
    return RC_FINISHED if rc == 0 else RC_FAILED


def launch(name: str, cmd: list, cwd=None, quiet: bool = False, max_hours=None, max_log_mb=None) -> int:
    folder = _folder(name)
    try:
        old = _read(folder / "status.json")
    except StatusUnreadable as e:
        print(f"  '{name}' exists, but its status file could not be read now, so it may be running; "
              f"nothing launched ({e})")
        return RC_USAGE
    if old.get("state") in ("launching", "running") and _watcher_alive(old):
        print(f"  '{name}' is already running (pid {old.get('pid')}); nothing launched")
        return RC_USAGE
    if old.get("state") != "finished" and same_process(old.get("child_pid"), old.get("child_born")):
        print(f"  the command of '{name}' is still running (pid {old.get('child_pid')}); nothing "
              f"launched. Stop it with --stop {name}")
        return RC_USAGE
    confirm_s = _confirm_s()
    folder.mkdir(parents=True, exist_ok=True)
    _write(folder / "status.json", {"name": name, "state": "launching", "cmd": list(cmd), "rc": None,
                                    "cwd": str(pathlib.Path(cwd or os.getcwd()).resolve()),
                                    "launched": _now(), "log": str(folder / "log.txt"),
                                    "max_hours": max_hours, "max_log_mb": max_log_mb})
    me = [sys.executable, str(pathlib.Path(__file__).resolve())]
    if _no_detach():  # negative control: plain child, blocks the launcher
        return _run(name)
    # double launch: the starter brings the watcher up detached and exits; the watcher is orphaned
    r = subprocess.run(me + ["--_start", name], capture_output=True, text=True, timeout=60,
                       creationflags=detached_flags(), env=dict(os.environ, RUN_DETACHED_HOME=str(base_dir())))
    if r.returncode != 0:
        print(f"  starter failed rc={r.returncode}: {(r.stderr or r.stdout)[-400:]}")
        return RC_FAILED
    limit = time.time() + confirm_s
    while True:  # confirm the watcher wrote its pid; do not claim victory on Popen
        try:
            st = _read(folder / "status.json")
        except StatusUnreadable:
            st = {}
        if st.get("pid"):
            if st.get("state") == "failed" and not st.get("child_pid"):
                if not quiet:
                    print(f"  '{name}' {st['reason']}")
                return RC_FAILED
            if not quiet:
                print(f"  launched detached . '{name}' . watcher pid {st['pid']} . log {st['log']}")
                print(f"  check: --status {name}   wait: --wait {name} --timeout SECONDS")
            return RC_FINISHED
        if time.time() >= limit:
            break
        time.sleep(0.2)
    print(f"  watcher did not record its pid within {confirm_s:.0f} s; see {folder / 'log.txt'}")
    return RC_FAILED


def _start(name: str) -> int:
    me = [sys.executable, str(pathlib.Path(__file__).resolve()), "--_run", name]
    with open(_folder(name) / "log.txt", "ab") as log:  # the watcher's own traceback lands in the log
        popen_detached(me, stdout=log, stderr=log)
    return 0


def status(name: str) -> dict:
    """Status, checking the watcher process: 'running' with a dead watcher becomes 'failed'.
    {} = no such job."""
    try:
        return _status(name)
    except StatusUnreadable as e:
        return _unreadable(name, e)


def _status(name: str) -> dict:
    folder = _folder(name)
    st = _read(folder / "status.json")
    if not st:
        return {}
    if st.get("state") in ("running", "orphaned") and not _watcher_alive(st):
        # Re-read: between the first read and the check the watcher may have written 'finished'.
        latest = _read(folder / "status.json") or st
        if (latest.get("pid"), latest.get("born")) != (st.get("pid"), st.get("born")):
            return latest  # a different watcher took over
        st = latest
        if st.get("state") in ("running", "orphaned"):
            if same_process(st.get("child_pid"), st.get("child_born")):
                st.update(state="orphaned",
                          reason=f"the watcher is gone but the command (pid {st['child_pid']}) is still "
                                 f"running; no rc will be recorded. Stop it with --stop {name}")
            else:
                st.update(state="failed", ended=_now(),
                          reason="the watcher vanished without recording an rc (killed or machine rebooted)")
            try:
                _write(folder / "status.json", st)
            except PermissionError:
                pass  # the next call works it out again
    return st


def rc_of(st: dict) -> int:
    if not st:
        return RC_USAGE
    return {"finished": RC_FINISHED, "failed": RC_FAILED}.get(st.get("state"), RC_RUNNING)


def _positive(text: str) -> float:
    try:
        n = float(text)
    except ValueError:
        n = 0.0
    if not (math.isfinite(n) and n > 0):
        raise argparse.ArgumentTypeError(f"must be a number above 0, not {text!r}")
    return n


def _confirm_s() -> float:
    value = os.environ.get("RUN_DETACHED_CONFIRM_S")
    if value is not None:
        try:
            return _positive(value)
        except argparse.ArgumentTypeError:
            print(f"  invalid RUN_DETACHED_CONFIRM_S={value!a}; using {CONFIRM_S:g} s", file=sys.stderr)
    return CONFIRM_S


def _log_size(st: dict) -> str:
    try:
        n = os.path.getsize(st["log"])
    except (KeyError, OSError):
        return "-"
    return f"{n / 1e6:.1f}MB" if n >= 1e6 else f"{n / 1e3:.1f}kB"


def _json_status(st: dict):
    if not st:
        return None
    try:
        log_bytes = os.path.getsize(st["log"])
    except (KeyError, OSError, TypeError):
        log_bytes = None
    return {
        "name": st.get("name"),
        "state": st.get("state"),
        "rc": st.get("rc"),
        "started": st.get("started") or st.get("launched"),
        "ended": st.get("ended"),
        "reason": st.get("reason"),
        "log": st.get("log"),
        "log_bytes": log_bytes,
    }


def _log_tail(path: pathlib.Path, count: int) -> list:
    """Read backwards, capped at 256 KiB even for a single unterminated line."""
    with path.open("rb") as log:
        pos = log.seek(0, os.SEEK_END)
        start = max(0, pos - 256 * 1024)
        data = b""
        lines = []
        # The first line may be partial. Keep one extra unless we reach the start.
        while pos > start and len(lines) <= count:
            size = min(pos - start, max(8192, len(data)))
            pos -= size
            log.seek(pos)
            data = log.read(size) + data
            # Decode together so a UTF-8 character or CRLF can straddle two blocks.
            lines = data.decode("utf-8", errors="replace").splitlines()
    if pos and 0 < len(lines) <= count:
        lines[0] = "..." + lines[0]
    return lines[-count:]


def show(st: dict, tail: int = 5) -> None:
    if not st:
        print("  unknown name")
        return
    print(f"  {st.get('name')}: {str(st.get('state')).upper()} rc={st.get('rc')} . "
          f"start {st.get('started') or st.get('launched')} . end {st.get('ended') or '-'}"
          + (f" . {st['reason']}" if st.get("reason") else ""))
    try:
        for ln in _log_tail(pathlib.Path(st["log"]), tail):
            print("    | " + ln[:200])
    except Exception:
        pass


def wait(name: str, timeout: float, quiet: bool = False) -> int:
    """Wait until the command ends or the timeout passes. The timeout is HARD: an agent that
    waits in slices relies on it to stay inside its prompt-cache window. The loop reads only
    status.json (cheap) and checks the watcher process at most every 30 s, and only with >= 50 s
    left, because the process check can be slow under load."""
    end = time.time() + max(0.0, timeout)
    folder = _folder(name)
    last_check = 0.0
    while True:
        now = time.time()
        if now - last_check >= 30.0 and end - now >= 50.0:
            st = status(name)
            last_check = time.time()
        else:
            try:
                st = _read(folder / "status.json", min(READ_RETRY_S, max(0.2, end - now)))
            except StatusUnreadable as e:
                st = _unreadable(name, e)
            if st.get("state") == "orphaned" and end - now >= 50.0:
                st = status(name)
        if not st or st.get("state") in ("finished", "failed") or time.time() >= end:
            if not quiet:
                show(st)
            return rc_of(st)
        time.sleep(min(2.0, max(0.1, end - time.time())))


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = []
    if "--" in argv:
        i = argv.index("--")
        argv, cmd = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(prog="run_detached",
                                 description="Run a long command detached, with status in a file.")
    # One action per call. A permission rule such as `... --status *` must not also let
    # `--status x --launch y -- anything` through.
    act = ap.add_mutually_exclusive_group()
    act.add_argument("--launch", metavar="NAME", help="launch the command given after --")
    act.add_argument("--status", metavar="NAME", help="show state, rc and the log tail")
    act.add_argument("--wait", metavar="NAME", help="wait until NAME ends or --timeout passes")
    act.add_argument("--list", action="store_true", help="list known jobs")
    act.add_argument("--stop", metavar="NAME", help="kill the job and everything its command started")
    act.add_argument("--_start", metavar="NAME", help=argparse.SUPPRESS)
    act.add_argument("--_run", metavar="NAME", help=argparse.SUPPRESS)
    ap.add_argument("--cwd", help="working directory for the command (default: current)")
    ap.add_argument("--max-hours", type=_positive, metavar="H", help="with --launch: kill the command after H hours")
    ap.add_argument("--max-log-mb", type=_positive, metavar="MB",
                    help="with --launch: kill the command once it has written MB megabytes to the log")
    ap.add_argument("--timeout", type=float, default=270.0, help="seconds for --wait (default 270)")
    ap.add_argument("--json", action="store_true",
                    help="with --status or --list: output JSON without the command line")
    ap.add_argument("--version", action="version", version=__version__)
    a = ap.parse_args(argv)
    if a.json and not (a.status or a.list):
        ap.error("--json only goes with --status or --list")
    if not a.launch and (cmd or a.max_hours or a.max_log_mb):
        ap.error("--max-hours, --max-log-mb and a command after -- only go with --launch")
    if a._start:
        return _start(a._start)
    if a._run:
        return _run(a._run)
    if a.launch:
        if not cmd:
            print("  missing the command after --")
            return RC_USAGE
        return launch(a.launch, cmd, a.cwd, max_hours=a.max_hours, max_log_mb=a.max_log_mb)
    if a.stop:
        return stop(a.stop)
    if a.status:
        st = status(a.status)
        if a.json:
            print(json.dumps(_json_status(st), ensure_ascii=False))
        else:
            show(st)
        return rc_of(st)
    if a.wait:
        return wait(a.wait, a.timeout)
    if a.list:
        base = base_dir()
        paths = sorted(base.glob("*/status.json")) if base.exists() else []
        if a.json:
            print(json.dumps([_json_status(status(p.parent.name) or {"name": p.parent.name}) for p in paths], ensure_ascii=False))
        else:
            for p in paths:
                st = status(p.parent.name)
                print(f"  {p.parent.name:24s} {str(st.get('state', '?')):9s} rc={st.get('rc')} "
                      f"start={st.get('started') or st.get('launched') or '-'} end={st.get('ended') or '-'} "
                      f"log={_log_size(st)}")
        return 0
    ap.print_help()
    return RC_USAGE


if __name__ == "__main__":
    sys.exit(main())
