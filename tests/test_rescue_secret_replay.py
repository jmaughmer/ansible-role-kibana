"""Execution-backed Kibana rescue credential-suppression replays.

The original failure and recovery probes use the role's actual wait_ready.yml
against a temporary loopback HTTP server.  The real rescue control-flow tasks
are retained; only service and file side effects are replaced by a local mock.
Every Ansible invocation uses -vvv and no Molecule or live infrastructure is
used.
"""

import copy
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
CANARY = "ZWxhc3RpYzprYi1wYXNzd29yZC0xMDA="
PASSWORD = "kb-password-100"
FOLLOWING_EVENT = "following task executed"
UPGRADE_CAPTURE = (
    "Original upgrade task failed; recovery was attempted and error details were withheld."
)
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
            "captured": {"type": "raw", "default": None},
            "details": {"type": "raw", "default": None},
        },
        supports_check_mode=True,
    )
    record = {"event": module.params["event"]}
    if module.params["captured"] is not None:
        record["captured"] = module.params["captured"]
    with open(module.params["log"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\\n")
    if module.params["fail"]:
        failure = {"msg": module.params["msg"], "changed": False}
        if module.params["details"] is not None:
            failure["details"] = module.params["details"]
        module.fail_json(**failure)
    module.exit_json(changed=False, event=module.params["event"])


if __name__ == "__main__":
    main()
'''


class RescueHandler(BaseHTTPRequestHandler):
    """Return a credential-bearing HTTP 500 to the real readiness task."""

    def do_GET(self):
        self.server.requests.append({
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
        })
        if self.server.ready:
            body = json.dumps({
                "status": {"overall": {"level": "available"}}
            }).encode("utf-8")
            self.send_response(200)
        else:
            body = json.dumps({
                "error": CANARY,
                "authorization": self.headers.get("Authorization"),
            }).encode("utf-8")
            self.send_response(
                500, message=CANARY if self.server.reason_canary else None
            )
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


@contextmanager
def loopback_failure(reason_canary=False, ready=False):
    server = ThreadingHTTPServer(("127.0.0.1", 0), RescueHandler)
    server.requests = []
    server.reason_canary = reason_canary
    server.ready = ready
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:%d/api/status" % server.server_port, server.requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def run_playbook(root, play):
    playbook_path = Path(root) / "playbook.yml"
    playbook_path.write_text(yaml.safe_dump([play], sort_keys=False), encoding="utf-8")
    environment = os.environ.copy()
    environment.update({
        "ANSIBLE_NOCOLOR": "1",
        "ANSIBLE_RETRY_FILES_ENABLED": "0",
        "ANSIBLE_LOCALHOST_WARNING": "False",
        "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False",
    })
    command = ["ansible-playbook", "-i", "localhost,"]
    if (Path(root) / "modules").is_dir():
        command.extend(["-M", str(Path(root) / "modules")])
    command.extend(["-vvv", str(playbook_path)])
    return subprocess.run(
        command,
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
        env=environment,
    )


class RescueReplay:
    """Run one actual role rescue with safe temporary side-effect mocks."""

    def __init__(self, root, relative_path, block_index, no_log=False,
                 original_error=None, original_details=None):
        self.root = Path(root)
        self.relative_path = relative_path
        self.block_index = block_index
        self.no_log = no_log
        self.original_error = original_error
        self.original_details = original_details
        self.log = self.root / "events.jsonl"
        self.module_dir = self.root / "modules"
        self.module_dir.mkdir()
        (self.module_dir / "kb_mock.py").write_text(MOCK_MODULE, encoding="utf-8")
        self.tasks_dir = self.root / "tasks"
        self.tasks_dir.mkdir()
        shutil.copyfile(ROOT / "tasks/wait_ready.yml", self.tasks_dir / "wait_ready.yml")
        role_tasks = yaml.safe_load((ROOT / relative_path).read_text())
        self.rescue = role_tasks[block_index]["rescue"]
        self.capture_variable = (
            "_kb_upgrade_original_failure"
            if relative_path == "tasks/upgrade.yml"
            else "_kb_batch_original_failure"
        )
        self.recovery_events = []
        self._write_rescue_replay()

    def _mock_task(self, task, captured=False):
        replayed = {
            "name": task["name"],
            "kb_mock": {
                "event": task["name"],
                "log": str(self.log),
            },
            "no_log": True,
        }
        if captured:
            replayed["kb_mock"]["captured"] = "{{ %s }}" % self.capture_variable
            self.recovery_events.append(task["name"])
        return replayed

    def _write_rescue_replay(self):
        replayed = []
        captured = False
        for task in self.rescue:
            if "ansible.builtin.set_fact" in task:
                replayed.append(copy.deepcopy(task))
            elif "ansible.builtin.fail" in task:
                replayed.append(copy.deepcopy(task))
            elif "ansible.builtin.include_tasks" in task:
                # Keep the real include and the included task's own error policy.
                included = copy.deepcopy(task)
                included["ansible.builtin.include_tasks"] = str(
                    ROOT / "tasks/wait_ready.yml"
                )
                replayed.append(included)
            elif "ansible.builtin.debug" in task:
                replayed.append(copy.deepcopy(task))
            else:
                # systemd/copy are the only side-effecting rescue tasks in these
                # files.  Record their execution without touching a service or file.
                replayed.append(self._mock_task(task, captured=not captured))
                captured = True
        rescue_path = self.tasks_dir / "rescue.yml"
        rescue_path.write_text(yaml.safe_dump(replayed, sort_keys=False), encoding="utf-8")
        self.rescue_path = rescue_path

    def run(self, url):
        variables = {
            "_kb_batch": ["localhost"],
            "kibana_api_timeout": 2,
            "kibana_ready_retries": 1,
            "kibana_ready_delay": 0,
            "kibana_log_file": str(self.root / "kibana.log"),
            "_kb_readiness_probe_script": str(
                ROOT / "files/kibana_readiness_probe.py"
            ),
        }
        if self.no_log is not None:
            variables["kibana_no_log"] = self.no_log
        if self.original_error is None:
            original_task = {
                "name": "Trigger the real readiness HTTP 500",
                "ansible.builtin.include_tasks": str(ROOT / "tasks/wait_ready.yml"),
                "vars": {
                    "_kb_wait_host": "localhost",
                    "_kb_wait_retries": 1,
                },
            }
        else:
            original_task = {
                "name": "Inject a credential-bearing raw failure",
                "kb_mock": {
                    "event": "original failure injected",
                    "log": str(self.log),
                    "fail": True,
                    "msg": self.original_error,
                    "details": self.original_details,
                },
                "no_log": True,
            }
        play = {
            "name": "Kibana actual rescue secret-suppression replay",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "vars": variables,
            "tasks": [
                {
                    "name": "Configure loopback readiness credentials",
                    "ansible.builtin.set_fact": {
                        "_kb_status_url_fact": url,
                        "kibana_status_username": "elastic",
                        "kibana_status_password": PASSWORD,
                        "kibana_status_validate_certs": False,
                        "_kb_status_ca_file_fact": "",
                    },
                    "no_log": True,
                },
                {
                    "name": "Replay rescued role block",
                    "block": [original_task],
                    "rescue": yaml.safe_load(self.rescue_path.read_text()),
                },
                {
                    "name": "Following task must not execute",
                    "kb_mock": {"event": FOLLOWING_EVENT, "log": str(self.log)},
                },
            ],
        }
        result = run_playbook(self.root, play)
        events = []
        if self.log.exists():
            events = [json.loads(line) for line in self.log.read_text().splitlines()]
        return result, events


class RescueSecretAssertions:
    def assert_safe_replay(self, result, events, requests, recovery_event):
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        for stream in (result.stdout, result.stderr, output):
            self.assertEqual(stream.count(CANARY), 0, stream)
            self.assertEqual(stream.count(PASSWORD), 0, stream)
        if requests is not None:
            self.assertTrue(any(
                request["authorization"] == "Basic " + CANARY
                for request in requests
            ), requests)
        self.assertIn(recovery_event, [event["event"] for event in events])
        self.assertNotIn(FOLLOWING_EVENT, [event["event"] for event in events])
        self.assertIn("Propagate original failure", output)
        captured = next(
            (event.get("captured") for event in events if "captured" in event),
            None,
        )
        self.assertIsInstance(captured, str, captured)
        if recovery_event.startswith("Upgrade |"):
            self.assertEqual(captured, UPGRADE_CAPTURE, captured)
        elif recovery_event.startswith("Rolling restart |"):
            self.assertEqual(captured, BATCH_CAPTURE, captured)
        else:
            self.assertIn("500", captured, captured)
        self.assertNotIn(CANARY, captured)
        self.assertNotIn(PASSWORD, captured)
        self.assertNotIn("ansible_failed_result", captured)
        self.assertIn("censored", output.lower(), output)


class Kb02RescueSecretReplayTests(RescueSecretAssertions, unittest.TestCase):
    def test_upgrade_explicit_false_suppresses_http_500_canary(self):
        with tempfile.TemporaryDirectory() as directory:
            with loopback_failure(reason_canary=True) as (url, requests):
                replay = RescueReplay(directory, "tasks/upgrade.yml", 2, no_log=False)
                result, events = replay.run(url)
                self.assert_safe_replay(
                    result, events, requests,
                    "Upgrade | Stop every instance to quarantine a failed upgrade",
                )

    def test_upgrade_default_suppresses_http_500_canary(self):
        with tempfile.TemporaryDirectory() as directory:
            with loopback_failure(reason_canary=True) as (url, requests):
                replay = RescueReplay(directory, "tasks/upgrade.yml", 2, no_log=None)
                result, events = replay.run(url)
                self.assert_safe_replay(
                    result, events, requests,
                    "Upgrade | Stop every instance to quarantine a failed upgrade",
                )

    def test_upgrade_sanitized_error_control(self):
        with tempfile.TemporaryDirectory() as directory:
            replay = RescueReplay(
                directory, "tasks/upgrade.yml", 2, no_log=False,
                original_error="HTTP 500 sanitized failure",
                original_details={
                    "uri": "https://elastic:kb-password-100@127.0.0.1/api/status",
                    "headers": {"Authorization": "Basic " + CANARY},
                },
            )
            result, events = replay.run("")
            self.assert_safe_replay(
                result, events, None,
                "Upgrade | Stop every instance to quarantine a failed upgrade",
            )
            captured = next(
                event["captured"] for event in events if "captured" in event
            )
            self.assertEqual(captured, UPGRADE_CAPTURE)


class Kb03RescueSecretReplayTests(RescueSecretAssertions, unittest.TestCase):
    def test_restart_explicit_false_suppresses_http_500_canary(self):
        with tempfile.TemporaryDirectory() as directory:
            with loopback_failure(reason_canary=True) as (url, requests):
                replay = RescueReplay(directory, "tasks/restart_batch.yml", 0, no_log=False)
                result, events = replay.run(url)
                self.assert_safe_replay(
                    result, events, requests,
                    "Rolling restart | Start every instance in the failed batch",
                )
                # retries: 1 means two attempts for each of the original and
                # recovery readiness probes.
                self.assertEqual(len(requests), 4, requests)

    def test_restart_default_suppresses_http_500_canary(self):
        with tempfile.TemporaryDirectory() as directory:
            with loopback_failure(reason_canary=True) as (url, requests):
                replay = RescueReplay(directory, "tasks/restart_batch.yml", 0, no_log=None)
                result, events = replay.run(url)
                self.assert_safe_replay(
                    result, events, requests,
                    "Rolling restart | Start every instance in the failed batch",
                )
                self.assertEqual(len(requests), 4, requests)

    def test_restart_sanitized_error_control(self):
        with tempfile.TemporaryDirectory() as directory:
            with loopback_failure(reason_canary=True) as (url, requests):
                replay = RescueReplay(
                    directory, "tasks/restart_batch.yml", 0, no_log=False,
                    original_error="HTTP 500 sanitized failure",
                    original_details={
                        "uri": "https://elastic:kb-password-100@127.0.0.1/api/status",
                        "headers": {"Authorization": "Basic " + CANARY},
                    },
                )
                result, events = replay.run(url)
                self.assert_safe_replay(
                    result, events, requests,
                    "Rolling restart | Start every instance in the failed batch",
                )
                self.assertEqual(len(requests), 2, requests)
                captured = next(
                    event["captured"] for event in events if "captured" in event
                )
                self.assertEqual(captured, BATCH_CAPTURE)


class Kb18ReadinessProbeReplayTests(unittest.TestCase):
    def test_successful_probe_suppresses_credentials_with_false_and_default(self):
        for no_log in (False, None):
            with self.subTest(no_log=no_log):
                with tempfile.TemporaryDirectory() as directory:
                    with loopback_failure(ready=True) as (url, requests):
                        variables = {
                            "_kb_wait_host": "localhost",
                            "_kb_readiness_probe_script": str(
                                ROOT / "files/kibana_readiness_probe.py"
                            ),
                            "kibana_api_timeout": 2,
                            "kibana_ready_retries": 1,
                            "kibana_ready_delay": 0,
                        }
                        if no_log is not None:
                            variables["kibana_no_log"] = no_log
                        play = {
                            "name": "KB-18 successful readiness replay",
                            "hosts": "localhost",
                            "connection": "local",
                            "gather_facts": False,
                            "vars": variables,
                            "tasks": [
                                {
                                    "name": "Configure loopback credentials",
                                    "ansible.builtin.set_fact": {
                                        "_kb_status_url_fact": url,
                                        "kibana_status_username": "elastic",
                                        "kibana_status_password": PASSWORD,
                                        "kibana_status_validate_certs": False,
                                        "_kb_status_ca_file_fact": "",
                                    },
                                    "no_log": True,
                                },
                                {
                                    "name": "Replay the real readiness tasks",
                                    "ansible.builtin.include_tasks": str(
                                        ROOT / "tasks/wait_ready.yml"
                                    ),
                                },
                            ],
                        }
                        result = run_playbook(directory, play)
                        output = result.stdout + result.stderr
                        self.assertEqual(result.returncode, 0, output)
                        for stream in (result.stdout, result.stderr, output):
                            self.assertEqual(stream.count(CANARY), 0, stream)
                            self.assertEqual(stream.count(PASSWORD), 0, stream)
                        self.assertEqual(len(requests), 1, requests)
                        self.assertEqual(
                            requests[0]["authorization"], "Basic " + CANARY
                        )
                        self.assertIn("Ready | Validate Kibana", output)


if __name__ == "__main__":
    unittest.main()
