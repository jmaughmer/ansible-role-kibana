"""Execution-backed KB-19 Molecule sysconfig suppression checks.

The replay uses the real service-settings tasks from ``molecule/default/verify.yml``
and the real ``templates/sysconfig.j2``.  Only the paths to the service files are
changed to temporary local files; no Molecule scenario, service, API, keystore, or
network operation is involved.  Every Ansible invocation uses ``-vvv``.
"""

import base64
import copy
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
CANARY = "kb19-sysconfig-canary-6f2a91c4"


def walk_tasks(tasks):
    for task in tasks:
        yield task
        for section in ("block", "rescue", "always"):
            yield from walk_tasks(task.get(section, []))


def verify_tasks():
    plays = yaml.safe_load((ROOT / "molecule/default/verify.yml").read_text())
    return {
        task.get("name"): task
        for play in plays
        for task in walk_tasks(play.get("tasks", []))
    }


def run_playbook(root, play):
    """Run a local playbook with verbose output and return the process."""
    playbook_path = Path(root) / "playbook.yml"
    playbook_path.write_text(yaml.safe_dump([play], sort_keys=False), encoding="utf-8")
    environment = os.environ.copy()
    environment.update({
        "ANSIBLE_NOCOLOR": "1",
        "ANSIBLE_RETRY_FILES_ENABLED": "0",
        "ANSIBLE_LOCALHOST_WARNING": "False",
        "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False",
    })
    return subprocess.run(
        ["ansible-playbook", "-i", "localhost,", "-vvv", str(playbook_path)],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
        env=environment,
    )


class SysconfigReplayFixture:
    """Temporary service files driven by the real Molecule verification tasks."""

    def __init__(self, root, node_options="--max-old-space-size=1024\n"):
        self.root = Path(root)
        self.node_options = self.root / "node.options"
        self.override = self.root / "override.conf"
        self.sysconfig = self.root / "sysconfig"
        self.node_options.write_text(node_options, encoding="utf-8")
        self.override.write_text("LimitNOFILE=65535\n", encoding="utf-8")

        tasks = verify_tasks()
        read_task = copy.deepcopy(tasks["Read the service settings"])
        # Keep the real slurp and its loop, but do not touch the lab's /etc paths.
        read_task["loop"] = [
            str(self.node_options),
            str(self.override),
            "{{ test_sysconfig }}",
        ]
        check_task = copy.deepcopy(tasks["Check the heap size, file limit and environment"])
        self.replay_tasks = self.root / "verify-replay.yml"
        self.replay_tasks.write_text(
            yaml.safe_dump([read_task, check_task], sort_keys=False), encoding="utf-8"
        )
        self.rendered = b""
        self.sysconfig_base64 = ""

    def run(self, no_log=False):
        variables = {
            "test_sysconfig": str(self.sysconfig),
            "kibana_conf_dir": "/etc/kibana",
            "kibana_environment": {
                "KB19_CANARY": CANARY,
                "KB19_QUOTED": "value-with-\"quote\"-and-\\slash",
            },
        }
        # None omits the legacy setting, exercising the default control.  False
        # verifies that the Molecule tasks do not depend on that setting.
        if no_log is not None:
            variables["kibana_no_log"] = no_log
        play = {
            "name": "KB-19 real sysconfig verification replay",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "vars": variables,
            "tasks": [
                {
                    "name": "Render the real sysconfig template",
                    "no_log": True,
                    "ansible.builtin.template": {
                        "src": str(ROOT / "templates/sysconfig.j2"),
                        "dest": str(self.sysconfig),
                    },
                },
                {
                    "name": "Replay the real service-settings verification tasks",
                    "ansible.builtin.include_tasks": str(self.replay_tasks),
                },
            ],
        }
        result = run_playbook(self.root, play)
        if self.sysconfig.exists():
            self.rendered = self.sysconfig.read_bytes()
            self.sysconfig_base64 = base64.b64encode(self.rendered).decode("ascii")
        return result


class Kb19MoleculeSysconfigSuppressionReplayTests(unittest.TestCase):
    def assert_suppressed(self, fixture, result, expected_rc=0):
        output = result.stdout + result.stderr
        if expected_rc is None:
            self.assertNotEqual(result.returncode, 0)
        else:
            self.assertEqual(result.returncode, expected_rc, output)
        rendered = fixture.rendered.decode("utf-8")
        self.assertIn(CANARY, rendered)
        self.assertTrue(fixture.sysconfig_base64)
        self.assertEqual(output.count(CANARY), 0)
        self.assertEqual(output.count(fixture.sysconfig_base64), 0)
        self.assertEqual(output.count(rendered), 0)
        self.assertIn("censored", output.lower())

    def test_verbose_legacy_false_suppresses_canary_and_base64(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = SysconfigReplayFixture(directory)
            result = fixture.run(no_log=False)
            self.assert_suppressed(fixture, result)

    def test_default_suppresses_canary_and_base64(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = SysconfigReplayFixture(directory)
            result = fixture.run(no_log=None)
            self.assert_suppressed(fixture, result)

    def test_sanitized_error_control_preserves_assertion(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = SysconfigReplayFixture(
                directory, node_options="--max-old-space-size=512\n"
            )
            result = fixture.run(no_log=False)
            self.assert_suppressed(fixture, result, expected_rc=None)
            self.assertIn("FAILED!", result.stdout)
            self.assertIn("Check the heap size, file limit and environment", result.stdout)

    def test_verify_tasks_are_unconditionally_suppressed(self):
        tasks = verify_tasks()
        for name in (
            "Read the service settings",
            "Check the heap size, file limit and environment",
        ):
            self.assertIs(tasks[name].get("no_log"), True, name)
        kibana_check = tasks["Check kibana.yml"]
        self.assertNotIn(
            "test_raw", kibana_check["ansible.builtin.assert"]["fail_msg"]
        )
        service_check = tasks["Check the heap size, file limit and environment"]
        fail_msg = service_check["ansible.builtin.assert"]["fail_msg"]
        self.assertNotIn("b64decode", fail_msg)
        self.assertIn("withheld", fail_msg.lower())


if __name__ == "__main__":
    unittest.main()
