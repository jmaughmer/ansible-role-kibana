"""Execution-backed KB-18 credential-suppression checks.

The Elasticsearch replay uses only a loopback HTTP server.  The keystore replay
uses the real role task file with a temporary fake CLI and temporary state.
Both are run with ``ansible-playbook -vvv``; neither Molecule nor a live service
is involved.
"""

import base64
import copy
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
import threading
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
ES_SECRET = "kb-super-secret-service-token"
KS_SECRET = "kb-keystore-secret-value"
KS_SALT = "kb18-replay-salt"
SECRETS = (ES_SECRET, KS_SECRET)


def walk_tasks(tasks):
    for task in tasks:
        yield task
        for section in ("block", "rescue", "always"):
            yield from walk_tasks(task.get(section, []))


FAKE_KEYSTORE = '''#!/usr/bin/python3
import json
import os
from pathlib import Path
import sys

conf = Path(os.environ["KBN_PATH_CONF"])
path = conf / "kibana.keystore"
log = conf / "keystore-invocations.jsonl"
args = sys.argv[1:]
operation = args[0] if args else ""
key = args[1] if operation in ("add", "remove") and len(args) > 1 else None
with log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"operation": operation, "key": key}) + "\\n")

if operation == "list":
    entries = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for name in sorted(entries):
        print(name)
elif operation == "add":
    if os.environ.get("KBN_FAIL_ADD") == "1":
        # Deliberately echo a credential on stderr.  The real task's no_log must
        # censor both this error and the command's stdin/loop arguments.
        sys.stderr.write("kb-keystore-secret-value\\n")
        sys.exit(1)
    entries = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    entries[key] = sys.stdin.read()
    path.write_text(json.dumps(entries, sort_keys=True), encoding="utf-8")
elif operation == "remove":
    entries = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    entries.pop(key, None)
    path.write_text(json.dumps(entries, sort_keys=True), encoding="utf-8")
else:
    sys.exit(2)
'''


def run_playbook(root, play):
    """Run one local playbook with verbose output and return the process."""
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


class ElasticsearchHandler(BaseHTTPRequestHandler):
    """Serve only the responses needed by the real probe task file."""

    def do_GET(self):
        self.server.requests.append({
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
        })
        if self.server.fail:
            status = self.server.status or 401
            payload = {"error": self.server.error}
        elif self.path == "/":
            status = 200
            payload = {"version": {"number": "9.1.0"}}
        elif self.path == "/_security/_authenticate":
            status = 200
            payload = {"service": "elastic/kibana", "username": "kibana"}
        elif self.path == "/_cluster/health":
            status = 200
            payload = {}
        else:
            status = 404
            payload = {"error": "not found"}
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status, message=self.server.reason)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        # Do not copy Authorization headers or other request data to logs.
        return


@contextmanager
def loopback_elasticsearch(fail=False, status=None, reason=None, error=None):
    server = ThreadingHTTPServer(("127.0.0.1", 0), ElasticsearchHandler)
    server.fail = fail
    server.status = status
    server.reason = reason
    server.error = ES_SECRET if error is None else error
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:%d" % server.server_port, server.requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def elasticsearch_play(url, no_log):
    variables = {
        "kibana_elasticsearch_auth": "service_account_token",
        "kibana_elasticsearch_service_account_token": ES_SECRET,
        "kibana_elasticsearch_username": "kibana_system",
        "kibana_elasticsearch_password": "",
        "kibana_elasticsearch_manage_password": False,
        "kibana_elasticsearch_hosts": [url],
        "kibana_elasticsearch_admin_password": "",
        "kibana_task_retries": 1,
        "kibana_task_delay": 0,
        "kibana_api_timeout": 2,
        "kibana_version": "9.1.0",
        "_kb_es_auth_headers": (
            "{{ {'Authorization': 'Bearer ' ~ kibana_elasticsearch_service_account_token} "
            "if kibana_elasticsearch_auth == 'service_account_token' else {} }}"
        ),
        "_kb_es_ca_file_fact": ssl.get_default_verify_paths().cafile,
        "_kb_es_ca_file": ssl.get_default_verify_paths().cafile,
        "_kb_es_allow_password_reset": False,
        "_kb_elasticsearch_probe_script": str(
            ROOT / "files/elasticsearch_probe.py"
        ),
    }
    # None means omit the variable, exercising the role default rather than an
    # explicit true value.
    if no_log is not None:
        variables["kibana_no_log"] = no_log
    return {
        "name": "KB-18 loopback Elasticsearch secret-suppression replay",
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "vars": variables,
        "tasks": [{
            "name": "Replay the real Elasticsearch checks",
            "ansible.builtin.include_tasks": str(ROOT / "tasks/elasticsearch_check.yml"),
        }],
    }


class KeystoreFixture:
    """Temporary keystore, recorded state, and fake CLI for real tasks."""

    def __init__(self, root):
        self.root = Path(root)
        self.conf = self.root / "conf"
        self.home = self.root / "home"
        self.bin = self.home / "bin"
        self.bin.mkdir(parents=True)
        self.conf.mkdir()
        self.keystore = self.conf / "kibana.keystore"
        self.state = self.conf / ".ansible-keystore-state.json"
        self.cli = self.bin / "kibana-keystore"
        self.cli.write_text(FAKE_KEYSTORE, encoding="utf-8")
        self.cli.chmod(0o755)
        self.keystore.write_text("{}", encoding="utf-8")
        self.state.write_text(json.dumps({
            "salt": KS_SALT,
            "entries": {},
            "keystore_checksum": hashlib.sha1(self.keystore.read_bytes()).hexdigest(),
        }), encoding="utf-8")
        self.initial_state = self.state.read_bytes()
        self.state_base64 = base64.b64encode(self.initial_state).decode("ascii")

        tasks = yaml.safe_load((ROOT / "tasks/keystore.yml").read_text())
        replay_tasks = []
        for original in tasks:
            task = copy.deepcopy(original)
            if task.get("name") == "Keystore | Ensure keystore permissions":
                task = {
                    "name": task["name"],
                    "ansible.builtin.debug": {"msg": "mocked local permissions"},
                }
            elif task.get("name") == "Keystore | Record checksums":
                task["ansible.builtin.copy"].pop("owner", None)
                task["ansible.builtin.copy"].pop("group", None)
            replay_tasks.append(task)
        self.replay_tasks = self.root / "keystore-replay.yml"
        self.replay_tasks.write_text(
            yaml.safe_dump(replay_tasks, sort_keys=False), encoding="utf-8"
        )

    def run(self, no_log=False, fail_add=False):
        variables = {
            "kibana_home": str(self.home),
            "kibana_conf_dir": str(self.conf),
            "kibana_keystore_purge": False,
            "_kb_keystore_path": str(self.keystore),
            "_kb_keystore_state_file": str(self.state),
            "_kb_cli_env": {
                "KBN_PATH_CONF": str(self.conf),
                "KBN_FAIL_ADD": "1" if fail_add else "0",
            },
            "_kb_keystore_desired": {"test.secret": KS_SECRET},
            "_kb_keystore_opposite_auth": "elasticsearch.password",
        }
        if no_log is not None:
            variables["kibana_no_log"] = no_log
        play = {
            "name": "KB-18 fake-CLI keystore secret-suppression replay",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "vars": variables,
            "tasks": [
                {
                    "name": "Set mocked stopped state",
                    "ansible.builtin.set_fact": {"_kb_is_running": False},
                },
                {
                    "name": "Replay the real keystore tasks",
                    "ansible.builtin.include_tasks": str(self.replay_tasks),
                },
            ],
        }
        return run_playbook(self.root, play)

    def add_events(self):
        log = self.conf / "keystore-invocations.jsonl"
        if not log.exists():
            return []
        return [
            json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
            if json.loads(line)["operation"] == "add"
        ]


class Kb18SecretSuppressionReplayTests(unittest.TestCase):
    def assert_suppressed(self, result, expected_rc=0, state_fixture=None):
        output = result.stdout + result.stderr
        if expected_rc is None:
            self.assertNotEqual(result.returncode, 0, output)
        else:
            self.assertEqual(result.returncode, expected_rc, output)
        for secret in SECRETS:
            self.assertEqual(output.count(secret), 0, output)
        if state_fixture is not None:
            self.assertEqual(output.count(state_fixture.state_base64), 0, output)
            self.assertEqual(output.count(KS_SALT), 0, output)
        self.assertIn("censored", output.lower(), output)

    def test_verbose_false_elasticsearch_hides_authorization_header(self):
        with tempfile.TemporaryDirectory() as directory:
            with loopback_elasticsearch() as (url, requests):
                result = run_playbook(directory, elasticsearch_play(url, False))
                self.assert_suppressed(result)
                self.assertTrue(any(
                    request["authorization"] == "Bearer " + ES_SECRET
                    for request in requests
                ), requests)

    def test_verbose_false_keystore_hides_stdin_and_loop_values(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = KeystoreFixture(directory)
            result = fixture.run(no_log=False)
            self.assert_suppressed(result, state_fixture=fixture)
            self.assertEqual(len(fixture.add_events()), 1)

    def test_default_true_elasticsearch_replay_is_suppressed(self):
        with tempfile.TemporaryDirectory() as directory:
            with loopback_elasticsearch() as (url, _requests):
                result = run_playbook(directory, elasticsearch_play(url, None))
                self.assert_suppressed(result)

    def test_default_true_keystore_replay_is_suppressed(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = KeystoreFixture(directory)
            result = fixture.run(no_log=None)
            self.assert_suppressed(result, state_fixture=fixture)

    def test_verbose_error_output_is_sanitized(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = KeystoreFixture(directory)
            result = fixture.run(no_log=False, fail_add=True)
            self.assert_suppressed(
                result, expected_rc=None, state_fixture=fixture
            )
        with tempfile.TemporaryDirectory() as directory:
            with loopback_elasticsearch(fail=True) as (url, _requests):
                result = run_playbook(directory, elasticsearch_play(url, False))
                self.assert_suppressed(result, expected_rc=None)

    def test_verbose_false_http_500_response_reason_is_suppressed(self):
        with tempfile.TemporaryDirectory() as directory:
            with loopback_elasticsearch(
                fail=True, status=500, reason=ES_SECRET, error=ES_SECRET
            ) as (url, _requests):
                result = run_playbook(directory, elasticsearch_play(url, False))
                self.assert_suppressed(result, expected_rc=None)
                output = result.stdout + result.stderr
                self.assertIn("Verify connectivity and credentials", output)
                self.assertIn("probe response details were withheld", output)

    def test_default_http_500_response_reason_is_suppressed(self):
        with tempfile.TemporaryDirectory() as directory:
            with loopback_elasticsearch(
                fail=True, status=500, reason=ES_SECRET, error=ES_SECRET
            ) as (url, _requests):
                result = run_playbook(directory, elasticsearch_play(url, None))
                self.assert_suppressed(result, expected_rc=None)

    def test_sanitized_http_500_error_control_preserves_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            with loopback_elasticsearch(
                fail=True, status=500, reason="sanitized failure",
                error="sanitized failure",
            ) as (url, _requests):
                result = run_playbook(directory, elasticsearch_play(url, False))
                self.assert_suppressed(result, expected_rc=None)
                self.assertIn(
                    "probe response details were withheld",
                    result.stdout + result.stderr,
                )

    def test_molecule_and_role_default_keep_no_log_true(self):
        molecule = yaml.safe_load(
            (ROOT / "molecule/default/inventory/group_vars/kibana.yml").read_text()
        )
        defaults = yaml.safe_load((ROOT / "defaults/main.yml").read_text())
        self.assertIs(molecule["kibana_no_log"], True)
        self.assertIs(defaults["kibana_no_log"], True)
        state_task_names = {
            "Keystore | Read keystore state",
            "Keystore | Load keystore state",
            "Keystore | Index recorded entries",
            "Keystore | Choose checksum salt",
            "Keystore | Record checksums",
        }
        for path in (ROOT / "tasks").glob("*.yml"):
            for task in walk_tasks(yaml.safe_load(path.read_text()) or []):
                if task.get("name") in state_task_names:
                    self.assertIs(
                        task.get("no_log"), True,
                        "%s: %s" % (path, task.get("name")),
                    )
                if "no_log" in task:
                    self.assertIs(task["no_log"], True, "%s: %s" % (path, task.get("name")))
        expected_molecule_tasks = {
            "prepare.yml": {
                "Create the CA",
                "Issue a certificate for every host",
                "Copy the CA, certificates and keys to the controller",
                "Copy the CA, and this host's certificate and key",
                "Install the HTTP certificate, key and CA",
                "Create the keystore, the superuser and the Kibana service token",
                "Copy the service token to the controller",
                "Let Elasticsearch read the keystore and the file realm",
                "Wait for the cluster",
            },
            "side_effect.yml": {
                "Read the keystore state",
                "Read the keystore state again",
                "Check the change was recorded and flagged, but nothing was restarted",
            },
            "verify.yml": {
                "Read kibana.yml",
                "Check kibana.yml",
                "List the keystore entries",
                "Wait for Kibana to report itself available",
                "Check kibana_system can authenticate to Elasticsearch",
                "Log in on the first instance",
                "Use the session on each instance",
            },
        }
        for filename, expected_names in expected_molecule_tasks.items():
            plays = yaml.safe_load(
                (ROOT / "molecule/default" / filename).read_text()
            )
            tasks = {
                task.get("name"): task
                for play in plays
                for task in walk_tasks(play.get("tasks", []))
            }
            for name in expected_names:
                self.assertIs(tasks[name].get("no_log"), True, name)


if __name__ == "__main__":
    unittest.main()
