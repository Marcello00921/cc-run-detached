"""Decide whether a finished CI run should get its failed jobs re-run.

GitHub-hosted macOS runners are capacity-limited. A macOS job can wait in the
queue and be cancelled by GitHub about 15 minutes later with no runner and no
steps ("The job was not acquired by Runner of type hosted even after multiple
attempts"). That is not a test result, so the run is worth one more try.

Prints "rerun" only when all of these hold, "skip" otherwise:
  * at least one job was cancelled with no runner and no steps;
  * no job failed (a real failure stays red; a re-run would only hide it);
  * the run's commit is still the tip of its branch (a job cancelled because a
    newer push superseded it looks the same, and must not be re-run).

Usage: runner_not_acquired.py JOBS_JSON RUN_HEAD_SHA BRANCH_TIP_SHA
JOBS_JSON is the body of GET /repos/{owner}/{repo}/actions/runs/{id}/jobs.
Exits 2 on unreadable input, so the workflow step fails loudly instead of
silently skipping.
"""
import json
import sys


def not_acquired(job):
    return (
        job.get("conclusion") == "cancelled"
        and not job.get("steps")
        and not job.get("runner_name")
    )


def decide(jobs, head_sha, tip_sha):
    if not head_sha or head_sha != tip_sha:
        return "skip"
    if any(job.get("conclusion") == "failure" for job in jobs):
        return "skip"
    if any(not_acquired(job) for job in jobs):
        return "rerun"
    return "skip"


def main(argv):
    if len(argv) != 4:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        with open(argv[1], encoding="utf-8") as fh:
            jobs = json.load(fh)["jobs"]
    except (OSError, ValueError, KeyError) as exc:
        print(f"cannot read jobs from {argv[1]}: {exc}", file=sys.stderr)
        return 2
    print(decide(jobs, argv[2], argv[3]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
