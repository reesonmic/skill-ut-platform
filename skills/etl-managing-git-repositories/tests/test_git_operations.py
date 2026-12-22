"""Exercise the operation-level JSON interface against disposable Git repositories."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


CLI = Path(__file__).resolve().parents[1] / "scripts" / "git_operations.py"
sys.path.insert(0, str(CLI.parent))
import git_operations
from git_archive import ArchiveError


class GitOperationsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.work = root / "work"
        self.remote = root / "remote.git"
        self.work.mkdir()
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                        GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
        self.git("init", "--bare", str(self.remote))
        self.git("init")
        for repo in (self.work, self.remote):
            self.git("symbolic-ref", "HEAD", "refs/heads/main", repo=repo)
        self.base = self.commit("base")
        self.git("push", str(self.remote), "HEAD:refs/heads/main")

    def git(self, *args, repo=None):
        return subprocess.run(["git", *args], cwd=repo or self.work, env=self.env,
                              text=True, capture_output=True, check=True).stdout.strip()

    def commit(self, value):
        (self.work / "report.txt").write_text(value, encoding="utf-8")
        self.git("add", "report.txt")
        self.git("commit", "-m", value)
        return self.git("rev-parse", "HEAD")

    def invoke(self, *, success=True, **fields):
        payload = {"operation": "push", "repository": str(self.remote), **fields}
        run = subprocess.run([sys.executable, "-B", str(CLI)], cwd=self.work, env=self.env,
                             input=json.dumps(payload), text=True, capture_output=True)
        self.assertEqual(run.returncode == 0, success, run.stdout + run.stderr)
        result = json.loads(run.stdout)
        self.assertIs(result["remote_verified"], success)
        if payload["operation"] == "push":
            self.assertEqual(result["operation"], "push")
        if not success:
            self.assertEqual(result["status"], "failed")
        return result

    def test_push_files_and_retry(self):
        contents = b"first\r\n\x00second"
        (self.work / "sample.bin").write_bytes(contents)
        files = [{"local_file": "sample.bin", "path": "reports/sample.bin"}]
        first = self.invoke(files=files, message="Publish sample")
        tip = self.git("rev-parse", "main", repo=self.remote)
        self.assertEqual((first["status"], first["branch"], first["commit"], first["verified_head"]),
                         ("committed", "main", tip, tip))
        self.assertEqual(first["files"], [{"path": "reports/sample.bin", "sha256": hashlib.sha256(contents).hexdigest()}])
        self.assertEqual(self.git("log", "-1", "--format=%s", "main", repo=self.remote), "Publish sample")
        second = self.invoke(files=files)
        self.assertEqual((second["status"], second["commit"]), ("already_present", tip))

    def test_push_head_only_and_retry_without_touching_worktree(self):
        tip = self.commit("published")
        self.git("tag", "-a", "local-only", "-m", "local tag")
        self.git("config", "push.followTags", "true")
        (self.work / "report.txt").write_text("staged", encoding="utf-8")
        self.git("add", "report.txt")
        (self.work / "report.txt").write_text("unstaged", encoding="utf-8")
        (self.work / "untracked").write_text("local", encoding="utf-8")
        expected_status = self.git("status", "--porcelain")
        result = self.invoke(local_repo=str(self.work))
        self.assertEqual((result["status"], result["branch"], result["commit"], result["verified_head"]),
                         ("committed", "main", tip, tip))
        self.assertNotIn("files", result)
        self.assertEqual(self.git("show", "main:report.txt", repo=self.remote), "published")
        self.assertEqual(self.git("ls-tree", "--name-only", "main", repo=self.remote), "report.txt")
        self.assertEqual(self.git("tag", "--list", repo=self.remote), "")
        self.assertEqual(self.git("status", "--porcelain"), expected_status)
        self.assertEqual(self.invoke(local_repo=str(self.work))["status"], "already_present")
        ancestor = self.invoke(local_repo=str(self.work), source_ref=self.base)
        self.assertEqual((ancestor["status"], ancestor["commit"], ancestor["verified_head"]),
                         ("already_present", self.base, tip))

    def test_select_local_branch_and_new_destination(self):
        self.git("checkout", "-b", "topic")
        tip = self.commit("feature")
        self.git("checkout", "main")
        result = self.invoke(local_repo=str(self.work), source_ref="topic", branch="review/topic")
        self.assertEqual(result["commit"], tip)
        self.assertEqual(self.git("rev-parse", "review/topic", repo=self.remote), tip)
        self.assertEqual(self.git("rev-parse", "main", repo=self.remote), self.base)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), "main")

    def test_diverged_branch_remains_unchanged(self):
        self.git("checkout", "-b", "other")
        published = self.commit("remote change")
        self.git("push", str(self.remote), "HEAD:refs/heads/main")
        self.git("checkout", "main")
        self.commit("local change")
        result = self.invoke(local_repo=str(self.work), success=False)
        self.assertEqual(result["error_code"], "CONFLICT")
        self.assertEqual(self.git("rev-parse", "main", repo=self.remote), published)

    def test_transient_push_budget_and_lost_success_receipt(self):
        tip = self.commit("ready")
        request = {"operation": "push", "repository": str(self.remote), "local_repo": str(self.work)}
        real_run = subprocess.run
        for branch, fail_until, lost_after_write, expected_pushes in (
            ("expired", 4, False, 4), ("recovered", 3, False, 4), ("lost-receipt", 1, True, 1),
        ):
            with self.subTest(branch=branch):
                commits = []
                def transport(argv, **kwargs):
                    if argv[2] != "push":
                        return real_run(argv, **kwargs)
                    commits.append(argv[-1].split(":")[0])
                    if len(commits) <= fail_until:
                        if lost_after_write:
                            real_run(argv, **kwargs).check_returncode()
                        return subprocess.CompletedProcess(argv, 1, b"", b"connection reset")
                    return real_run(argv, **kwargs)
                with patch.dict(os.environ, self.env), patch("git_archive.subprocess.run", side_effect=transport), \
                     patch("git_archive.time.sleep"):
                    if branch == "expired":
                        with self.assertRaisesRegex(ArchiveError, "重试 3 次仍失败"):
                            git_operations.push({**request, "branch": branch})
                    else:
                        result = git_operations.push({**request, "branch": branch})
                        self.assertTrue(result["remote_verified"])
                        self.assertEqual(result["verified_head"], tip)
                self.assertEqual(commits, [tip] * expected_pushes)

    def test_invalid_requests_do_not_write_any_refs(self):
        self.commit("unpublished")
        cases = [
            ({"operation": "delete", "branch": "main"}, "UNSUPPORTED_OPERATION"),
            ({"local_repo": str(self.work), "files": ["report.txt"]}, "INVALID_INPUT"),
            ({"local_repo": str(self.work), "message": "unexpected"}, "INVALID_INPUT"),
            ({"files": ["report.txt"], "source_ref": "HEAD"}, "INVALID_INPUT"),
            ({}, "INVALID_INPUT"),
            ({"local_repo": str(self.work), "source_ref": "--all"}, "INVALID_INPUT"),
            ({"local_repo": str(self.work), "branch": "main:refs/heads/extra"}, "INVALID_INPUT"),
        ]
        for request, code in cases:
            with self.subTest(request=request):
                result = self.invoke(success=False, **request)
                self.assertEqual(result["error_code"], code)
                self.assertEqual(self.git("show-ref", repo=self.remote), self.base + " refs/heads/main")


if __name__ == "__main__":
    unittest.main()
