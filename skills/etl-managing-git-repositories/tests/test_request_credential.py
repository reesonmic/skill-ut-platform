"""Exercise request-level credential routing and error codes."""

import sys
from pathlib import Path
import unittest
from unittest.mock import patch

CLI = Path(__file__).resolve().parents[1] / "scripts" / "git_operations.py"
sys.path.insert(0, str(CLI.parent))
import git_operations
from git_archive import _auth_url


class RequestCredentialTests(unittest.TestCase):
    def test_credential_object(self):
        self.assertEqual(git_operations._credential({"username": "ci", "token": "secret"}),
                         ("ci", "secret"))

    def test_credential_token_string_defaults_to_oauth2(self):
        self.assertEqual(git_operations._credential("secret"), ("oauth2", "secret"))

    def test_credential_missing_token_rejected(self):
        with self.assertRaises(ValueError):
            git_operations._credential({"username": "ci"})

    def test_credential_invalid_shape_rejected(self):
        with self.assertRaises(ValueError):
            git_operations._credential(42)

    def test_auth_url_embedding_and_clean_receipt_url(self):
        clean = "https://gitlab.example/team/repo.git"
        authed = _auth_url(clean, ("oauth2", "tok/en "))
        self.assertIn("oauth2:", authed)
        self.assertIn("@gitlab.example", authed)
        self.assertNotIn("tok/en ", clean)
        with self.assertRaises(Exception):
            _auth_url("git@gitlab.example:team/repo.git", ("oauth2", "t"))

    def test_credential_field_is_allowed(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as handle:
            handle.write("# test")
        self.addCleanup(Path(handle.name).unlink)
        with patch("git_operations.archive") as archive_mock:
            archive_mock.return_value = {"status": "committed"}
            git_operations.push({"repository": "https://git.example/repo.git", "branch": "main",
                                 "credential": {"token": "secret"},
                                 "files": [{"local_file": handle.name, "path": "y.md"}]})
        self.assertEqual(archive_mock.call_args.kwargs.get("credential"), ("oauth2", "secret"))


if __name__ == "__main__":
    unittest.main()
