# Changelog

0.3.0: see the [release notes](https://github.com/Marcello00921/cc-run-detached/releases/tag/v0.3.0). Before that: the commit history.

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
