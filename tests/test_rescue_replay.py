"""Mocked, local Ansible rescue-replay fixtures for Kibana failure propagation.

The replay uses the real ansible-playbook block/rescue engine. Side-effecting
role tasks are replaced with a local mock module; control-flow tasks and real
include_tasks files are retained so the original failure result and final
propagation are exercised. The KB-03 fixture uses the actual wait_ready.yml
with an unreachable local URI to exercise recovery failure handling.
No Molecule or live infrastructure is used.
"""

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
ORIGINAL_ERROR = "injected original Kibana failure"
FOLLOWING_EVENT = "following task executed"
BATCH_CAPTURE = (
    "Original rolling restart batch task failed; recovery was attempted and error details were withheld."
)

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
            "details": {"type": "raw", "default": None},
        },
        supports_check_mode=True,
    )
    with open(module.params["log"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"event": module.params["event"]}) + "\\n")
    if module.params["fail"]:
        failure = {"msg": module.params["msg"], "changed": False}
        if module.params["details"] is not None:
            failure["details"] = module.params["details"]
        module.fail_json(**failure)
    module.exit_json(changed=False, event=module.params["event"])


if __name__ == "__main__":
    main()
'''


def _replay_task(task, log):
    """Retain control flow, including real includes, and mock side effects."""
    replayed = {"name": task["name"]}
    if "ansible.builtin.set_fact" in task:
        replayed["ansible.builtin.set_fact"] = copy.deepcopy(
            task["ansible.builtin.set_fact"]
        )
    elif "ansible.builtin.fail" in task:
        replayed["ansible.builtin.fail"] = copy.deepcopy(task["ansible.builtin.fail"])
    elif "ansible.builtin.include_tasks" in task:
        # An include-level ignore_errors does not propagate to included tasks.
        # Keep the real include and its loop/vars so the included file's own
        # failure handling is exercised by ansible-playbook.
        for key, value in task.items():
            if key != "name":
                replayed[key] = copy.deepcopy(value)
    else:
        replayed["kb_mock"] = {"event": task["name"], "log": str(log)}
    return replayed


def replay_rescue(relative_path, block_index, original_no_log=False):
    """Replay one role block with an injected failure and a following sentinel."""
    role_tasks = yaml.safe_load((ROOT / relative_path).read_text())
    rescue = role_tasks[block_index]["rescue"]
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        log = root / "events.jsonl"
        module_dir = root / "modules"
        module_dir.mkdir()
        (module_dir / "kb_mock.py").write_text(MOCK_MODULE)
        has_real_include = any(
            "ansible.builtin.include_tasks" in task for task in rescue
        )
        if has_real_include:
            # Use the role's actual readiness file, not a mock replacement.
            shutil.copyfile(ROOT / "tasks/wait_ready.yml", root / "wait_ready.yml")

        replay_tasks = []
        if has_real_include:
            # Port 1 is an unused local TCP port in the fixture. The real uri
            # task therefore exercises a connection failure without any live
            # Kibana or infrastructure request.
            replay_tasks.append({
                "name": "Configure recovery URI connection failure",
                "ansible.builtin.set_fact": {
                    "_kb_status_url_fact": "http://127.0.0.1:1/api/status",
                    "kibana_status_username": "",
                    "kibana_status_password": "",
                    "kibana_status_validate_certs": False,
                    "_kb_status_ca_file_fact": "",
                },
            })
        replay_tasks.extend([
            {
                "name": "Replay rescued role block",
                "block": [{
                    "name": "Inject original role failure",
                    "kb_mock": {
                        "event": "original failure injected",
                        "log": str(log),
                        "fail": True,
                        "msg": (
                            "original failure details withheld"
                            if original_no_log else ORIGINAL_ERROR
                        ),
                        "details": ORIGINAL_ERROR if original_no_log else None,
                    },
                    "no_log": original_no_log,
                }],
                "rescue": [_replay_task(task, log) for task in rescue],
            },
            {
                "name": "Following task must not execute",
                "kb_mock": {"event": FOLLOWING_EVENT, "log": str(log)},
            },
        ])
        playbook = [{
            "name": "Mocked Kibana rescue replay",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "vars": {
                "_kb_batch": ["localhost"],
                "kibana_api_timeout": 1,
                "kibana_ready_retries": 1,
                "kibana_ready_delay": 0,
                "kibana_no_log": False,
                "_kb_readiness_probe_script": str(
                    ROOT / "files/kibana_readiness_probe.py"
                ),
            },
            "tasks": replay_tasks,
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
    def test_recovery_uri_failure_does_not_mask_original_batch_error(self):
        result, events = replay_rescue(
            "tasks/restart_batch.yml", 0, original_no_log=True
        )
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("Ready | Wait for Kibana on localhost", output)
        self.assertIn("censored", output.lower())
        self.assertIn("Rolling restart | Propagate original failure", output)
        self.assertIn(BATCH_CAPTURE, output)
        self.assertNotIn(ORIGINAL_ERROR, output)
        final_failure = output[output.rfind("fatal:"):]
        self.assertIn(BATCH_CAPTURE, final_failure)
        self.assertNotIn(ORIGINAL_ERROR, final_failure)
        self.assertNotIn("Connection refused", final_failure)
        self.assertIn(
            "Rolling restart | Start every instance in the failed batch", events
        )
        self.assertNotIn(FOLLOWING_EVENT, events)


if __name__ == "__main__":
    unittest.main()
