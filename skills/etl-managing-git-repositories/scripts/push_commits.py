"""Push an existing local commit to one branch, then verify its remote ancestry."""

import os
from pathlib import Path
import re
import tempfile

from git_archive import ArchiveError, _auth_url, _contains, _git, _push_verified, _remote_head, _target


def _local_commit(local_repo, source_ref):
    if not isinstance(local_repo, str) or not local_repo.strip():
        raise ArchiveError("INVALID_INPUT", "请提供本地 Git 仓库路径。")
    path = Path(local_repo).expanduser().resolve()
    if not path.is_dir():
        raise ArchiveError("INVALID_INPUT", "本地 Git 仓库目录不存在。")
    git_dir = _git(path, "rev-parse", "--absolute-git-dir", check=False)
    if git_dir.returncode:
        raise ArchiveError("INVALID_INPUT", "本地路径未对应可读取的 Git 仓库。")
    directory = Path(os.fsdecode(git_dir.stdout.removesuffix(b"\n")))
    if path != directory:
        root = _git(path, "rev-parse", "--show-toplevel", check=False)
        if root.returncode or Path(os.fsdecode(root.stdout.removesuffix(b"\n"))).resolve() != path:
            raise ArchiveError("INVALID_INPUT", "请指定本地 Git 仓库根目录或裸仓库目录。")

    ref = "HEAD" if source_ref is None else source_ref
    if not isinstance(ref, str) or not ref or ref.startswith("-") or "\x00" in ref:
        raise ArchiveError("INVALID_INPUT", "source_ref 需要 HEAD、本地分支名或完整提交号。")
    if not re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", ref):
        if ref != "HEAD":
            if ref.startswith("refs/") and not ref.startswith("refs/heads/"):
                raise ArchiveError("INVALID_INPUT", "source_ref 需要本地分支或完整提交号。")
            ref = ref if ref.startswith("refs/heads/") else "refs/heads/" + ref
        resolved = _git(path, "show-ref", "--verify", "--hash", "--", ref, check=False)
        if resolved.returncode:
            raise ArchiveError("INVALID_INPUT", "本地分支不存在或尚无提交。")
        ref = resolved.stdout.strip().decode("ascii")
    commit = _git(path, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}", check=False)
    if commit.returncode or commit.stdout.strip().decode("ascii") != ref.lower():
        raise ArchiveError("INVALID_INPUT", "无法在本地仓库解析要推送的提交。")
    return str(directory), commit.stdout.strip().decode("ascii")


def push_commits(repository, branch, local_repo, source_ref=None, credential=None):
    """Return a verified receipt without altering the source repository's index or refs."""
    directory, commit = _local_commit(local_repo, source_ref)
    remote = _auth_url(repository, credential)
    with tempfile.TemporaryDirectory(prefix="git-commit-push-") as cwd:
        init_args = ["--object-format=sha256"] if len(commit) == 64 else []
        _git(cwd, "init", "--bare", "--template=", *init_args)
        if branch is None:
            branch = _target(cwd, remote, None)[0]
        elif (not isinstance(branch, str) or branch.startswith("-") or branch == "HEAD"
              or "\x00" in branch or _git(cwd, "check-ref-format", "refs/heads/" + branch, check=False).returncode):
            raise ArchiveError("INVALID_INPUT", "目标分支名无效。")
        ref = "refs/heads/" + branch
        _git(cwd, "fetch", "--no-tags", "--recurse-submodules=no", "--", directory, commit)
        head = _remote_head(cwd, remote, ref)
        status = "already_present"
        if head is None or not _contains(cwd, head, commit):
            if head is not None and not _contains(cwd, commit, head):
                raise ArchiveError("CONFLICT", "目标分支与本地提交存在分叉，无法快进推送。")
            head = _push_verified(cwd, remote, ref, commit, head)
            status = "committed"
        return {"status": status, "repository": repository, "branch": branch, "commit": commit,
                "verified_head": head, "remote_verified": True}
