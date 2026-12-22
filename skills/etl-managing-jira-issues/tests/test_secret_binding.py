"""Offline tests for the credential lookup path shared by every action.

The other suites inject a fake transport, so they never exercise the real
secret lookup. A missing manifest file therefore stayed invisible while
every action failed at start-up. These cases pin the package manifest, the
manifest-to-runtime mapping, and the fallback that produces the user-facing
error message.
"""

import json
import os
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import jira_client
import jira_ops
import skillhub_secrets
from skillhub_secrets import read_skill_secret


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
LOGICAL_NAME = "JIRA_TOKEN_REQUIREMENT"
RUNTIME_NAME = "SKILL_SECRET_4A07E71C8E66_JIRA_TOKEN_REQUIREMENT"


class SecretBindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = self.root / "session"
        (self.work / ".qwen").mkdir(parents=True)
        self.request_env = self.work / ".qwen" / "request-env.json"
        self.request_env.write_text(
            json.dumps({RUNTIME_NAME: "runtime-value"}), encoding="utf-8")
        self.manifest = self.root / ".skillhub" / "secrets.json"
        self.manifest.parent.mkdir()
        self._write_manifest({LOGICAL_NAME: RUNTIME_NAME})

    def _write_manifest(self, secrets):
        self.manifest.write_text(
            json.dumps({"secrets": secrets, "version": 1}), encoding="utf-8")

    def test_package_ships_the_manifest_mapping(self):
        manifest = json.loads(
            (PACKAGE_ROOT / ".skillhub" / "secrets.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["secrets"][LOGICAL_NAME], RUNTIME_NAME)

    def test_manifest_maps_logical_name_to_runtime_value(self):
        with patch.object(skillhub_secrets, "_find_manifest_path",
                          return_value=self.manifest), \
                patch.dict(os.environ,
                           {"CODE_AGENT_CURRENT_SESSION_WORK_DIR": str(self.work)}):
            self.assertEqual(read_skill_secret(LOGICAL_NAME), "runtime-value")

    def test_missing_manifest_is_reported(self):
        def unavailable():
            raise FileNotFoundError("SkillHub secret manifest not found")

        with patch.object(skillhub_secrets, "_find_manifest_path", side_effect=unavailable):
            with self.assertRaises(FileNotFoundError):
                read_skill_secret(LOGICAL_NAME)

    def test_manifest_without_the_runtime_value_is_reported(self):
        self._write_manifest({LOGICAL_NAME: "SKILL_SECRET_UNBOUND"})
        with patch.object(skillhub_secrets, "_find_manifest_path",
                          return_value=self.manifest), \
                patch.dict(os.environ,
                           {"CODE_AGENT_CURRENT_SESSION_WORK_DIR": str(self.work)}):
            with self.assertRaises(KeyError):
                read_skill_secret(LOGICAL_NAME)

    def test_bound_token_returns_the_runtime_value(self):
        with patch.object(jira_client, "read_skill_secret", return_value=" runtime-token "):
            self.assertEqual(jira_client.bound_token(), "runtime-token")

    def test_bound_token_names_the_missing_credential(self):
        def unavailable(name):
            raise FileNotFoundError("missing")

        with patch.object(jira_client, "read_skill_secret", side_effect=unavailable), \
                patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError) as caught:
                jira_client.bound_token()
        self.assertIn(LOGICAL_NAME, str(caught.exception))

    def test_cli_reports_missing_credential_as_configuration_failure(self):
        output = StringIO()
        failure = jira_client.CredentialError(
            f"缺少绑定的 Jira 凭据 {LOGICAL_NAME}：技能包内缺少 .skillhub/secrets.json")
        with patch.object(jira_ops, "bound_token", side_effect=failure), \
                redirect_stdout(output):
            code = jira_ops.main(["--action", "read", "--issue", "DEMO-1"])
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "CREDENTIAL_MISSING")
        self.assertIn(LOGICAL_NAME, payload["error"])


if __name__ == "__main__":
    unittest.main()
