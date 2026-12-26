"""Execution-backed credential suppression checks for kibana.yml.

The replay uses the actual task definition and template from the role, writes
only to a temporary directory, and runs ``ansible-playbook --diff -vvv``.  No
Molecule scenario or live service is involved.
"""

import copy
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
PASSWORD_CANARY = "kb-template-elasticsearch-password-canary"


def role_variables():
    variables = yaml.safe_load((ROOT / "defaults/main.yml").read_text())
    variables.update(yaml.safe_load((ROOT / "vars/main.yml").read_text()))
    return variables


def actual_template_task(relative_path, task_name):
    tasks = yaml.safe_load((ROOT / relative_path).read_text())
    task = copy.deepcopy(next(item for item in tasks if item.get("name") == task_name))
    template = task["ansible.builtin.template"]
    template["src"] = str(ROOT / "templates" / template["src"])
    # Ownership is irrelevant to this local rendering replay.  Keep the actual
    # source, destination variable, mode, no_log, and diff settings.
    template.pop("owner", None)
    template.pop("group", None)
    return task


def run_diff_replay(root, task, variables):
    playbook = Path(root) / "playbook.yml"
    play = {
        "name": "Kibana actual template credential-suppression replay",
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "vars": variables,
        "tasks": [task],
    }
    playbook.write_text(yaml.safe_dump([play], sort_keys=False), encoding="utf-8")
    environment = os.environ.copy()
    environment.update({
        "ANSIBLE_NOCOLOR": "1",
        "ANSIBLE_RETRY_FILES_ENABLED": "0",
        "ANSIBLE_LOCALHOST_WARNING": "False",
        "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False",
    })
    return subprocess.run(
        ["ansible-playbook", "-i", "localhost,", "--diff", "-vvv", str(playbook)],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
        env=environment,
    )


class Kb18ConfigureTemplateReplayTests(unittest.TestCase):
    def run_replay(self, no_log):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "kibana.yml"
            task = actual_template_task(
                "tasks/configure.yml", "Configure | Render kibana.yml"
            )
            task["ansible.builtin.template"]["dest"] = str(destination)
            variables = role_variables()
            variables["kibana_conf_dir"] = directory
            variables["kibana_settings_extra"] = {
                "elasticsearch.password": PASSWORD_CANARY
            }
            if no_log is None:
                variables.pop("kibana_no_log", None)
            else:
                variables["kibana_no_log"] = no_log
            result = run_diff_replay(directory, task, variables)
            rendered = destination.read_text(encoding="utf-8")
            self.assertIn(PASSWORD_CANARY, rendered)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            for stream in (result.stdout, result.stderr, output):
                self.assertEqual(stream.count(PASSWORD_CANARY), 0, stream)
            self.assertIn("censored", output.lower())

    def test_explicit_false_diff_replay_suppresses_password(self):
        self.run_replay(False)

    def test_default_diff_replay_suppresses_password(self):
        self.run_replay(None)

    def test_template_task_is_unconditionally_suppressed(self):
        task = actual_template_task(
            "tasks/configure.yml", "Configure | Render kibana.yml"
        )
        self.assertIs(task.get("no_log"), True)
        self.assertIs(task.get("diff"), False)


if __name__ == "__main__":
    unittest.main()
