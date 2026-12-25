"""Mocked, local Ansible rescue-replay fixtures for Kibana failure propagation.

The replay uses the real ansible-playbook block/rescue engine. Side-effecting
role tasks are replaced with a local mock module; only set_fact and fail tasks
are retained so the original failure result and final propagation are exercised.
No Molecule or live infrastructure is used.
"""

import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
ORIGINAL_ERROR = "injected original Kibana failure"
FOLLOWING_EVENT = "following task executed"

MOCK_MODULE = '''#!/usr/bin/python3
from ansible.module_utils.basic import AnsibleModule
import json


def main():
    module = AnsibleModule(
        argument_spec={
            "event": {"type": "str", "required": True},
            "log": {"type": "str", "required": True},
            "fail": {"type": "bool", "default": False},
            "msg": {"type": "str", "default": "mock failure"},
        },
        supports_check_mode=True,
    )
    with open(module.params["log"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"event": module.params["event"]}) + "\\n")
    if module.params["fail"]:
        module.fail_json(msg=module.params["msg"], changed=False)
    module.exit_json(changed=False, event=module.params["event"])


if __name__ == "__main__":
    main()
'''


def _replay_task(task, log):
    """Retain control-flow tasks and mock every side-effecting role task."""
    replayed = {"name": task["name"]}
    if "ansible.builtin.set_fact" in task:
        replayed["ansible.builtin.set_fact"] = copy.deepcopy(
            task["ansible.builtin.set_fact"]
        )
    elif "ansible.builtin.fail" in task:
        replayed["ansible.builtin.fail"] = copy.deepcopy(task["ansible.builtin.fail"])
    else:
        replayed["kb_mock"] = {"event": task["name"], "log": str(log)}
    return replayed


def replay_rescue(relative_path, block_index):
    """Replay one role block with an injected failure and a following sentinel."""
    role_tasks = yaml.safe_load((ROOT / relative_path).read_text())
    rescue = role_tasks[block_index]["rescue"]
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        log = root / "events.jsonl"
        module_dir = root / "modules"
        module_dir.mkdir()
        (module_dir / "kb_mock.py").write_text(MOCK_MODULE)
        playbook = [{
            "name": "Mocked Kibana rescue replay",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "tasks": [
                {
                    "name": "Replay rescued role block",
                    "block": [{
                        "name": "Inject original role failure",
                        "kb_mock": {
                            "event": "original failure injected",
                            "log": str(log),
                            "fail": True,
                            "msg": ORIGINAL_ERROR,
                        },
                    }],
                    "rescue": [_replay_task(task, log) for task in rescue],
                },
                {
                    "name": "Following task must not execute",
                    "kb_mock": {"event": FOLLOWING_EVENT, "log": str(log)},
                },
            ],
        }]
        playbook_path = root / "playbook.yml"
        playbook_path.write_text(yaml.safe_dump(playbook, sort_keys=False))
        environment = os.environ.copy()
        environment.update({
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_RETRY_FILES_ENABLED": "0",
        })
        result = subprocess.run(
            [
                "ansible-playbook", "-i", "localhost,", "-M", str(module_dir),
                str(playbook_path),
            ],
            text=True,
            capture_output=True,
            check=False,
            env=environment,
        )
        events = (
            [json.loads(line)["event"] for line in log.read_text().splitlines()]
            if log.exists() else []
        )
    return result, events


class Kb02MockedRescueReplayTests(unittest.TestCase):
    def test_upgrade_rescue_reraises_original_error_and_stops_following_tasks(self):
        result, events = replay_rescue("tasks/upgrade.yml", 2)
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn(ORIGINAL_ERROR, output)
        self.assertIn(
            "Upgrade | Stop every instance to quarantine a failed upgrade", events
        )
        self.assertNotIn(FOLLOWING_EVENT, events)


class Kb03MockedRescueReplayTests(unittest.TestCase):
    def test_batch_rescue_reraises_original_error_and_stops_following_tasks(self):
        result, events = replay_rescue("tasks/restart_batch.yml", 0)
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn(ORIGINAL_ERROR, output)
        self.assertIn(
            "Rolling restart | Start every instance in the failed batch", events
        )
        self.assertNotIn(FOLLOWING_EVENT, events)


if __name__ == "__main__":
    unittest.main()
