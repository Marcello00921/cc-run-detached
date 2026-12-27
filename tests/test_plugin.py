# -*- coding: utf-8 -*-
"""The plugin install path: the manifests agree, and every command the skill teaches is one the script accepts."""
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import run_detached as rd  # noqa: E402
from tests import leftovers  # noqa: E402

SKILL = (ROOT / "skills" / "long-job" / "SKILL.md").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
SCRIPT = '"${CLAUDE_PLUGIN_ROOT}/run_detached.py"'


def load(name):
    return json.loads((ROOT / ".claude-plugin" / name).read_text(encoding="utf-8"))


class PluginTest(unittest.TestCase):
    def test_manifests_and_script_agree(self):
        plugin, entry = load("plugin.json"), load("marketplace.json")["plugins"][0]
        self.assertEqual(entry["name"], plugin["name"])
        self.assertEqual(entry["source"], "./")
        self.assertEqual(plugin["version"], rd.__version__)
        self.assertIn("/plugin install %s --marketplace Marcello00921/cc-run-detached" % plugin["name"], README)

    def test_skill_does_not_preapprove_running_commands(self):
        """`--launch` runs anything and `--stop` kills: both must still go through a permission prompt."""
        rules = re.search(r"^allowed-tools: (.*)$", SKILL, re.M).group(1)
        found = re.findall(r"Bash\((python3?) %s (--\w+)( \*)?\)" % re.escape(SCRIPT), rules)
        self.assertEqual(len(found), rules.count("Bash("), "a rule of another shape: " + rules)
        self.assertEqual({flag for _, flag, _ in found}, {"--list", "--status", "--wait"})

    def _clean(self, home):
        with mock.patch.dict(os.environ, RUN_DETACHED_HOME=home):
            leftovers.clean(home)

    def test_the_commands_in_the_skill_work(self):
        lines = [ln.strip() for ln in SKILL.splitlines() if ln.strip().startswith("python " + SCRIPT)]
        self.assertEqual([shlex.split(ln)[2] for ln in lines], ["--list", "--launch", "--wait"])
        home = tempfile.mkdtemp(prefix="run_detached_test_")
        with mock.patch.dict(os.environ, RUN_DETACHED_HOME=home):
            self.addCleanup(self._clean, home)
            for ln in lines:
                ln = ln.replace("COMMAND ARGS", "PY -c pass").replace("NAME", "job")
                args = [sys.executable if a == "PY" else a for a in shlex.split(ln)[2:]]
                r = subprocess.run([sys.executable, str(ROOT / "run_detached.py")] + args,
                                   capture_output=True, text=True, timeout=120)
                self.assertEqual(r.returncode, 0, ln + "\n" + r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
