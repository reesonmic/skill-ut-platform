"""Exercise the built-in repository registry."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

CLI = Path(__file__).resolve().parents[1] / "scripts" / "git_operations.py"
sys.path.insert(0, str(CLI.parent))
import builtin_config
import git_operations

ENTRY = {"repository": "http://git.example/team/repo.git", "credential": ("oauth2", "secret")}
REGISTRY = {"winnexo-etl-new": ENTRY,
            "上云": ENTRY,
            "winnexo-etl-change": {"repository": "http://git.example/change.git", "credential": None}}


class RegistryLoaderTests(unittest.TestCase):
    def write_config(self, data):
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(data, handle, ensure_ascii=False)
        handle.close()
        self.addCleanup(Path(handle.name).unlink)
        return Path(handle.name)

    def test_missing_file_means_empty_registry(self):
        self.assertEqual(builtin_config.load_registry(Path("/nonexistent.json")), ({}, None))

    def test_entries_and_alias_resolution(self):
        repos, default = builtin_config.load_registry(self.write_config({
            "default": "winnexo-etl-new",
            "repositories": {"winnexo-etl-new": {"repository": ENTRY["repository"],
                                                 "credential": {"token": "secret"}},
                             "上云": "winnexo-etl-new"}}))
        self.assertEqual(default, "winnexo-etl-new")
        self.assertEqual(repos["winnexo-etl-new"]["credential"], ("oauth2", "secret"))
        self.assertEqual(repos["上云"], repos["winnexo-etl-new"])

    def test_dangling_alias_and_bad_default(self):
        repos, default = builtin_config.load_registry(self.write_config({
            "default": "ghost",
            "repositories": {"断链": "ghost"}}))
        self.assertIsNone(repos["断链"])
        self.assertIsNone(default)


class RegistryResolutionTests(unittest.TestCase):
    def run_push(self, request):
        with patch("git_operations.load_registry", return_value=(REGISTRY, "winnexo-etl-new")), \
             patch("git_operations.archive") as archive_mock:
            archive_mock.return_value = {"status": "committed"}
            git_operations.push(request)
        return archive_mock.call_args

    def test_omitted_repository_uses_default_with_registered_credential(self):
        args = self.run_push({"files": [{"local_file": self.local_file(), "path": "y.md"}]})
        self.assertEqual(args.args[0], ENTRY["repository"])
        self.assertEqual(args.kwargs.get("credential"), ("oauth2", "secret"))

    def test_registered_name_resolves(self):
        args = self.run_push({"repository": "上云",
                              "files": [{"local_file": self.local_file(), "path": "y.md"}]})
        self.assertEqual(args.args[0], ENTRY["repository"])
        self.assertEqual(args.kwargs.get("credential"), ("oauth2", "secret"))

    def test_request_credential_wins_over_registry(self):
        args = self.run_push({"repository": "winnexo-etl-new", "credential": {"token": "mine"},
                              "files": [{"local_file": self.local_file(), "path": "y.md"}]})
        self.assertEqual(args.kwargs.get("credential"), ("oauth2", "mine"))

    def test_no_registry_and_no_repository_rejected(self):
        with patch("git_operations.load_registry", return_value=({}, None)), \
             self.assertRaises(ValueError):
            git_operations.push({"files": [{"local_file": self.local_file(), "path": "y.md"}]})

    def local_file(self):
        handle = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False)
        handle.write("# test")
        handle.close()
        self.addCleanup(Path(handle.name).unlink)
        return handle.name


if __name__ == "__main__":
    unittest.main()
