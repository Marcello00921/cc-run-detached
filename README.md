# cc-run-detached

[![tests](https://github.com/Marcello00921/cc-run-detached/actions/workflows/tests.yml/badge.svg)](https://github.com/Marcello00921/cc-run-detached/actions/workflows/tests.yml)

Run a long command **fully detached** from an AI coding agent's shell, with its state in a file,
so the agent can check on it with short calls instead of a long blocking wait.

## The problem

In unattended runs (`claude -p`, the Agent SDK, CI, cloud sessions), Claude Code stops background
shell commands (`run_in_background`) at a time limit: 30 minutes by default (10 in a `-p` run with a
text prompt), 2 hours at most, with the notice `Background command "..." was stopped after reaching
its background time limit`. Interactive local sessions have no such limit since v2.1.288. In any
session, a command started by a foreground subagent stops when that subagent finishes. Renders, long
test series and builds outlive those limits and are cut off mid-way, **with no exit code**. Guide to
the limits and the two variables that raise them:
[Claude Code background command time limit](https://marcello00921.github.io/claude-code-background-command-time-limit/). A plain `nohup` / `start` is not enough on Windows, where a tree
kill (`taskkill /T`, which is what tools like `tree-kill` do) still reaches a direct child.

Long blocking waits have a second cost. While the agent sits in one long tool call, its prompt
cache can expire, and the next request pays for a full cache rewrite.

## How it works

- **Double launch:** `--launch` starts a short-lived starter, which starts the watcher
  detached and exits at once. The watcher is orphaned, so a tree kill of the launcher does
  not reach it.
- **Windows:** the watcher has no console (`DETACHED_PROCESS` plus `CREATE_NEW_PROCESS_GROUP`)
  and tries to leave the parent's job object (`CREATE_BREAKAWAY_FROM_JOB`, falling back if the
  job forbids it). The command runs with `CREATE_NO_WINDOW`, so no console window pops up.
- **macOS / Linux:** the watcher starts in a new session (`setsid`).
- The watcher runs the command, sends stdout and stderr to `log.txt`, and writes
  `status.json`: `launching -> running -> finished | failed`, with the exit code. If the watcher
  is killed or the machine reboots, the next `--status` reports `failed` and gives the reason.

## Install

Python 3.8+ and the standard library only. From your project's root, no clone needed:

```sh
curl -fsSL --create-dirs -o tools/run_detached.py https://raw.githubusercontent.com/Marcello00921/cc-run-detached/main/run_detached.py
python tools/run_detached.py --version
```

On Windows PowerShell type `curl.exe` instead of `curl`, and use `python3` instead of `python` if
that is the name of the interpreter on your system. Any other folder works too: the script has no
dependencies besides itself.

## Usage

```sh
python run_detached.py --launch build -- npm run build      # returns at once
python run_detached.py --status build                       # state, rc, last 5 log lines
python run_detached.py --wait build --timeout 270           # blocks at most 270 s
python run_detached.py --list
python run_detached.py --stop build                         # kill the job and what it started
python run_detached.py --launch e2e --cwd ./app -- pytest -x
```

| exit code of `--status` / `--wait` | meaning |
|---|---|
| 0 | finished, command exit code 0 |
| 3 | failed (command exit code != 0, or the watcher vanished) |
| 4 | still running (the `--timeout` passed), or `orphaned`: watcher gone, command alive |
| 2 | unknown name or usage error |

The `--timeout` is hard. The loop reads only `status.json` and checks the watcher process at most
every 30 s, so an agent waiting in slices of about 270 s stays inside a 5-minute prompt-cache
window.

State goes to `$RUN_DETACHED_HOME`, or by default to `%LOCALAPPDATA%\run-detached` on Windows
and `$XDG_CACHE_HOME/run-detached` (`~/.cache/run-detached`) elsewhere.

`--launch` waits up to 120 s for the watcher to record its pid before it reports a failure
(`RUN_DETACHED_CONFIRM_S` changes it). On a starved machine a low-priority Python process can
take more than 10 s just to start, and a shorter window reported a running command as failed.

## When the watcher dies and the command does not

Killing one process does not always take the others with it. If only the watcher is killed, the
command keeps running: `--status` reports `ORPHANED` with the command's pid (exit code 4, not a
failure), `--launch` with the same name refuses to start a second copy, and `--stop` kills it.

`--stop` and the orphan check compare the process creation time, not only the pid, so a pid the OS
has reused is never killed. `--stop` exits with 0 when nothing is left running, 3 if something
could not be killed, 2 for an unknown name. It does not reach a grandchild whose parent already
exited (Windows), or a process that started its own session (macOS / Linux). Jobs started by 0.1.x
have no recorded creation time, so `--stop` leaves them alone.

## Example

A real run on Windows 11 (Python 3.13): a 20-second job that prints a line every 4 s, then a
job that fails. Paths shortened to `<home>`.

```text
$ python run_detached.py --launch demo -- python -c "import time;[print('step',i,flush=True) or time.sleep(4) for i in range(5)]"
  launched detached . 'demo' . watcher pid 16732 . log <home>\demo\log.txt
  check: --status demo   wait: --wait demo --timeout SECONDS
# returned in 0.54 s

$ python run_detached.py --wait demo --timeout 3          # exit code 4: still running
  demo: RUNNING rc=None . start 2026-11-25 09:34:55 . end -
    | step 0

$ python run_detached.py --wait demo --timeout 60         # exit code 0
  demo: FINISHED rc=0 . start 2026-11-25 09:34:55 . end 2026-11-25 09:35:15
    | step 0
    | step 1
    | step 2
    | step 3
    | step 4

$ python run_detached.py --launch fail -- python -c "import sys;print('boom');sys.exit(7)"
$ python run_detached.py --wait fail --timeout 30         # exit code 3
  fail: FAILED rc=7 . start 2026-11-25 09:35:16 . end 2026-11-25 09:35:16
    | boom
```

The agent's shell was free for the whole 20 s, and the command's own exit code (7) is kept
next to the tool's exit code (3), so a failure is never reported as "done".

## Using it with Claude Code

Allow the tool in `.claude/settings.json`, so the agent does not stop for a permission prompt
on every status check:

```json
{
  "permissions": {
    "allow": [
      "Bash(python tools/run_detached.py:*)"
    ]
  }
}
```

Then tell the agent in `CLAUDE.md` how to use it:

```markdown
## Long commands
Anything that may take more than a few minutes (builds, renders, full test suites):
- start it with `python tools/run_detached.py --launch <name> -- <command>`;
- check it with `--wait <name> --timeout 270`, repeated, instead of one long blocking call;
- read `--status <name>` for the exit code and the tail of the log.
```

## Platform notes

- Tested on Windows 11 (Python 3.13) and Ubuntu (Python 3.14, all 16 tests). CI runs the suite
  on Linux and Windows (Python 3.10 and 3.13) and on macOS (Python 3.13). On POSIX the survival
  test really depends on `start_new_session`: with it turned off, the job dies with the tree
  and the test fails.
- On Windows, the liveness check uses `tasklist` and requires the watcher to be a `python`
  process, because PIDs get reused. Under heavy load a failing `tasklist` counts as "alive",
  so a dead watcher can take up to about 30 s longer to be reported.
- A leading `env [-u NAME] NAME=value ...` is applied by the watcher itself (0.1.2), so
  `--launch job -- env FOO=1 make` also works when no `env` executable is on PATH (PowerShell,
  cmd, Task Scheduler). Without it the command failed with `WinError 2` before it started.
  Options other than `-u` (such as `-i`) are passed to the real `env` unchanged.
- If a job object forbids breakaway, the watcher still starts. It survives a tree kill, but not
  the closing of that job.

## Tests

```sh
python -m unittest -v
```

The suite includes a survival test: a launcher process starts a job, its whole process tree is
killed, and the job must still finish with rc 0. It also has a negative control:
with `RUN_DETACHED_NO_DETACH=1` the command runs as a plain child, and the same kill must take
it down. That proves the survival test can fail.

## License

MIT, see [LICENSE](LICENSE).
