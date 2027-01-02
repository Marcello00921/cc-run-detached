# cc-run-detached

[![tests](https://github.com/Marcello00921/cc-run-detached/actions/workflows/tests.yml/badge.svg)](https://github.com/Marcello00921/cc-run-detached/actions/workflows/tests.yml)

**Long jobs that outlive the agent that started them, and that the next agent can still find.**
A Claude Code plugin, or one Python file for any coding agent. Each job keeps a name, a state, an exit
code and a log.

Install it inside Claude Code 2.1.275 or later (needs `python` on your PATH):

```
/plugin install cc-run-detached --marketplace Marcello00921/cc-run-detached
```

Then start a new session and ask in your own words: *"Run the full test suite and keep it going after I close
this."* In any later session: *"Is it still running?"*

![Two Claude Code sessions. The first starts a training job and ends at 19:13:17. The job keeps running. A second session, asked "Is the training already running? How far is it?", finds the job by name and answers: epoch 3 of 9. The job finishes at 19:15:45 with exit code 0.](docs/two-sessions.png)

A real run on Windows 11 with a small test script; the replies are shortened.

| without it | with it |
|---|---|
| in unattended runs, a background command is stopped at 30 minutes by default and 2 hours at most | the job keeps running; the agent checks it with short calls |
| a job cut off half way leaves no exit code | `finished` or `failed`, with the exit code |
| a job detached with `nohup` has no name, so the next agent may start a second copy | `--list` shows it, and the same name refuses a second copy while the first one is running |
| a job stuck in a crash loop fills the disk until somebody looks | `--max-log-mb` and `--max-hours` stop it and record why |

It does not survive a reboot, and nothing announces the end of a job: somebody has to ask.

## Without the plugin

One file, Python 3.8+, no dependencies. To try it in an empty folder:

```sh
curl -fsSL -o run_detached.py https://raw.githubusercontent.com/Marcello00921/cc-run-detached/main/run_detached.py
python run_detached.py --launch demo -- python -c "import time; time.sleep(20); print('done')"
python run_detached.py --list
python run_detached.py --wait demo --timeout 60
```

On Windows PowerShell type `curl.exe` instead of `curl`. If your system only has `python3`, use that name.

To keep it in a project, save it as `tools/run_detached.py` and tell the agent about it in `CLAUDE.md` or
`AGENTS.md`:

```markdown
## Long commands
Anything that may take more than a few minutes (builds, renders, full test suites):
- look first with `python tools/run_detached.py --list`: it may already be running;
- start it with `python tools/run_detached.py --launch <name> --max-hours 6 --max-log-mb 200 -- <command>`;
- check it with `--wait <name> --timeout 100`, repeated, instead of one long blocking call;
- read `--status <name>` for the exit code and the tail of the log.
```

## Permissions

The plugin's skill lets Claude look at jobs (`--list`, `--status`, `--wait`) without asking each time. Starting
or stopping one still asks. In `claude -p` nobody can answer, so allow the skill up front:

```sh
claude -p "Is the training still running?" --allowedTools "Skill(cc-run-detached:long-job)"
```

To let an unattended run start jobs too, add `"Bash(python * --launch *)"`. **That rule allows any command**,
because `--launch` runs whatever follows `--`. The same goes for a rule on the whole script, such as
`Bash(python tools/run_detached.py *)`. To allow only the reading part of the single file, in
`.claude/settings.json`:

```json
{
  "permissions": {
    "allow": [
      "Bash(python tools/run_detached.py --list)",
      "Bash(python tools/run_detached.py --status *)",
      "Bash(python tools/run_detached.py --wait *)"
    ]
  }
}
```

One call takes one action, so `--status x --launch y -- command` is refused and cannot pass through those rules.

## Limits for a job that never ends

`RUNNING` means that the command has not exited, not that it is making progress. A supervisor whose workers
fail on startup can restart them for days. Both limits are optional, and set for each job:

```sh
python run_detached.py --launch train --max-hours 12 --max-log-mb 500 -- python train.py
```

- `--max-log-mb` counts what this run wrote, not what an older run with the same name left in the log.
- Over a limit, the command and what it started are killed, `--status` says `FAILED` (exit code 3) and gives
  the reason. On macOS / Linux a process that started its own session is not reached.
- The watcher checks twice a second, so a very fast writer can go past the limit by what it writes in that time.
- The limits stop working if the watcher itself is killed (see
  [below](#when-the-watcher-dies-and-the-command-does-not)).
- `--list` shows the start time and the log size of every job, so a job without limits is easier to notice.

## Why the time limit matters

In unattended runs (`claude -p`, the Agent SDK, CI, cloud sessions), Claude Code stops background
shell commands (`run_in_background`) at a time limit: 30 minutes by default (10 in a `-p` run with a
text prompt), 2 hours at most, with the notice `Background command "..." was stopped after reaching
its background time limit`. Interactive local sessions have no such limit since v2.1.288. In any
session, a command started by a foreground subagent stops when that subagent finishes. Renders, long
test series and builds outlive those limits and are cut off mid-way, **with no exit code**. Guide to
the limits and the two variables that raise them:
[Claude Code background command time limit](https://marcellozamproni.com/claude-code-background-command-time-limit/).
A plain `nohup` / `start` is not enough on Windows, where a tree kill (`taskkill /T`, which is what tools
like `tree-kill` do) still reaches a direct child.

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

## Usage

```sh
python run_detached.py --launch build -- npm run build      # returns at once
python run_detached.py --status build                       # state, rc, last 5 log lines
python run_detached.py --status build --json                # one JSON object
python run_detached.py --wait build --timeout 270           # blocks at most 270 s
python run_detached.py --list
python run_detached.py --list --json                        # a JSON array
python run_detached.py --stop build                         # kill the job and what it started
python run_detached.py --launch e2e --cwd ./app -- pytest -x
```

`--launch` returns 0 as soon as the watcher confirms the command started, even if the command
immediately exits with an error. Use `--status` or `--wait` to check the result. If the command
cannot start, `--launch` prints the reason and returns 3. You can retry with the same name.

| exit code of `--status` / `--wait` | meaning |
|---|---|
| 0 | finished, command exit code 0 |
| 3 | failed (command exit code != 0, stopped at a limit, or the watcher vanished) |
| 4 | still running (the `--timeout` passed), `orphaned`: watcher gone, command alive, or `unreadable`: the job exists, but its status file could not be read now, so ask again |
| 2 | unknown name or usage error |

`--status NAME --json` prints an object with exactly the keys `name`, `state`, `rc`, `started`, `ended`,
`reason`, `log`, and `log_bytes`. Unknown values are `null`; `started` falls back to the launch time, and
`log_bytes` is the log size in bytes. An unknown name prints `null` with the usual exit code 2.
`--list --json` prints the same objects in text order, or `[]` when there are no jobs. JSON output omits
the command line and log tail, so tokens in them are not exposed. `--json` is valid only with `--status`
or `--list`; using it with `--launch`, `--stop`, or `--wait` is a usage error (exit code 2) and starts
nothing. Text output and exit codes are otherwise unchanged.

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

## Platform notes

- Tested on Windows 11 (Python 3.8 and 3.13) and Ubuntu (Python 3.14). CI runs the suite
  on Linux and Windows (Python 3.10 and 3.13) and on macOS (Python 3.13). On POSIX the survival
  test really depends on `start_new_session`: with it turned off, the job dies with the tree
  and the test fails.
- On Windows, the liveness check uses `tasklist` and requires the watcher to be a `python`
  process, because PIDs get reused. Under heavy load a failing `tasklist` counts as "alive",
  so a dead watcher can take up to about 30 s longer to be reported.
- Windows can refuse to open `status.json` in the moment the watcher replaces it. The script tries again for
  up to 2 s, and does not answer "unknown name" for a job that exists (0.3.1).
- The command is stored as you typed it in `status.json` (field `cmd`), because the watcher reads it from
  there. `--status`, `--wait`, `--list` and the lines this tool adds to `log.txt` do not show it (0.3.2), but
  what the command itself prints goes to the log. Keep tokens in environment variables, not in the command.
- On Windows the command is looked up on PATH, as your shell does (0.3.0), so
  `--launch build -- npm run build` works (npm is `npm.cmd`) and `bash` is the one from Git when it comes
  first on PATH. The command still runs without a shell: for pipes or `&&`, use `-- bash -c "..."`.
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
it down. That proves the survival test can fail. The limits are tested on a real crash loop, and a job
that keeps writing without a limit is the control. Each test stops the jobs it started and deletes its
folder, also when it fails.

## License

MIT, see [LICENSE](LICENSE).
