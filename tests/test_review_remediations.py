"""Focused static/mocked checks for the review remediation commits.

These tests never invoke Molecule or contact lab infrastructure.
"""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]


def load_yaml(relative_path):
    return yaml.safe_load((ROOT / relative_path).read_text())


def walk_tasks(tasks):
    for task in tasks:
        yield task
        for section in ("block", "rescue", "always"):
            yield from walk_tasks(task.get(section, []))


class Kb01MoleculeSafetyTests(unittest.TestCase):
    def test_vmid_fallbacks_are_removed_and_destroy_is_not_in_sequence(self):
        scenario = load_yaml("molecule/default/molecule.yml")
        platforms = scenario["platforms"]
        for index, platform in enumerate(platforms):
            self.assertEqual(
                platform["newid"],
                "${LAB_VMID_%d:?LAB_VMID_%d is required; use mlab on the control CT}"
                % (index, index),
            )
        self.assertNotIn("destroy", scenario["scenario"]["test_sequence"])


class X01RawRunGuidanceTests(unittest.TestCase):
    def test_documentation_requires_mlab_and_prohibits_raw_runs(self):
        readme = (ROOT / "README.md").read_text()
        scenario = (ROOT / "molecule/default/molecule.yml").read_text()
        for text in (readme, scenario):
            self.assertIn("prohibited", text.lower())
            self.assertIn("mlab", text)
        self.assertNotIn("default VMID band (9270", readme)
        self.assertNotIn("newid: ${LAB_VMID_0:-", scenario)
        for text in (readme, scenario):
            self.assertNotIn("\nmolecule test", text)
            self.assertNotIn(" molecule test", text)


class Kb02CoordinatedUpgradeRecoveryTests(unittest.TestCase):
    def test_rescue_quarantines_instances_and_preserves_original_error(self):
        tasks = load_yaml("tasks/upgrade.yml")
        rescue = tasks[2]["rescue"]
        self.assertTrue(any(
            task.get("ansible.builtin.systemd", {}).get("state") == "stopped"
            for task in rescue
        ))
        self.assertTrue(any(
            "/.ansible-upgrade-quarantine" in task.get("ansible.builtin.copy", {}).get("dest", "")
            for task in rescue
        ))
        capture_task = rescue[0]
        capture = capture_task["ansible.builtin.set_fact"]
        self.assertNotIn("ansible_failed_result", capture["_kb_upgrade_original_failure"])
        self.assertNotIn("regex_replace", capture["_kb_upgrade_original_failure"])
        self.assertEqual(
            capture["_kb_upgrade_original_failure"],
            "Original upgrade task failed; recovery was attempted and error details were withheld.",
        )
        self.assertIs(capture_task.get("no_log"), True)
        self.assertIn("ansible.builtin.fail", rescue[-1])
        self.assertIs(rescue[-1].get("no_log"), True)
        self.assertEqual(
            rescue[-1]["ansible.builtin.fail"]["msg"],
            "{{ _kb_upgrade_original_failure }}",
        )
        self.assertTrue(all(task.get("failed_when") is False for task in rescue[1:-1]))


class Kb03RollingRestartRecoveryTests(unittest.TestCase):
    def test_rescue_recovers_whole_failed_batch(self):
        task = load_yaml("tasks/restart_batch.yml")[0]
        rescue = task["rescue"]
        start = next(
            item for item in rescue
            if "ansible.builtin.systemd" in item
        )
        self.assertEqual(start["ansible.builtin.systemd"]["state"], "started")
        self.assertEqual(start["loop"], "{{ _kb_batch }}")
        self.assertIs(start["failed_when"], False)
        recovery_wait = next(
            item for item in rescue
            if item.get("ansible.builtin.include_tasks") == "wait_ready.yml"
        )
        self.assertNotIn("ignore_errors", recovery_wait)
        self.assertIs(recovery_wait["vars"]["_kb_wait_recovery"], True)
        ready = load_yaml("tasks/wait_ready.yml")[0]
        self.assertEqual(
            ready["ignore_errors"],
            "{{ _kb_wait_recovery | default(false) | bool }}",
        )
        capture_task = rescue[0]
        capture = capture_task["ansible.builtin.set_fact"]
        self.assertNotIn("ansible_failed_result", capture["_kb_batch_original_failure"])
        self.assertNotIn("regex_replace", capture["_kb_batch_original_failure"])
        self.assertEqual(
            capture["_kb_batch_original_failure"],
            "Original rolling restart batch task failed; recovery was attempted and error details were withheld.",
        )
        self.assertIs(capture_task.get("no_log"), True)
        self.assertIn("ansible.builtin.fail", rescue[-1])
        self.assertIs(rescue[-1].get("no_log"), True)
        self.assertEqual(
            rescue[-1]["ansible.builtin.fail"]["msg"],
            "{{ _kb_batch_original_failure }}",
        )


class Kb04KeyRotationSafetyTests(unittest.TestCase):
    def test_key_rotation_is_detected_and_rolling_restart_refuses_it(self):
        keystore = load_yaml("tasks/keystore.yml")
        rotation = next(
            task for task in keystore
            if task.get("name") == "Keystore | Detect encryption key rotation"
        )
        expression = rotation["ansible.builtin.set_fact"]["_kb_key_rotation_required"]
        for key in (
            "xpack.security.encryptionKey",
            "xpack.encryptedSavedObjects.encryptionKey",
            "xpack.reporting.encryptionKey",
        ):
            self.assertIn(key, expression)
        rolling = load_yaml("tasks/rolling_restart.yml")
        refusal = next(
            task for task in rolling
            if task.get("name") == "Rolling restart | Refuse mixed-key rotation"
        )
        self.assertIn("coordinated drain/restart", refusal["ansible.builtin.assert"]["fail_msg"])
        self.assertIn("_kb_roll_key_rotation", refusal["when"])


class Kb05InterruptedOperationTests(unittest.TestCase):
    def test_markers_resume_upgrade_and_rolling_restart(self):
        facts = load_yaml("tasks/facts.yml")
        names = {task.get("name") for task in facts}
        self.assertIn("Facts | Read interrupted upgrade marker", names)
        self.assertIn("Facts | Read interrupted rolling restart marker", names)
        main = load_yaml("tasks/main.yml")
        self.assertIn("Recover interrupted upgrade", {task.get("name") for task in main})
        upgrade = load_yaml("tasks/upgrade.yml")
        self.assertIn("_kb_resume_upgrade", upgrade[0]["ansible.builtin.set_fact"]["_kb_upgrade_hosts"])
        self.assertIn("Upgrade | Mark interrupted upgrade recovered", {task.get("name") for task in upgrade[2]["block"]})
        batch = load_yaml("tasks/restart_batch.yml")[0]
        self.assertIn("Rolling restart | Clear completed restart request", {task.get("name") for task in batch["block"]})


class Kb06FullGroupSafetyTests(unittest.TestCase):
    def test_limited_play_cannot_hide_group_changes(self):
        variables = (ROOT / "vars/main.yml").read_text()
        self.assertIn("groups[kibana_group]", variables)
        self.assertIn("difference(ansible_play_hosts)", variables)
        preflight = load_yaml("tasks/preflight.yml")
        names = {task.get("name") for task in preflight}
        self.assertIn("Preflight | Check omitted instances for a partial upgrade", names)
        self.assertIn("Preflight | Verify omitted instances are stopped for a partial upgrade", names)
        key_check = next(
            task for task in preflight
            if task.get("name") == "Preflight | Verify encryption keys are identical on every instance"
        )
        self.assertIn("groups[kibana_group]", str(key_check))


class Kb07ElasticsearchProbeTests(unittest.TestCase):
    def test_exhausted_unreachable_probes_reach_summary(self):
        tasks = list(walk_tasks(
            load_yaml("tasks/elasticsearch_check.yml")
            + load_yaml("tasks/elasticsearch_password.yml")
        ))
        for name in (
            "Elasticsearch | Test Kibana user credentials",
            "Elasticsearch | Probe every Elasticsearch host with Kibana's credentials",
        ):
            task = next(item for item in tasks if item.get("name") == name)
            self.assertIs(task["ignore_errors"], True)
            self.assertIs(task["failed_when"], False)
            self.assertIn("401", task["until"])
        summary = next(
            task for task in tasks
            if task.get("name") == "Elasticsearch | Verify connectivity and credentials"
        )
        self.assertIn("_kb_es_rejected", str(summary))


class Kb08DependentSettingsTests(unittest.TestCase):
    def test_reserved_overrides_are_rejected(self):
        variables = (ROOT / "vars/main.yml").read_text()
        for key in ("server.port", "server.ssl.enabled", "server.basePath", "elasticsearch.hosts"):
            self.assertIn(key, variables)
        self.assertIn("KBN_PATH_CONF", variables)
        preflight = load_yaml("tasks/preflight.yml")
        task = next(
            item for item in preflight
            if item.get("name") == "Preflight | Verify dependent settings are not overridden"
        )
        assertions = task["ansible.builtin.assert"]["that"]
        self.assertTrue(any("kibana_settings_extra" in item for item in assertions))
        self.assertTrue(any("kibana_environment" in item for item in assertions))


class Kb09EarlyElasticsearchValidationTests(unittest.TestCase):
    def test_validation_precedes_mutations_and_password_post_is_later(self):
        main_names = [task.get("name") for task in load_yaml("tasks/main.yml")]
        self.assertLess(
            main_names.index("Validate Elasticsearch before mutations"),
            main_names.index("Configure package repository"),
        )
        self.assertLess(
            main_names.index("Validate Elasticsearch before mutations"),
            main_names.index("Install TLS certificates"),
        )
        self.assertLess(
            main_names.index("Install TLS certificates"),
            main_names.index("Ensure Elasticsearch password"),
        )
        early = (ROOT / "tasks/elasticsearch_check.yml").read_text()
        self.assertNotIn("method: POST", early)
        wrapper = load_yaml("tasks/elasticsearch_preflight.yml")
        self.assertIn("always", wrapper[0])
        self.assertIn("_kb_es_ca_temp", str(wrapper))


class Kb10CheckModeTests(unittest.TestCase):
    def test_mutating_orchestration_is_skipped_in_check_mode(self):
        ready = load_yaml("tasks/wait_ready.yml")[0]
        self.assertIn("ansible_check_mode", ready["when"])
        upgrade = load_yaml("tasks/upgrade.yml")
        stop_wait = next(
            task for task in upgrade[2]["block"]
            if task.get("name") == "Upgrade | Wait for every instance to stop"
        )
        self.assertIn("ansible_check_mode", stop_wait["when"])
        for path, name in (
            ("tasks/package_version_check.yml", "Install | Update the apt package index"),
            ("tasks/repository.yml", "Repository | Update the apt package index"),
        ):
            tasks = list(walk_tasks(load_yaml(path)))
            task = next(item for item in tasks if item.get("name") == name)
            self.assertIn("ansible_check_mode", str(task["when"]))
        main = load_yaml("tasks/main.yml")
        early = next(task for task in main if task.get("name") == "Validate Elasticsearch before mutations")
        self.assertIn("ansible_check_mode", str(early["when"]))


class Kb11KeystoreReconciliationTests(unittest.TestCase):
    def test_auth_cleanup_drift_and_safe_state_parsing(self):
        tasks = load_yaml("tasks/keystore.yml")
        parser = next(
            task for task in tasks
            if task.get("name") == "Keystore | Validate recorded state JSON"
        )
        script = parser["ansible.builtin.command"]["argv"][2]
        for payload, valid in (
            ('{"salt":"x","entries":{}}', True),
            ('{', False),
            ('[]', False),
            ('', False),
        ):
            result = subprocess.run(
                [sys.executable, "-c", script], input=payload, text=True,
                capture_output=True, check=False,
            )
            self.assertEqual(result.returncode == 0, valid, payload)
        remove = next(
            task for task in tasks
            if task.get("name") == "Keystore | Remove unmanaged entries"
        )
        self.assertIn("_kb_keystore_opposite_auth", remove["loop"])
        record = next(
            task for task in tasks
            if task.get("name") == "Keystore | Record checksums"
        )
        self.assertIn("keystore_checksum", record["ansible.builtin.copy"]["content"])


class Kb12FapolicydAtomicTests(unittest.TestCase):
    def test_helper_preserves_unrelated_entries_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            (home / "new.cjs").write_text("new module")
            extra = root / "extra"
            extra.mkdir()
            (extra / "extra.so").write_text("extra library")
            trust = root / "trust"
            old_managed = home / "old.cjs"
            trust.write_text(f"/usr/bin/other 1 abc\n{old_managed} 1 old\n")
            command = [
                sys.executable, str(ROOT / "files/fapolicyd_refresh.py"),
                str(trust), str(home), json.dumps(["*.cjs"]), json.dumps([str(extra)]),
            ]
            first = subprocess.run(command, text=True, capture_output=True, check=True)
            self.assertEqual(first.stdout.strip(), "changed")
            content = trust.read_text()
            self.assertIn("/usr/bin/other 1 abc", content)
            self.assertIn(str(home / "new.cjs"), content)
            self.assertIn(str(extra / "extra.so"), content)
            self.assertNotIn(str(old_managed), content)
            second = subprocess.run(command, text=True, capture_output=True, check=True)
            self.assertEqual(second.stdout.strip(), "unchanged")

    def test_atomic_write_failure_preserves_old_file(self):
        spec = importlib.util.spec_from_file_location(
            "fapolicyd_refresh", ROOT / "files/fapolicyd_refresh.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            trust = Path(directory) / "trust"
            trust.write_text("old contents")
            def fail_replace(source, destination):
                raise RuntimeError("injected interruption")
            module.os.replace = fail_replace
            with self.assertRaises(RuntimeError):
                module.atomic_write(str(trust), "new contents")
            self.assertEqual(trust.read_text(), "old contents")


class Kb13ReadinessTests(unittest.TestCase):
    def test_ready_requires_available_and_tls_policy_is_explicit(self):
        ready = load_yaml("tasks/wait_ready.yml")[0]
        probe = ready["ansible.builtin.command"]
        self.assertIn("_kb_readiness_probe_script", probe["argv"][-1])
        self.assertIn("validate_certs", probe["stdin"])
        self.assertIn("ready", ready["until"])
        self.assertNotIn("401", ready["until"])
        self.assertIs(ready["failed_when"], False)
        preflight = load_yaml("tasks/preflight.yml")
        tls = next(
            task for task in preflight
            if task.get("name") == "Preflight | Verify TLS material"
        )
        self.assertIn("kibana_status_validate_certs", str(tls))
        self.assertIn("_kb_status_ca_file_fact", str(tls))


class Kb14ElasticsearchCompatibilityTests(unittest.TestCase):
    def test_identity_privilege_and_version_matrix_are_checked(self):
        tasks = load_yaml("tasks/elasticsearch_check.yml")
        names = {task.get("name") for task in tasks}
        self.assertIn("Elasticsearch | Validate credential identity", names)
        self.assertIn("Elasticsearch | Validate monitor privilege", names)
        identity = next(
            task for task in tasks
            if task.get("name") == "Elasticsearch | Validate credential identity"
        )
        self.assertIn(
            "_security/_authenticate", identity["ansible.builtin.command"]["stdin"]
        )
        privilege = next(
            task for task in tasks
            if task.get("name") == "Elasticsearch | Validate monitor privilege"
        )
        self.assertIn(
            "_cluster/health", privilege["ansible.builtin.command"]["stdin"]
        )
        version = next(
            task for task in tasks
            if task.get("name") == "Elasticsearch | Verify Elasticsearch compatibility"
        )
        self.assertIn("item.split('.')[0] == '9'", version["ansible.builtin.assert"]["that"])
        self.assertIn("identity_ok", str(tasks))
        self.assertNotIn("map(attribute='msg')", str(tasks))


class Kb15DnfRepositoryPolicyTests(unittest.TestCase):
    def test_query_install_and_upgrade_use_the_same_repository_scope(self):
        install = load_yaml("tasks/install.yml")
        install_task = next(
            task for task in install
            if task.get("name") == "Install | Install Kibana package (dnf)"
        )
        self.assertIn("disablerepo", install_task["ansible.builtin.dnf"])
        upgrade = load_yaml("tasks/upgrade.yml")
        upgrade_task = next(
            task for task in upgrade[2]["block"]
            if task.get("name") == "Upgrade | Upgrade Kibana package (dnf)"
        )
        self.assertIn("disablerepo", upgrade_task["ansible.builtin.dnf"])
        query = (ROOT / "tasks/package_version_check.yml").read_text()
        self.assertIn("--disablerepo=*", query)


class Kb17TargetConsistencyTests(unittest.TestCase):
    def test_full_group_target_and_actual_upgrade_leader_are_enforced(self):
        preflight = load_yaml("tasks/preflight.yml")
        task = next(
            item for item in preflight
            if item.get("name") == "Preflight | Verify deployment-wide target version"
        )
        self.assertIn("groups[kibana_group]", task["ansible.builtin.assert"]["that"][0])
        self.assertIn("_kb_role_default_version", task["ansible.builtin.assert"]["that"][0])
        upgrade = load_yaml("tasks/upgrade.yml")
        self.assertEqual(
            upgrade[0]["ansible.builtin.set_fact"]["_kb_upgrade_leader"],
            "{{ _kb_upgrade_hosts | first }}",
        )
        facts = (ROOT / "tasks/facts.yml").read_text()
        self.assertIn("_kb_role_default_version", facts)


class X04SharedAptSafetyTests(unittest.TestCase):
    def test_signed_source_conflict_and_rotation_policy(self):
        repository = (ROOT / "tasks/repository.yml").read_text()
        self.assertNotIn("Trusted: yes", repository)
        self.assertIn("Refuse to overwrite a conflicting shared apt source", repository)
        self.assertIn("_kb_apt_source_desired", repository)
        self.assertIn("kibana_repo_gpgkey_rotate", repository)
        self.assertIn("kibana_repo_gpgkey_checksum", repository)
        variables = (ROOT / "vars/main.yml").read_text()
        self.assertIn("Signed-By: {{ _kb_apt_keyring }}", variables)
        preflight = load_yaml("tasks/preflight.yml")
        self.assertIn(
            "Preflight | Verify shared apt repository signing",
            {task.get("name") for task in preflight},
        )


class Kb16LabDocumentationTests(unittest.TestCase):
    def test_topology_bands_and_guidance_are_current(self):
        readme = (ROOT / "README.md").read_text()
        scenario = (ROOT / "molecule/default/molecule.yml").read_text()
        for text in (readme, scenario):
            self.assertNotIn("isolated labnet network", text)
            self.assertIn("VLAN 10", text)
            self.assertIn("mlab", text)
            self.assertIn("prohibited", text.lower())
        self.assertIn("9400–9499", readme)
        self.assertIn("9350", readme)


if __name__ == "__main__":
    unittest.main()
