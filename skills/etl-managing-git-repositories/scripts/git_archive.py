"""Archive exact file bytes in one Git commit and verify the remote branch."""

import hashlib
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import tempfile
import time
from urllib.parse import quote, urlsplit, urlunsplit


class ArchiveError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class TransportError(ArchiveError):
    """Git lost contact with the remote."""


def _transient(stderr):
    stderr = stderr.lower()
    messages = (b"timed out", b"timeout", b"connection reset", b"connection refused",
                b"remote end hung up", b"could not resolve host", b"temporary failure",
                b"failed to connect", b"error: 429", b"error: 500", b"error: 502",
                b"error: 503", b"error: 504")
    return any(message in stderr for message in messages)


# Hooks and callers may export these. The archive must use its own object store and index.
_REPO_ENV = {
    "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX", "GIT_SHALLOW_FILE",
    "GIT_QUARANTINE_PATH", "GIT_GRAFT_FILE", "GIT_REPLACE_REF_BASE", "GIT_INDEX_VERSION",
}


def _git(cwd, *args, check=True, stdin=None, stdout=subprocess.PIPE):
    env = {key: value for key, value in os.environ.items() if key not in _REPO_ENV}
    env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    attempts = 4 if args[0] in {"fetch", "ls-remote"} else 1
    for attempt in range(attempts):
        try:
            process = subprocess.run(
                ["git", "--literal-pathspecs", *args], cwd=cwd, env=env,
                stdin=stdin if stdin is not None else subprocess.DEVNULL,
                stdout=stdout, stderr=subprocess.PIPE, timeout=180,
            )
            rejected = args[0] == "push" and (b"[rejected]" in process.stdout or b"[remote rejected]" in process.stdout)
            if not process.returncode or rejected or not _transient(process.stderr):
                break
        except subprocess.TimeoutExpired:
            pass
        except OSError as exc:
            raise ArchiveError("GIT_ERROR", "Git 未能启动，请核对客户端与权限。") from exc
        if attempt + 1 == attempts:
            reason = "重试 3 次仍失败" if attempts == 4 else "未取得可核实的回执"
            raise TransportError("GIT_ERROR", f"Git {args[0]} {reason}。")
        time.sleep(2 ** attempt)
    if check and process.returncode:
        # Git diagnostics can contain a credential-bearing URL or credential-helper output.
        raise ArchiveError("GIT_ERROR", f"Git {args[0]} 未成功，请核对仓库、分支、权限及连接。")
    return process


def _auth_url(repository, credential):
    """Embed an HTTP credential in a private remote URL used only for Git commands.

    Receipts and errors keep the clean repository URL; the credential never
    reaches request parameters, logs, or output. Non-HTTP remotes reject
    credentials instead of silently misusing them.
    """
    if not credential:
        return repository
    username, token = credential
    parts = urlsplit(repository)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ArchiveError("INVALID_INPUT", "HTTP 凭证只适用于 http/https 仓库地址。")
    netloc = f"{quote(username, safe='')}:{quote(token, safe='')}@{parts.netloc}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _value(cwd, *args):
    return _git(cwd, *args).stdout.strip().decode("ascii")


def _target(cwd, repository, branch):
    if branch is not None:
        if not branch or branch.startswith("-") or branch == "HEAD" or _git(
            cwd, "check-ref-format", "refs/heads/" + branch, check=False
        ).returncode:
            raise ArchiveError("INVALID_INPUT", "目标分支名无效。")
    names = ["HEAD", "refs/heads/" + branch] if branch else ["HEAD"]
    listing = _git(cwd, "ls-remote", "--symref", "--", repository, *names).stdout
    default = None
    heads = {}
    for line in listing.decode("utf-8", "surrogateescape").splitlines():
        value, name = line.split("\t", 1)
        if value.startswith("ref: refs/heads/") and name == "HEAD":
            default = value[len("ref: refs/heads/"):]
        elif not value.startswith("ref: "):
            heads[name] = value
    branch = branch or default
    if not branch:
        raise ArchiveError("INVALID_INPUT", "无法确定远端默认分支，请显式指定目标分支。")
    ref = "refs/heads/" + branch
    exists = ref in heads or (branch == default and "HEAD" in heads)
    base_ref = ref if exists else ("refs/heads/" + default if default and "HEAD" in heads else None)
    if base_ref is None and _git(cwd, "ls-remote", "--heads", "--", repository).stdout:
        raise ArchiveError("INVALID_INPUT", "远端已有分支但默认分支无法确定，请指定已有分支或修复远端 HEAD。")
    oid = heads.get(ref) or heads.get("HEAD", "")
    return branch, base_ref, exists, len(oid) == 64


def _entry(cwd, commit, path):
    row = _git(cwd, "ls-tree", "-z", "--full-tree", commit, "--", path).stdout
    if not row:
        return None
    metadata, _, actual = row[:-1].partition(b"\t")
    if actual != os.fsencode(path):
        raise ArchiveError("GIT_ERROR", "无法精确定位归档文件路径。")
    mode, _, oid = metadata.decode("ascii").split()
    return mode, oid


def _prepare_tree(cwd, base, files):
    """Build the tree from the existing commit; filters and checkouts never alter file bytes."""
    _git(cwd, "read-tree", base or "--empty")
    checked_dirs = set()
    entries = []
    for item in files:
        name = item["path"]
        if base:
            for parent in reversed(PurePosixPath(name).parents):
                prefix = str(parent)
                if prefix == "." or prefix in checked_dirs:
                    continue
                info = _entry(cwd, base, prefix)
                if info and info[0] != "040000":
                    raise ArchiveError("CONFLICT", f"目标父路径不是普通目录：{prefix}")
                checked_dirs.add(prefix)
        previous = _entry(cwd, base, name) if base else None
        if previous and previous[0] not in ("100644", "100755"):
            raise ArchiveError("CONFLICT", f"目标路径不是普通文件：{name}")
        with Path(item["local_file"]).open("rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ArchiveError("INVALID_INPUT", f"归档来源必须是普通文件：{name}")
            blob = _git(cwd, "hash-object", "-w", "--stdin", stdin=source).stdout.strip().decode("ascii")
            after = os.fstat(source.fileno())
            if (before.st_size, before.st_ctime_ns) != (after.st_size, after.st_ctime_ns):
                raise ArchiveError("INVALID_INPUT", f"读取期间本地文件发生变化，请重新归档：{name}")
        mode = previous[0] if previous else ("100755" if before.st_mode & stat.S_IXUSR else "100644")
        _git(cwd, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{name}")
        entries.append((name, mode, blob))
    return _value(cwd, "write-tree"), entries


def _commit(cwd, tree, base, message):
    for key, fallback in (("user.name", "Git Archive"), ("user.email", "git-archive@localhost")):
        if not _git(cwd, "config", "--get", key, check=False).stdout.strip():
            _git(cwd, "config", "--local", key, fallback)
    parents = ["-p", base] if base else []
    return _value(cwd, "commit-tree", tree, *parents, "-m", message)


def _remote_head(cwd, repository, ref):
    lookup = _git(cwd, "ls-remote", "--exit-code", "--refs", "--", repository, ref, check=False)
    if lookup.returncode == 2:
        return None
    if lookup.returncode:
        raise ArchiveError("GIT_ERROR", "无法读取目标仓库分支，请核对地址、认证和连接。")
    _git(cwd, "fetch", "--no-tags", "--recurse-submodules=no", "--", repository, ref)
    return _value(cwd, "rev-parse", "FETCH_HEAD^{commit}")


def _contains(cwd, head, commit):
    status = _git(cwd, "merge-base", "--is-ancestor", commit, head, check=False).returncode
    if status not in (0, 1):
        raise ArchiveError("NOT_VERIFIED", "无法判定目标分支与本地提交的历史关系。")
    return status == 0


def _push_verified(cwd, repository, ref, commit, before):
    """Retry the same commit only after checking the original remote branch."""
    for attempt in range(4):
        transient = False
        error = None
        try:
            push = _git(cwd, "push", "--porcelain", "--no-force", "--no-follow-tags", "--no-mirror",
                        "--recurse-submodules=no", "--", repository, f"{commit}:{ref}", check=False)
            if b"[rejected]" in push.stdout or b"failed to update ref" in push.stdout:
                error = ArchiveError("CONFLICT", "目标分支已更新，请核对远端历史。")
            elif b"[remote rejected]" in push.stdout:
                error = ArchiveError("GIT_ERROR", "远端拒绝推送，请核对分支权限或仓库策略。")
        except TransportError:
            transient = True
        try:
            head = _remote_head(cwd, repository, ref)
            if head is not None and _contains(cwd, head, commit):
                return head
        except ArchiveError as exc:
            raise ArchiveError("NOT_VERIFIED", f"无法核实原推送结果。{exc}") from exc
        if error:
            raise error
        if head != before:
            raise ArchiveError("CONFLICT", "目标分支已变化，请重新核对推送范围。")
        if not transient:
            raise ArchiveError("NOT_VERIFIED", "远端分支未包含本次提交，请核对推送结果。")
        if attempt == 3:
            raise ArchiveError("GIT_ERROR", "推送重试 3 次仍失败，已查实目标分支未包含本次提交。")
        time.sleep(2 ** attempt)


def _verify_files(cwd, head, entries):
    files = []
    for name, mode, blob in entries:
        if _entry(cwd, head, name) != (mode, blob):
            raise ArchiveError("NOT_VERIFIED", f"远端归档文件与清单内容不一致：{name}")
        # Stream binary content through a temporary file. Memory usage is independent of file size.
        digest = hashlib.sha256()
        with tempfile.TemporaryFile() as data:
            _git(cwd, "cat-file", "blob", blob, stdout=data)
            data.seek(0)
            for block in iter(lambda: data.read(1024 * 1024), b""):
                digest.update(block)
        files.append({"path": name, "sha256": digest.hexdigest()})
    return files


def archive(repository, branch, message, files, credential=None):
    """Archive a prevalidated list of local_file/path pairs; return a verified receipt."""
    remote = _auth_url(repository, credential)
    with tempfile.TemporaryDirectory(prefix="git-file-archive-") as cwd:
        branch, base_ref, exists, sha256_repo = _target(cwd, remote, branch)
        init_args = ["--object-format=sha256"] if sha256_repo else []
        _git(cwd, "init", "--bare", "--template=", *init_args)
        _git(cwd, "remote", "add", "origin", remote)
        base = None
        if base_ref:
            _git(cwd, "fetch", "--no-tags", "--depth=1", "origin", base_ref)
            base = _value(cwd, "rev-parse", "FETCH_HEAD^{commit}")
        tree, entries = _prepare_tree(cwd, base, files)
        changed = not base or tree != _value(cwd, "rev-parse", base + "^{tree}")
        commit = _commit(cwd, tree, base, message) if changed else base
        pushed = changed or not exists

        ref = "refs/heads/" + branch
        if pushed:
            head = _push_verified(cwd, remote, ref, commit, base if exists else None)
        else:
            head = _remote_head(cwd, remote, ref)
            if head is None or not _contains(cwd, head, commit):
                raise ArchiveError("NOT_VERIFIED", "远端分支未包含本次归档提交。")
        try:
            receipts = _verify_files(cwd, head, entries)
        except (ArchiveError, OSError) as exc:
            raise ArchiveError("NOT_VERIFIED", f"未能核实目标分支和全部归档文件。{exc}") from exc

        return {
            "status": "committed" if pushed else "already_present", "repository": repository,
            "branch": branch, "commit": commit, "verified_head": head,
            "remote_verified": True, "files": receipts,
        }
