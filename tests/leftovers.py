# -*- coding: utf-8 -*-
"""Stop every job a test started and delete its folder, also when the test failed half way."""
import contextlib
import io
import json
import pathlib
import shutil
import time

import run_detached as rd


def _state(folder: pathlib.Path) -> dict:
    for _ in range(100):  # the watcher may be replacing the file
        try:
            return json.loads((folder / "status.json").read_text(encoding="utf-8"))
        except PermissionError:
            time.sleep(0.05)
        except (OSError, ValueError):
            break
    return {}


def _stop_all(home: str) -> None:
    for folder in [p for p in pathlib.Path(home).glob("*") if p.is_dir()]:
        end = time.time() + 120
        while _state(folder).get("state") == "launching" and time.time() < end:
            time.sleep(0.2)  # a watcher that is still starting would run the command after this cleanup
        if _state(folder):
            with contextlib.redirect_stdout(io.StringIO()):
                rd.stop(folder.name)


def clean(home: str) -> None:
    """Raises AssertionError if something is still there afterwards."""
    end = time.time() + 30
    while pathlib.Path(home).exists():  # Windows keeps an open log.txt, so this also finds a live writer
        _stop_all(home)
        shutil.rmtree(home, ignore_errors=True)
        if time.time() > end and pathlib.Path(home).exists():
            raise AssertionError("still in use after the test: %s" % [str(p) for p in pathlib.Path(home).rglob("*")])
        time.sleep(0.1)
