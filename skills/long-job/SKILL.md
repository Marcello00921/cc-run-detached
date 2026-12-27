---
name: long-job
description: Start, find, check or stop a long command that must keep running after this turn, this subagent or this session ends. Use for builds, renders, training, migrations, full test suites or downloads that may take more than about 10 minutes, for "keep this running", "run it overnight" or "in the background", and before starting such a job again, to see whether one is already running.
allowed-tools: Bash(python "${CLAUDE_PLUGIN_ROOT}/run_detached.py" --list) Bash(python "${CLAUDE_PLUGIN_ROOT}/run_detached.py" --status *) Bash(python "${CLAUDE_PLUGIN_ROOT}/run_detached.py" --wait *) Bash(python3 "${CLAUDE_PLUGIN_ROOT}/run_detached.py" --list) Bash(python3 "${CLAUDE_PLUGIN_ROOT}/run_detached.py" --status *) Bash(python3 "${CLAUDE_PLUGIN_ROOT}/run_detached.py" --wait *)
---

# Long jobs

A background shell command can be stopped at a time limit or with the agent that started it, and then
leaves no exit code. This script starts the command detached and keeps its name, state, exit code and log
on disk, where any later session can read them.

If `python` is not found, use `python3` in every command below. Run each command alone, without `; echo $?`
or a variable for the path: the state is in the output, and a combined command needs a new permission.

1. **Look first.** Another session may have started the same job:

   ```sh
   python "${CLAUDE_PLUGIN_ROOT}/run_detached.py" --list
   ```

2. **Start it** in the foreground (the call returns in about a second), with a name that says what it is
   and both limits. Set them well above what the job should need:

   ```sh
   python "${CLAUDE_PLUGIN_ROOT}/run_detached.py" --launch NAME --max-hours 6 --max-log-mb 200 -- COMMAND ARGS
   ```

   The command runs without a shell. For pipes, `&&`, or `.cmd` tools such as npm on Windows, wrap it:
   `-- bash -c "npm ci && npm test"`.

3. **Check it soon after the start**, so that a job that fails at once is not reported as running:

   ```sh
   python "${CLAUDE_PLUGIN_ROOT}/run_detached.py" --wait NAME --timeout 20
   ```

   Later, use `--wait NAME --timeout 100`, repeated if needed, or `--status NAME`. Below 120 seconds the call
   fits the default limit of the Bash tool. Read the last log lines too: `RUNNING` only means that the command
   has not exited, not that it is making progress.

4. **Stop it** with `--stop NAME`, only if the user asked or this session started it.

| exit code of `--status` and `--wait` | meaning |
|---|---|
| 0 | finished, and the command returned 0 |
| 3 | failed, or stopped at a limit. The output says which |
| 4 | still running, or `UNREADABLE`: the job exists, ask again |
| 2 | unknown name or wrong usage |

Tell the user the job's name, and say it is done only after exit code 0. If you end the turn while it runs,
say that it is still running and that nothing will announce the end by itself.
