"""Mocked local Ansible replays for KB-04 key-rotation safety.

The real keystore task file is included by ansible-playbook.  Only its CLI is
replaced by a temporary executable, and all keystore/state paths are temporary.
The permissions task is replaced by a debug task so the replay does not try to
assign a host group; checksum recording still uses the real copy module.
No Molecule, service, package, API, or live keystore operation is performed.
"""

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
KEYS = (
    "xpack.security.encryptionKey",
    "xpack.encryptedSavedObjects.encryptionKey",
    "xpack.reporting.encryptionKey",
)
OLD_VALUES = {
    key: "old-" + key + "-0123456789abcdef"
    for key in KEYS
}
NEW_VALUES = {
    key: "new-" + key + "-0123456789abcdef"
    for key in KEYS
}
SALT = "kb04-replay-salt"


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

if operation == "create":
    path.write_text("{}", encoding="utf-8")
elif operation == "list":
    entries = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for name in sorted(entries):
        print(name)
elif operation == "add":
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


class KeystoreReplay:
    """A self-contained temporary keystore and state fixture."""

    def __init__(self, root):
        self.root = Path(root)
        self.conf = self.root / "conf"
        self.home = self.root / "home"
        self.bin = self.home / "bin"
        self.bin.mkdir(parents=True)
        self.conf.mkdir()
        self.keystore = self.conf / "kibana.keystore"
        self.state = self.conf / ".ansible-keystore-state.json"
        self.log = self.conf / "keystore-invocations.jsonl"
        self.sentinel = self.root / "following-task-executed"
        self.cli = self.bin / "kibana-keystore"
        self.cli.write_text(FAKE_KEYSTORE, encoding="utf-8")
        self.cli.chmod(0o755)

        self.keystore.write_text(
            json.dumps(OLD_VALUES, sort_keys=True), encoding="utf-8"
        )
        entries = {
            key: hashlib.sha256(
                (SALT + key + OLD_VALUES[key]).encode("utf-8")
            ).hexdigest()
            for key in KEYS
        }
        recorded = {
            "salt": SALT,
            "entries": entries,
            # Ansible stat's default checksum algorithm is SHA-1.
            "keystore_checksum": hashlib.sha1(
                self.keystore.read_bytes()
            ).hexdigest(),
        }
        self.state.write_text(
            json.dumps(recorded, indent=2) + "\n", encoding="utf-8"
        )
        self.initial_state = self.state.read_bytes()

        tasks = yaml.safe_load((ROOT / "tasks/keystore.yml").read_text())
        replay_tasks = []
        for original in tasks:
            task = copy.deepcopy(original)
            if task.get("name") == "Keystore | Ensure keystore permissions":
                # Avoid assigning the host's kibana group in a local fixture.
                task = {
                    "name": task["name"],
                    "ansible.builtin.debug": {"msg": "mocked local permissions"},
                }
            elif task.get("name") == "Keystore | Record checksums":
                # The fixture is owned by the test user, not necessarily root.
                task["ansible.builtin.copy"].pop("owner", None)
                task["ansible.builtin.copy"].pop("group", None)
            replay_tasks.append(task)
        self.replay_tasks = self.root / "keystore-replay.yml"
        self.replay_tasks.write_text(
            yaml.safe_dump(replay_tasks, sort_keys=False), encoding="utf-8"
        )

    def events(self):
        if not self.log.exists():
            return []
        return [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
        ]

    def add_events(self):
        return [event for event in self.events() if event["operation"] == "add"]

    def drift_encryption_key(self):
        values = json.loads(self.keystore.read_text(encoding="utf-8"))
        values[KEYS[0]] = "external-" + values[KEYS[0]]
        self.keystore.write_text(
            json.dumps(values, sort_keys=True), encoding="utf-8"
        )
        return self.keystore.read_bytes()

    def run(self, desired_values, running):
        playbook = [{
            "name": "KB-04 mocked keystore rotation replay",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "vars": {
                "kibana_home": str(self.home),
                "kibana_conf_dir": str(self.conf),
                "kibana_keystore_purge": False,
                "kibana_no_log": False,
                "_kb_keystore_path": str(self.keystore),
                "_kb_keystore_state_file": str(self.state),
                "_kb_cli_env": {"KBN_PATH_CONF": str(self.conf)},
                "_kb_keystore_desired": desired_values,
                "_kb_keystore_opposite_auth": "elasticsearch.password",
                "replay_running": running,
            },
            "tasks": [
                {
                    "name": "Set mocked running state",
                    "ansible.builtin.set_fact": {
                        "_kb_is_running": "{{ replay_running | bool }}",
                        "_kb_restart_required": False,
                    },
                },
                {
                    "name": "Replay the real keystore tasks",
                    "ansible.builtin.include_tasks": str(self.replay_tasks),
                },
                {
                    "name": "Following task must not execute after refusal",
                    "ansible.builtin.copy": {
                        "content": "reached\n",
                        "dest": str(self.sentinel),
                    },
                },
            ],
        }]
        playbook_path = self.root / "playbook.yml"
        playbook_path.write_text(
            yaml.safe_dump(playbook, sort_keys=False), encoding="utf-8"
        )
        environment = os.environ.copy()
        environment.update({
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_RETRY_FILES_ENABLED": "0",
            "ANSIBLE_LOCALHOST_WARNING": "False",
            "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False",
        })
        result = subprocess.run(
            ["ansible-playbook", "-i", "localhost,", str(playbook_path)],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
            env=environment,
        )
        return result


class Kb04MockedRotationReplayTests(unittest.TestCase):
    def test_refused_rotation_has_no_adds_or_state_change(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = KeystoreReplay(directory)
            result = fixture.run(NEW_VALUES, running=True)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn("coordinated drain/restart", output)
            self.assertEqual(fixture.add_events(), [], output)
            self.assertEqual(fixture.state.read_bytes(), fixture.initial_state)
            self.assertFalse(fixture.sentinel.exists(), output)

    def test_missing_keystore_rotation_is_refused_before_any_cli_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = KeystoreReplay(directory)
            fixture.keystore.unlink()
            result = fixture.run(NEW_VALUES, running=True)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn("Encryption keys changed", output)
            self.assertEqual(fixture.events(), [], output)
            self.assertEqual(fixture.add_events(), [], output)
            self.assertFalse(fixture.keystore.exists(), output)
            self.assertEqual(fixture.state.read_bytes(), fixture.initial_state)
            self.assertFalse(fixture.sentinel.exists(), output)

    def test_external_encryption_key_drift_is_refused_before_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = KeystoreReplay(directory)
            drifted_keystore = fixture.drift_encryption_key()
            result = fixture.run(OLD_VALUES, running=True)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn("external keystore drift", output.lower())
            self.assertEqual(fixture.add_events(), [], output)
            self.assertEqual(fixture.keystore.read_bytes(), drifted_keystore)
            self.assertEqual(fixture.state.read_bytes(), fixture.initial_state)
            self.assertFalse(fixture.sentinel.exists(), output)

    def test_allowed_rotation_still_adds_and_records_new_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = KeystoreReplay(directory)
            result = fixture.run(NEW_VALUES, running=False)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertEqual(
                {event["key"] for event in fixture.add_events()}, set(KEYS)
            )
            self.assertEqual(len(fixture.add_events()), len(KEYS), output)
            self.assertNotEqual(fixture.state.read_bytes(), fixture.initial_state)
            self.assertTrue(fixture.sentinel.exists(), output)

    def test_unchanged_rotation_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = KeystoreReplay(directory)
            first = fixture.run(OLD_VALUES, running=True)
            self.assertEqual(
                first.returncode, 0, first.stdout + first.stderr
            )
            self.assertEqual(fixture.add_events(), [])
            state_after_first = fixture.state.read_bytes()
            adds_after_first = fixture.add_events()

            second = fixture.run(OLD_VALUES, running=True)
            output = second.stdout + second.stderr
            self.assertEqual(second.returncode, 0, output)
            self.assertEqual(fixture.add_events(), adds_after_first, output)
            self.assertEqual(fixture.state.read_bytes(), state_after_first)
            self.assertTrue(fixture.sentinel.exists(), output)


class Kb11MockedExternalDriftReplayTests(unittest.TestCase):
    def assert_refused_before_mutation(self, fixture, result, expected_state):
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn(
            "External keystore drift detected while Kibana is running",
            output,
            output,
        )
        self.assertEqual(fixture.events(), [], output)
        self.assertEqual(fixture.add_events(), [], output)
        self.assertEqual(fixture.state.read_bytes(), expected_state)
        self.assertFalse(fixture.sentinel.exists(), output)

    def test_missing_keystore_with_valid_state_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = KeystoreReplay(directory)
            fixture.keystore.unlink()
            result = fixture.run(NEW_VALUES, running=True)
            self.assert_refused_before_mutation(
                fixture, result, fixture.initial_state
            )
            self.assertFalse(fixture.keystore.exists())

    def test_blank_state_with_absent_keystore_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = KeystoreReplay(directory)
            fixture.keystore.unlink()
            fixture.state.write_text("", encoding="utf-8")
            before = fixture.state.read_bytes()
            result = fixture.run(OLD_VALUES, running=True)
            self.assert_refused_before_mutation(fixture, result, before)
            self.assertFalse(fixture.keystore.exists())

    def test_malformed_state_with_absent_keystore_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = KeystoreReplay(directory)
            fixture.keystore.unlink()
            fixture.state.write_text("{", encoding="utf-8")
            before = fixture.state.read_bytes()
            result = fixture.run(OLD_VALUES, running=True)
            self.assert_refused_before_mutation(fixture, result, before)
            self.assertFalse(fixture.keystore.exists())

    def test_valid_existing_keystore_unchanged_is_allowed(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = KeystoreReplay(directory)
            result = fixture.run(OLD_VALUES, running=True)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertEqual(fixture.add_events(), [], output)
            self.assertTrue(fixture.sentinel.exists(), output)


if __name__ == "__main__":
    unittest.main()
