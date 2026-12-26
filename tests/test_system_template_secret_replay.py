"""Execution-backed credential suppression checks for the Kibana sysconfig.

The replay uses the actual task definition and template from the role, writes
only to a temporary directory, and runs ``ansible-playbook --diff -vvv``.
"""

from pathlib import Path
import tempfile
import unittest

from test_configure_template_secret_replay import (
    PASSWORD_CANARY,
    actual_template_task,
    role_variables,
    run_diff_replay,
)


SECURE_BIND_CANARY = "kb-template-secure-bind-password-canary"
API_TOKEN_CANARY = "kb-template-api-token-canary"
ELASTIC_PASSWORD_CANARY = "kb-template-elastic-password-canary"


class Kb18SystemTemplateReplayTests(unittest.TestCase):
    def run_replay(self, no_log):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "sysconfig"
            task = actual_template_task(
                "tasks/system.yml", "System | Configure service environment"
            )
            task["ansible.builtin.template"]["dest"] = str(destination)
            variables = role_variables()
            variables["_kb_sysconfig_file"] = str(destination)
            variables["kibana_environment"] = {
                "elasticsearch.password": PASSWORD_CANARY,
                "secure_bind_password": SECURE_BIND_CANARY,
                "API_TOKEN": API_TOKEN_CANARY,
                "ELASTIC_PASSWORD": ELASTIC_PASSWORD_CANARY,
            }
            if no_log is None:
                variables.pop("kibana_no_log", None)
            else:
                variables["kibana_no_log"] = no_log
            result = run_diff_replay(directory, task, variables)
            rendered = destination.read_text(encoding="utf-8")
            canaries = (
                PASSWORD_CANARY,
                SECURE_BIND_CANARY,
                API_TOKEN_CANARY,
                ELASTIC_PASSWORD_CANARY,
            )
            for canary in canaries:
                self.assertIn(canary, rendered)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            for stream in (result.stdout, result.stderr, output):
                for canary in canaries:
                    self.assertEqual(stream.count(canary), 0, stream)
            self.assertIn("censored", output.lower())

    def test_explicit_false_diff_replay_suppresses_password_settings(self):
        self.run_replay(False)

    def test_default_diff_replay_suppresses_password_settings(self):
        self.run_replay(None)

    def test_template_task_is_unconditionally_suppressed(self):
        task = actual_template_task(
            "tasks/system.yml", "System | Configure service environment"
        )
        self.assertIs(task.get("no_log"), True)
        self.assertIs(task.get("diff"), False)


if __name__ == "__main__":
    unittest.main()
