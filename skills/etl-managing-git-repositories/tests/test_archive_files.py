"""Exercise the public CLI against temporary, local Git repositories."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


CLI = Path(__file__).resolve().parents[1] / "scripts" / "archive_files.py"


class ArchiveIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.remote = root / "archive.git"
        self.work = root / "source"
        self.work.mkdir()
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                        GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid",
                        GIT_TERMINAL_PROMPT="0")
        self.git("init", "--bare", str(self.remote))
        self.git("symbolic-ref", "HEAD", "refs/heads/trunk", cwd=self.remote)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.work, env=self.env,
                              capture_output=True, check=True).stdout

    def seed(self):
        self.git("init")
        self.git("symbolic-ref", "HEAD", "refs/heads/trunk")
        (self.work / "keep.txt").write_bytes(b"keep me")
        (self.work / "run.sh").write_bytes(b"old script")
        (self.work / "run.sh").chmod(0o755)
        (self.work / "folder").mkdir()
        (self.work / "folder" / "prior").write_bytes(b"preserve directory")
        (self.work / "pointer").symlink_to("folder")
        (self.work / ".gitattributes").write_bytes(b"*.txt text eol=lf\n")
        self.git("add", ".")
        self.git("commit", "-m", "Existing archive")
        self.git("push", str(self.remote), "HEAD:refs/heads/trunk")
        return self.head("trunk")

    def head(self, branch):
        return self.git("rev-parse", f"refs/heads/{branch}", cwd=self.remote).decode().strip()

    def content(self, revision, path):
        return self.git("show", f"{revision}:{path}", cwd=self.remote)

    def archive(self, *args, manifest=None, success=True):
        payload = json.dumps(manifest, ensure_ascii=False) if manifest is not None else ""
        proc = subprocess.run([sys.executable, "-B", str(CLI), "--repo", str(self.remote), *args],
                              input=payload, cwd=self.work, env=self.env, text=True, capture_output=True)
        self.assertEqual(proc.returncode == 0, success, proc.stdout + proc.stderr)
        result = json.loads(proc.stdout)
        self.assertIs(result["remote_verified"], success)
        if not success:
            self.assertEqual(result["status"], "failed")
        return result

    def test_default_branch_exact_bytes_and_idempotent_retry(self):
        initial = self.seed()
        data = {"资料 目录/说明.txt": "第一行\r\n第二行\r\n".encode(),
                "附件.bin": bytes(range(256)), "空 文件": b""}
        (self.work / "说明.txt").write_bytes(data["资料 目录/说明.txt"])
        (self.work / "附件.bin").write_bytes(data["附件.bin"])
        (self.work / "空 文件").write_bytes(b"")
        (self.work / "keep.txt").write_bytes(b"uncommitted edit")
        before = self.git("status", "--porcelain", "-z")
        args = ["--message", "归档三项", "--file", "说明.txt", "资料 目录/说明.txt",
                "--file", "附件.bin", "--file", "空 文件"]
        result = self.archive(*args)
        self.assertEqual((result["status"], result["branch"]), ("committed", "trunk"))
        tip = self.head("trunk")
        self.assertEqual((result["commit"], result["verified_head"]), (tip, tip))
        self.assertEqual(self.git("rev-parse", tip + "^", cwd=self.remote).decode().strip(), initial)
        self.assertEqual({item["path"]: item["sha256"] for item in result["files"]},
                         {path: hashlib.sha256(blob).hexdigest() for path, blob in data.items()})
        for path, blob in data.items():
            self.assertEqual(self.content(tip, path), blob)
        self.assertEqual(self.content(tip, "keep.txt"), b"keep me")
        self.assertEqual(self.git("status", "--porcelain", "-z"), before)
        repeated = self.archive(*args)
        self.assertEqual(repeated["status"], "already_present")
        self.assertEqual(self.head("trunk"), tip)

    def test_update_and_existing_executable_mode(self):
        self.seed()
        (self.work / "replacement").write_bytes(b"new script\n")
        result = self.archive("--branch", "trunk", manifest=[
            {"local_file": "replacement", "path": "run.sh"}])
        tip = result["verified_head"]
        self.assertEqual(self.content(tip, "run.sh"), b"new script\n")
        self.assertEqual(self.git("ls-tree", tip, "run.sh", cwd=self.remote).split()[0], b"100755")
        self.assertEqual(self.content(tip, "folder/prior"), b"preserve directory")

    def test_new_branch_inherits_default_and_preserves_default(self):
        initial = self.seed()
        (self.work / "extra.md").write_bytes(b"new")
        result = self.archive("--branch", "archive/feature", manifest=["extra.md"])
        self.assertEqual(result["status"], "committed")
        self.assertEqual(self.head("trunk"), initial)
        self.assertEqual(result["verified_head"], self.head("archive/feature"))
        self.assertEqual(self.content("archive/feature", "keep.txt"), b"keep me")
        self.assertEqual(self.content("archive/feature", "extra.md"), b"new")

    def test_new_branch_is_published_even_if_file_matches_base(self):
        initial = self.seed()
        result = self.archive("--branch", "archive/snapshot", "--file", "keep.txt")
        self.assertEqual(result["verified_head"], self.head("archive/snapshot"))
        self.assertEqual(self.content("archive/snapshot", "keep.txt"), b"keep me")
        self.assertEqual(self.head("trunk"), initial)

    def test_empty_remote_explicit_initial_branch(self):
        (self.work / "a").write_bytes(b"first")
        result = self.archive("--branch", "trunk", manifest=[{"local_file": "a"}])
        self.assertEqual(result["status"], "committed")
        self.assertEqual(self.content(self.head("trunk"), "a"), b"first")
        self.assertEqual(self.git("rev-list", "--count", "trunk", cwd=self.remote).strip(), b"1")

    def test_rejected_push_is_not_a_verified_receipt(self):
        initial = self.seed()
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        (self.work / "blocked").write_bytes(b"new")
        self.archive("--file", "blocked", success=False)
        self.assertEqual(self.head("trunk"), initial)

    def test_verified_head_is_read_after_push(self):
        self.seed()
        hook = self.remote / "hooks" / "post-receive"
        hook.write_text("""#!/bin/sh
set -e
read old new ref
tree=$(git rev-parse "$new^{tree}")
audit=$(git commit-tree "$tree" -p "$new" -m "Record receipt")
git update-ref "$ref" "$audit" "$new"
""")
        hook.chmod(0o755)
        (self.work / "note").write_bytes(b"new")
        result = self.archive("--file", "note")
        tip = self.head("trunk")
        self.assertEqual(result["verified_head"], tip)
        self.assertEqual(self.git("rev-parse", tip + "^", cwd=self.remote).decode().strip(), result["commit"])
        self.assertEqual(self.content(tip, "note"), b"new")

    def test_invalid_batches_leave_branch_untouched(self):
        initial = self.seed()
        (self.work / "a").write_bytes(b"sample")
        good = {"local_file": "a", "path": "good/a.txt"}
        cases = [
            [],
            [good, {"local_file": "missing", "path": "other.txt"}],
            [good, {"local_file": "a", "path": "good/a.txt"}],
            [good, {"local_file": "a", "path": "../outside"}],
            [good, {"local_file": "a", "path": "keep.txt/subfile"}],
            [good, {"local_file": "a", "path": "folder"}],
            [good, {"local_file": "a", "path": "pointer"}],
            [good, {"local_file": "a", "path": "pointer/nested"}],
            [good, {"local_file": "a", "path": ".git/config"}],
            [good, {"local_file": "a", "path": "good/a.txt/child"}],
        ]
        for manifest in cases:
            with self.subTest(manifest=manifest):
                self.archive(manifest=manifest, success=False)
                self.assertEqual(self.head("trunk"), initial)


if __name__ == "__main__":
    unittest.main()
