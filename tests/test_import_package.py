# -*- coding: utf-8 -*-
"""多技能包导入回归测试（平台自测，非 skill 单测）。

守护两个已修缺陷：
  1. 多技能 zip 只解析出一个（parser 取最短路径 SKILL.md）→ import_package 应导入全部。
  2. import_skill 里 git 挂钩引用未定义变量 pkg → NameError（rebase 语义冲突残留）。
git 默认未配置(enabled=False)，_git_publish 直接降级，测试不触网、不写远端。

运行：py tests/test_import_package.py
"""
import os
import shutil
import sys
import tempfile
import zipfile

TMP_HOME = tempfile.mkdtemp(prefix="imp_pkg_home_")
os.environ["SKILLUT_HOME"] = TMP_HOME
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import importlib  # noqa: E402
import skillut.core.service as svcmod  # noqa: E402
importlib.reload(svcmod)  # 让 RUNTIME_HOME/SKILLS_DIR 读到临时 HOME
from skillut.web import create_app  # noqa: E402


def _new_app():
    from unittest.mock import patch
    with patch.object(svcmod, "build_gitstore", return_value=None):
        app = create_app(database_uri="sqlite:///:memory:")
    app.config.update(TESTING=True, LOGIN_DISABLED=True)
    ctx = app.app_context()
    ctx.push()
    return app, ctx


def _close_app(app, ctx):
    from skillut.models import db
    db.session.remove()
    db.engine.dispose()
    ctx.pop()

SKILLS = {
    "etl-alpha": ("Alpha 技能", "# Alpha\n\n## inputs\n- a\n"),
    "etl-beta": ("Beta 技能", "# Beta\n\n## inputs\n- b\n"),
    "etl-gamma": ("Gamma 技能", "# Gamma\n\n## inputs\n- c\n"),
}


def _make_skill_dir(root, code, name, body):
    d = os.path.join(root, code)
    os.makedirs(os.path.join(d, "assets"), exist_ok=True)
    with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write(f"---\nname: {code}\ndescription: {name}\nversion: v1.0\n---\n{body}")
    return d


def _build_zip(zip_path):
    """构造顶层为 skill/ 的多技能 zip（含 __MACOSX 与 .DS_Store 噪声，模拟真实打包）。"""
    stage = tempfile.mkdtemp(prefix="imp_pkg_stage_")
    try:
        top = os.path.join(stage, "skill")
        os.makedirs(top, exist_ok=True)
        for code, (name, body) in SKILLS.items():
            _make_skill_dir(top, code, name, body)
        with open(os.path.join(top, ".DS_Store"), "wb") as f:
            f.write(b"\x00noise")
        macosx = os.path.join(stage, "__MACOSX", "skill")
        os.makedirs(macosx, exist_ok=True)
        with open(os.path.join(macosx, "._.DS_Store"), "wb") as f:
            f.write(b"\x00")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for root, _, files in os.walk(stage):
                for fn in files:
                    full = os.path.join(root, fn)
                    z.write(full, os.path.relpath(full, stage).replace(os.sep, "/"))
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def test_multi_skill_zip(tmp):
    app, ctx = _new_app()
    svc = app.extensions["svc"]
    try:
        zip_path = os.path.join(tmp, "skill.zip")
        _build_zip(zip_path)

        sids = svc.import_package(zip_path)
        codes = sorted(s["code"] for s in svc.list_skills())
        assert len(sids) == 3, f"应导入 3 个技能，实际 {len(sids)}: {codes}"
        assert codes == sorted(SKILLS.keys()), codes

        # 每个技能 package_path 指向解压后的持久目录且存在 SKILL.md
        for s in svc.list_skills():
            assert s["package_path"] and os.path.isdir(s["package_path"]), s
            assert os.path.isfile(os.path.join(s["package_path"], "SKILL.md")), s

        # 幂等重导：再次导入不新增、不报错（走 existing 提前返回分支，此前会 NameError）
        sids2 = svc.import_package(zip_path)
        assert len(sids2) == 3
        assert len(svc.list_skills()) == 3, "重导不应产生重复技能"
    finally:
        _close_app(app, ctx)
    print("  ✓ multi_skill_zip（导入3个 + 幂等重导无 NameError）")


def test_single_skill_dir_still_works(tmp):
    app, ctx = _new_app()
    svc = app.extensions["svc"]
    try:
        d = _make_skill_dir(os.path.join(tmp, "single"), "etl-solo", "Solo 技能", "# Solo\n")
        sids = svc.import_package(d)
        assert len(sids) == 1
        assert svc.get_skill(code="etl-solo") is not None
    finally:
        _close_app(app, ctx)
    print("  ✓ single_skill_dir（向后兼容单技能目录）")


def main():
    tmp = tempfile.mkdtemp(prefix="imp_pkg_")
    try:
        print("运行多技能导入回归测试：")
        test_multi_skill_zip(tmp)
        test_single_skill_dir_still_works(tmp)
        print("全部通过 ✓")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(TMP_HOME, ignore_errors=True)


if __name__ == "__main__":
    main()
