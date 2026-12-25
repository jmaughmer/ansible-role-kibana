"""Execution-backed, temporary-file replays for the X-04 apt keyring guard.

The real apt repository block is included by ansible-playbook.  Only get_url
and copy are replaced with local mocks; all paths are below a temporary
directory and the apt update itself is replaced by a debug task.  The get_url
mock deliberately returns new content even when force is false, so the test
cannot pass merely because a downloader chose not to overwrite a destination.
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
OLD_KEY = "OLD-KEY"
NEW_KEY = "NEW-KEY"


MOCK_GET_URL = '''#!/usr/bin/python3
from ansible.module_utils.basic import AnsibleModule
import hashlib
import json
from pathlib import Path


def main():
    module = AnsibleModule(
        argument_spec={
            "url": {"type": "str", "required": True},
            "dest": {"type": "str", "required": True},
            "force": {"type": "bool", "default": False},
            "checksum": {"type": "str", "default": ""},
            "owner": {"type": "str"},
            "group": {"type": "str"},
            "mode": {"type": "str"},
            "mock_content": {"type": "str", "required": True},
            "log": {"type": "str", "required": True},
        },
        supports_check_mode=False,
    )
    data = module.params["mock_content"].encode("utf-8")
    checksum = module.params["checksum"]
    if checksum:
        try:
            algorithm, expected = checksum.split(":", 1)
            actual = hashlib.new(algorithm, data).hexdigest()
        except (ValueError, TypeError) as error:
            module.fail_json(msg="invalid mock checksum: %s" % error)
        if actual.lower() != expected.lower():
            module.fail_json(msg="mock checksum mismatch")
    path = Path(module.params["dest"])
    path.parent.mkdir(parents=True, exist_ok=True)
    changed = not path.exists() or path.read_bytes() != data
    # Intentionally write even with force:false.  A safe role must validate
    # before allowing a download to target the shared keyring itself.
    path.write_bytes(data)
    with open(module.params["log"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps({
            "operation": "get_url", "dest": str(path), "changed": changed,
        }) + "\\n")
    module.exit_json(
        changed=changed,
        dest=str(path),
        checksum=hashlib.sha1(data).hexdigest(),
    )


if __name__ == "__main__":
    main()
'''


MOCK_COPY = '''#!/usr/bin/python3
from ansible.module_utils.basic import AnsibleModule
import json
from pathlib import Path


def main():
    module = AnsibleModule(
        argument_spec={
            "src": {"type": "str", "default": ""},
            "dest": {"type": "str", "required": True},
            "content": {"type": "str"},
            "owner": {"type": "str"},
            "group": {"type": "str"},
            "mode": {"type": "str"},
            "log": {"type": "str", "required": True},
        },
        supports_check_mode=False,
    )
    if module.params["src"]:
        data = Path(module.params["src"]).read_bytes()
    else:
        content = module.params["content"]
        data = (content if content is not None else "").encode("utf-8")
    path = Path(module.params["dest"])
    path.parent.mkdir(parents=True, exist_ok=True)
    changed = not path.exists() or path.read_bytes() != data
    if changed:
        path.write_bytes(data)
    with open(module.params["log"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps({
            "operation": "copy", "dest": str(path), "changed": changed,
        }) + "\\n")
    module.exit_json(changed=changed, dest=str(path))


if __name__ == "__main__":
    main()
'''


def transform_task(original, mock_content, log):
    """Retain role control flow while replacing only the requested side effects."""
    task = copy.deepcopy(original)
    for section in ("block", "rescue", "always"):
        if section in task:
            task[section] = [
                transform_task(item, mock_content, log) for item in task[section]
            ]

    if "ansible.builtin.get_url" in task:
        module = task.pop("ansible.builtin.get_url")
        module.update({"mock_content": mock_content, "log": str(log)})
        task["kb_get_url"] = module
    if "ansible.builtin.copy" in task:
        module = task.pop("ansible.builtin.copy")
        module["log"] = str(log)
        task["kb_copy"] = module
    if "ansible.builtin.apt" in task:
        task.pop("ansible.builtin.apt")
        task["ansible.builtin.debug"] = {"msg": "mocked apt update"}
        for key in ("register", "until", "retries", "delay"):
            task.pop(key, None)
    if "ansible.builtin.file" in task:
        # The fixture runs as its temporary-file owner; do not assign host
        # ownership even though the real role uses root:root.
        for key in ("owner", "group"):
            task["ansible.builtin.file"].pop(key, None)
    return task


class RepositoryKeyringReplay:
    """Run the real apt repository block against temporary files."""

    def __init__(self, root):
        self.root = Path(root)
        self.modules = self.root / "modules"
        self.modules.mkdir()
        (self.modules / "kb_get_url.py").write_text(MOCK_GET_URL, encoding="utf-8")
        (self.modules / "kb_copy.py").write_text(MOCK_COPY, encoding="utf-8")
        self.keyring = self.root / "keyrings" / "elastic.asc"
        self.source = self.root / "elastic.sources"
        self.log = self.root / "repository-invocations.jsonl"
        self.sentinel = self.root / "following-task-executed"
        repository = yaml.safe_load((ROOT / "tasks/repository.yml").read_text())
        apt_block = next(
            task for task in repository
            if task.get("name") == "Repository | Elastic apt repository"
        )
        self.apt_block = apt_block

    def run(self, downloaded_key, rotate=False, checksum=""):
        replay_tasks = [transform_task(self.apt_block, downloaded_key, self.log)]
        replay_file = self.root / "repository-replay.yml"
        replay_file.write_text(
            yaml.safe_dump(replay_tasks, sort_keys=False), encoding="utf-8"
        )
        playbook = [{
            "name": "X-04 mocked apt keyring replay",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "vars": {
                "kibana_repo_source": "elastic",
                "_kb_pkg_mgr": "apt",
                "_kb_apt_keyring": str(self.keyring),
                "_kb_apt_source": str(self.source),
                "_kb_apt_source_desired": "Types: deb\\nSigned-By: fixture\\n",
                "kibana_repo_gpgkey": "mock://elastic-key",
                "kibana_repo_gpgcheck": True,
                "kibana_repo_gpgkey_rotate": rotate,
                "kibana_repo_gpgkey_checksum": checksum,
                "kibana_task_retries": 1,
                "kibana_task_delay": 0,
                "kibana_repo_timeout": 1,
                "kibana_repo_retries": 1,
                "kibana_dnf_lock_timeout": 1,
            },
            "tasks": [
                {
                    "name": "Replay the real apt repository block",
                    "ansible.builtin.include_tasks": str(replay_file),
                },
                {
                    "name": "Following task must not execute after refusal",
                    "kb_copy": {
                        "content": "reached\\n",
                        "dest": str(self.sentinel),
                        "log": str(self.log),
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
        return subprocess.run(
            [
                "ansible-playbook", "-i", "localhost,", "-M", str(self.modules),
                str(playbook_path),
            ],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
            env=environment,
        )

    def keyring_events(self):
        if not self.log.exists():
            return []
        return [
            json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()
            if json.loads(line).get("dest") == str(self.keyring)
        ]


class X04RepositoryKeyringReplayTests(unittest.TestCase):
    def test_unexpected_download_divergence_is_refused_without_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = RepositoryKeyringReplay(directory)
            fixture.keyring.parent.mkdir(parents=True)
            fixture.keyring.write_text(OLD_KEY, encoding="utf-8")
            result = fixture.run(NEW_KEY)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn("keyring", output.lower())
            self.assertEqual(fixture.keyring.read_text(encoding="utf-8"), OLD_KEY)
            self.assertEqual(fixture.keyring_events(), [], output)
            self.assertFalse(fixture.sentinel.exists(), output)

    def test_initial_download_still_creates_the_keyring(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = RepositoryKeyringReplay(directory)
            result = fixture.run(OLD_KEY)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertEqual(fixture.keyring.read_text(encoding="utf-8"), OLD_KEY)
            self.assertTrue(fixture.sentinel.exists(), output)

    def test_explicit_checksummed_rotation_replaces_the_keyring(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = RepositoryKeyringReplay(directory)
            fixture.keyring.parent.mkdir(parents=True)
            fixture.keyring.write_text(OLD_KEY, encoding="utf-8")
            checksum = "sha256:" + hashlib.sha256(NEW_KEY.encode()).hexdigest()
            result = fixture.run(NEW_KEY, rotate=True, checksum=checksum)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertEqual(fixture.keyring.read_text(encoding="utf-8"), NEW_KEY)
            self.assertTrue(fixture.sentinel.exists(), output)

    def test_rotation_without_a_checksum_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = RepositoryKeyringReplay(directory)
            fixture.keyring.parent.mkdir(parents=True)
            fixture.keyring.write_text(OLD_KEY, encoding="utf-8")
            result = fixture.run(NEW_KEY, rotate=True)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, output)
            self.assertEqual(fixture.keyring.read_text(encoding="utf-8"), OLD_KEY)
            self.assertEqual(fixture.keyring_events(), [], output)
            self.assertFalse(fixture.sentinel.exists(), output)


if __name__ == "__main__":
    unittest.main()
