# Changelog

0.3.0: see the [release notes](https://github.com/Marcello00921/cc-run-detached/releases/tag/v0.3.0). Before that: the commit history.

## Unreleased

Fixed:

- After a reboot or a crash, a dead job could stay `RUNNING`, and `--launch` refused to start it again, if the
  system gave the PID of its watcher to another process. Both now compare the creation time of that process
  with the saved one, by @Aditya27-02 (#4).
- On Linux the saved creation time was a date that `ps` works out from the system clock. When the clock was
  corrected, `--stop` did not recognize a live job. It is now the boot and the clock tick in which the process
  started. Jobs started by an older version are still recognized.
- A bad `RUN_DETACHED_CONFIRM_S`, such as `2m`, no longer breaks `--status`, `--list`, `--wait` and `--stop`.
  `--launch` says so in one line and waits the default 120 s, by @Hardik-droid (#7).

## 0.4.0

Added:

- `--json` for `--status` and `--list`, by @mrfentmen (#2). `--status NAME --json` prints one object and
  `--list --json` an array, with the keys `name`, `state`, `rc`, `started`, `ended`, `reason`, `log` and
  `log_bytes`. The command line and the log tail are left out. Exit codes are the same as without `--json`.

## 0.3.2

Fixed:

- `--status` and `--wait` could print the command, with any token in it. On macOS and Linux this happened in
  the reason of a command that did not start, if the whole command was passed as one argument
  (`-- "curl -H 'Authorization: ...' url"`) or began with `NAME=value`. On every system it happened through
  the first line of `log.txt`, when the log was short enough for `--status` to show that line. The reason and
  the log no longer carry the command. It is still stored in `status.json` (field `cmd`).
- Logs and status files written by an older version are not changed. If a token went into one, delete the
  job's folder and replace the token.

Changed:

- The reason of a command that did not start says what to do in those two cases. On Windows it now names
  the program that was not found.

## 0.3.1

Fixed, Windows only:

- `--wait` and `--status` could answer "unknown name" (exit code 2) for a job that exists, if they read
  `status.json` in the moment the watcher replaced it. They now try again for up to 2 s. A name that does
  not exist is still answered at once.
- `--launch` made the same mistake, so it could start a second copy of a running job.
- If another program kept `status.json` open for more than 5 s when the command ended, the exit code was
  lost and the job was reported as failed. The watcher now tries for up to 60 s.

Changed:

- New state `unreadable`, for a status file that still cannot be read after those tries. `--status` and
  `--wait` return 4 (ask again), `--launch` starts nothing (2) and `--stop` stops nothing (3).

Tests:

- Each test stops the jobs it started and deletes its folder, also when it fails. If something is still
  running or in use, the test fails.
