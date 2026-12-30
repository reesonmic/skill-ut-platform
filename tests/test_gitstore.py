# -*- coding: utf-8 -*-
"""gitstore 平台自测（非 skill 单测）。用本地 bare 仓库作远端，确定性、无需网络。

运行：py tests/test_gitstore.py   （也兼容 pytest：py -m pytest tests/test_gitstore.py）
覆盖：ensure_repo/publish/远端校验、往返 materialize、并发 rebase 冲突取本地、
      push 失败降级不抛、token 不入日志/URL 掩码。
"""
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask  # noqa: E402

from skillut.core.gitstore import GitStore, _auth_url, _safe  # noqa: E402
from skillut.core.store import Store  # noqa: E402
from skillut.models import db as _db  # noqa: E402

_CTXS = []


def _new_store(db_file):
    """按 sqlite 文件建独立 Flask app 上下文并返回 Store（适配 SQLAlchemy 版）。"""
    app = Flask("gitstore-test")
    app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///" + db_file.replace("\\", "/")
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    _db.init_app(app)
    ctx = app.app_context()
    ctx.push()
    _db.create_all()
    _CTXS.append((app, ctx))
    return Store(_db)


def _close_stores():
    while _CTXS:
        app, ctx = _CTXS.pop()
        _db.session.remove()
        _db.engine.dispose()
        ctx.pop()

CONTRACT = {
    "skill_code": "demo-skill", "skill_name": "演示技能", "skill_version": "1.0.0",
    "class": "R", "side_effect": "none", "reviewed": True, "systems": [],
}
CASES = [
    {"case_id": "C-01", "template": "C-01", "name": "正常路径", "level": "必",
     "sources": ["A"], "assertion": "输出含 result", "origin": "ai",
     "payload": {"q": "你好"}, "expected": {"ok": True}},
    {"case_id": "UP#1", "template": "C-13", "name": "人工用例", "level": "选",
     "sources": ["B"], "assertion": "", "origin": "manual"},
]


def _bare(path):
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", path], check=True,
                   capture_output=True, text=True, encoding="utf-8", errors="replace")
    return path


def _show(bare, rel, branch="main"):
    p = subprocess.run(["git", "--git-dir", bare, "show", f"{branch}:{rel}"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return p.stdout if p.returncode == 0 else None


def _seed_store(db_path):
    st = _new_store(db_path)
    sid = st.upsert_skill(CONTRACT)
    st.replace_cases(sid, CASES)
    eid = st.create_execution(sid, "execute", False, None)
    st.update_execution(eid, status="done", report_html="<html>报告</html>",
                        results=[{"case_id": "C-01", "verdict": "PASS", "facts": {"totalTokens": 10}}],
                        metrics={"functional_pass_rate": 1.0}, gates={"overall": "MET"},
                        token_total=10, duration_total=1.5, finished_at="2026-12-22 10:00:00")
    st.append_log(eid, "▶ 开始执行")
    st.append_log(eid, "◀ 完成 C-01 PASS")
    return st, sid, eid


def test_roundtrip_and_materialize(tmp):
    bare = _bare(os.path.join(tmp, "remote.git"))
    wd1 = os.path.join(tmp, "wd1")
    st, sid, eid = _seed_store(os.path.join(tmp, "db1.sqlite"))

    gs = GitStore(repo_url=bare, workdir=wd1, branch="main", enabled=True)
    gs.ensure_repo()
    r1 = gs.publish_skill(st, sid)
    assert r1["status"] == "pushed", r1
    r2 = gs.publish_execution(st, eid)
    assert r2["status"] == "pushed", r2

    # 远端内容校验
    assert _show(bare, "skills/demo-skill/contract.yaml") is not None
    assert "演示技能" in _show(bare, "skills/demo-skill/contract.yaml")
    assert "正常路径" in _show(bare, "skills/demo-skill/cases.yaml")
    assert _show(bare, f"executions/demo-skill/{eid}/report.html").startswith("<html>")
    assert "开始执行" in _show(bare, f"executions/demo-skill/{eid}/logs.txt")
    idx = json.loads(_show(bare, "index.json"))
    assert idx["skills"][0]["code"] == "demo-skill"
    assert idx["skills"][0]["executions"][0]["status"] == "done"

    # 换机：全新 workdir + 全新空 DB → pull + materialize 应完整重建
    wd2 = os.path.join(tmp, "wd2")
    st2 = _new_store(os.path.join(tmp, "db2.sqlite"))
    assert st2.list_skills() == []
    gs2 = GitStore(repo_url=bare, workdir=wd2, branch="main", enabled=True)
    gs2.ensure_repo()
    stat = gs2.materialize(st2)
    assert stat["skills"] == 1 and stat["executions"] == 1, stat

    sk = st2.get_skill(code="demo-skill")
    assert sk and sk["contract"]["skill_name"] == "演示技能"
    cases = st2.list_cases(sk["id"])
    assert len(cases) == 2 and {c["case_key"] for c in cases} == {"C-01", "UP#1"}
    manual = next(c for c in cases if c["origin"] == "manual")
    assert manual["name"] == "人工用例"
    ex = st2.get_execution(eid)
    assert ex["status"] == "done" and ex["report_html"].startswith("<html>")
    assert ex["results"][0]["verdict"] == "PASS"
    assert st2.get_log_lines(eid) == ["▶ 开始执行", "◀ 完成 C-01 PASS"]
    print("  ✓ roundtrip_and_materialize")


def test_rebase_conflict_takes_local(tmp):
    bare = _bare(os.path.join(tmp, "remote2.git"))
    st, sid, _ = _seed_store(os.path.join(tmp, "db3.sqlite"))

    gsA = GitStore(repo_url=bare, workdir=os.path.join(tmp, "A"), branch="main", enabled=True)
    gsA.ensure_repo()
    assert gsA.publish_skill(st, sid)["status"] == "pushed"

    gsB = GitStore(repo_url=bare, workdir=os.path.join(tmp, "B"), branch="main", enabled=True)
    gsB.ensure_repo()  # 拉到 A 的 v1

    # B 本地改用例为「B版」，暂不推
    st.replace_cases(sid, [dict(CASES[0], name="B版用例")])
    gsB.export_cases("demo-skill", st.list_cases(sid))

    # A 抢先把同一文件改成「A版」并推送（远端领先）
    st.replace_cases(sid, [dict(CASES[0], name="A版用例")])
    gsA.export_cases("demo-skill", st.list_cases(sid))
    gsA.rebuild_index(st)
    assert gsA.commit_push("A 抢先推送")["status"] == "pushed"
    assert "A版用例" in _show(bare, "skills/demo-skill/cases.yaml")

    # B 提交推送：fetch→rebase 冲突→取本地(B版)→push
    res = gsB.commit_push("B 冲突推送")
    assert res["status"] == "pushed", res
    assert "B版用例" in _show(bare, "skills/demo-skill/cases.yaml"), "冲突应取本地重导出版本"
    print("  ✓ rebase_conflict_takes_local")


def test_push_failure_degrades(tmp):
    bad = os.path.join(tmp, "no-such-remote.git")  # 不存在
    st, sid, _ = _seed_store(os.path.join(tmp, "db4.sqlite"))
    gs = GitStore(repo_url=bad, workdir=os.path.join(tmp, "wdBad"), branch="main", enabled=True)
    gs.ensure_repo()  # 空/不可达远端 → 本地初始提交，不抛
    res = gs.publish_skill(st, sid)
    assert res["status"] == "error", res           # 降级为 error，不抛断
    assert gs.sync_status()["pending"] >= 1
    assert gs.sync_status()["last_error"]
    # 本地 DB 数据完好
    assert st.get_skill(code="demo-skill") is not None
    print("  ✓ push_failure_degrades")


def test_token_not_leaked():
    cred = ("alice", "ghp_SUPERSECRET123")
    url = _auth_url("https://github.com/o/r.git", cred)
    assert "ghp_SUPERSECRET123" in url  # 一次性远端 URL 内嵌 token（用于推送）
    gs = GitStore(repo_url="https://github.com/o/r.git", workdir="/tmp/x",
                  branch="main", credential=cred, enabled=True)
    # 掩码后的 repo_url 不含 token
    assert "SUPERSECRET" not in gs.sync_status()["repo_url"]
    # _scrub 清洗任意含 token 的文本（如 git stderr）
    scrubbed = gs._scrub("fatal: auth failed for https://alice:ghp_SUPERSECRET123@github.com/o/r.git")
    assert "ghp_SUPERSECRET123" not in scrubbed
    assert "***" in scrubbed
    # SSH 地址不拼 token
    assert _auth_url("git@github.com:o/r.git", cred) == "git@github.com:o/r.git"
    print("  ✓ token_not_leaked")


def test_safe_naming():
    assert _safe("demo-skill") == "demo-skill"
    assert _safe("a/b\\c:d") == "a_b_c_d"
    assert _safe(None) == "_"
    assert "/" not in _safe("../../etc")
    print("  ✓ safe_naming")


def main():
    with tempfile.TemporaryDirectory(prefix="gitstore_test_", ignore_cleanup_errors=True) as tmp:
        print("运行 gitstore 平台自测：")
        test_roundtrip_and_materialize(tmp)
        test_rebase_conflict_takes_local(tmp)
        test_push_failure_degrades(tmp)
    _close_stores()
    test_token_not_leaked()
    test_safe_naming()
    print("全部通过 ✓")


if __name__ == "__main__":
    main()
