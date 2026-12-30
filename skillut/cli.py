# -*- coding: utf-8 -*-
"""skillut CLI：Skill 单元测试平台入口。

  python -m skillut parse <skill目录或zip>... [--out contracts/]
  python -m skillut gen [--contracts-dir contracts] [--with-optional] [--out results/cases.json]
  python -m skillut run [--runner mock|winnexo] [--execute] [--allow-write] [--skill X] [--case C-01]
  python -m skillut report [--results ...] [--index] [--archive baseline/] [--fail-on not_met]
  python -m skillut doctor [--git-repo URL]
"""
import argparse
import json
import os
import sys

import yaml

from . import parser as skill_parser
from .inputs import build_payload
from .runner import build_runner
from .client import PlatformClient, PlatformError, DEFAULT_SERVER
from .core.service import RUNS_DIR

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _load_templates():
    with open(os.path.join(ROOT, "common_cases.yaml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


def _skill_dirs(skill_root):
    mapping = {}
    if os.path.isdir(skill_root):
        for name in os.listdir(skill_root):
            if os.path.isfile(os.path.join(skill_root, name, "SKILL.md")):
                mapping[name] = os.path.join(skill_root, name)
    return mapping


def cmd_parse(args):
    for path in args.paths:
        parsed = skill_parser.parse_skill(path)
        draft, report, skip = skill_parser.emit_draft(parsed, args.out)
        if skip:
            print(skip)
        else:
            print(f"草稿: {draft}\n解析报告: {report}")
        if args.from_platform:
            from .runner import CliRunner, load_profile
            runner = CliRunner(load_profile(os.path.join(ROOT, "fixtures", "runner_profiles", "winnexo.yaml")))
            ok, reason = runner.available()
            if not ok:
                print(f"  平台交叉校验跳过: {reason}")
                continue
            data, err, code = runner.get_skill(parsed["skill_code"])
            if code != 0 or not data:
                print(f"  skill get 失败: {err[:150]}")
                continue
            args_platform = (data.get("arguments") or [])
            names_p = {a.get("name") for a in args_platform}
            names_d = {c["name"] for c in parsed["inputs"]}
            print(f"  平台 arguments {len(names_p)} 个；草稿命中 {len(names_p & names_d)}；"
                  f"平台独有 {sorted(names_p - names_d)}；草稿独有 {sorted(names_d - names_p)}")


def cmd_gen(args):
    import harness
    templates = _load_templates()
    out = {"contracts_dir": args.contracts_dir, "with_optional": args.with_optional, "skills": {}}
    exit_code = 0
    for fn in sorted(os.listdir(args.contracts_dir)):
        if not fn.endswith((".yaml", ".yml")) or fn.endswith(".draft.yaml"):
            continue
        with open(os.path.join(args.contracts_dir, fn), encoding="utf-8") as f:
            contract = yaml.safe_load(f)
        code = contract.get("skill_code", fn)
        if args.skill and code != args.skill:
            continue
        defects = harness.validate_contract(contract)
        if defects:
            print(f"[FAIL] {code} 契约缺陷: {defects}")
            exit_code = 2
            continue
        cases = harness.expand_cases(contract, templates, args.with_optional)
        materialized = []
        for case in cases:
            payload = build_payload(contract, case, templates)
            materialized.append(dict(case, payload=payload))
        out["skills"][code] = {"class": contract["class"], "cases": materialized}
        print(f"[OK] {code}: {len(materialized)} 条用例已物化")
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"用例清单: {args.out}")
    sys.exit(exit_code)


def cmd_run(args):
    import harness
    doctor = None
    if args.doctor and os.path.isfile(args.doctor):
        with open(args.doctor, encoding="utf-8") as f:
            doctor = json.load(f)
    runner = None
    mode = None
    if args.execute:
        runner = build_runner(args.runner, args.runner_config,
                              fixture_dir=args.fixture_dir)
        ok, reason = runner.available()
        if not ok:
            print(f"runner 不可用: {reason}", file=sys.stderr)
            sys.exit(2)
        mode = "mock" if args.runner == "mock" else "execute"
    ctx = {"skill_dirs": _skill_dirs(args.skill_root)}
    harness.run(args.contracts_dir, os.path.join(ROOT, "common_cases.yaml"), args.out,
                with_optional=args.with_optional, execute=args.execute,
                allow_write=args.allow_write, runner=runner, mode=mode, doctor=doctor,
                skill_filter=set(args.skill) if args.skill else None,
                case_filter=set(args.case) if args.case else None, ctx=ctx)


def cmd_report(args):
    import render_report
    render_report.main_ext(args.results, args.out_dir, index=args.index,
                           archive=args.archive, fail_on=args.fail_on)


def cmd_doctor(args):
    from .doctor import run_doctor
    run_doctor(args.out, skill_root=args.skill_root, git_repo=args.git_repo)


def _cli_app():
    from .core.service import DB_PATH
    from .web.app import create_app

    return create_app(database_uri=os.getenv("DATABASE_URL") or
                      "sqlite:///" + os.path.abspath(DB_PATH))


def cmd_serve(args):
    _cli_app().run(host=args.host, port=args.port)


def cmd_user(args):
    from getpass import getpass
    from werkzeug.security import generate_password_hash
    from .models import User, db

    username = args.username.strip()
    password = args.password if args.password is not None else getpass("密码：")
    if not username or not password:
        raise SystemExit("用户名和密码不能为空")
    with _cli_app().app_context():
        if User.query.filter_by(username=username).first():
            raise SystemExit("用户名已存在")
        db.session.add(User(username=username, password_hash=generate_password_hash(password),
                            is_admin=args.admin))
        db.session.commit()
    print(f"已创建用户 {username}")


def cmd_migrate(args):
    from skillut.core import Service
    import glob
    with _cli_app().app_context():
        svc = Service()
        n = 0
        for p in sorted(glob.glob(os.path.join(ROOT, "contracts", "*.yaml"))):
            if p.endswith(".draft.yaml"):
                continue
            c = yaml.safe_load(open(p, encoding="utf-8"))
            pkg = os.path.join(ROOT, "skills", c.get("skill_code", ""))
            svc.import_skill(pkg if os.path.isdir(pkg) else None, contract_override=c)
            n += 1
        print(f"已迁移 {n} 份契约到 DB")
        for s in svc.list_skills():
            print(f"  {s['code']:36s} 用例 {len(svc.list_cases(s['id']))}")


def cmd_skills(args):
    client = getattr(args, "client", None)
    if client:
        if args.action == "list":
            for s in client.skills_list():
                print(f"{s['id']:3d} {s['code']:36s} {s['class']} {s['name']}")
        elif args.action == "import":
            print(f"导入 skill_id={client.skill_import(args.path)}")
        elif args.action == "delete":
            client.skill_delete(args.id)
            print(f"已删除 skill_id={args.id}")
        return
    from skillut.core import Service
    with _cli_app().app_context():
        svc = Service()
        if args.action == "list":
            for s in svc.list_skills():
                print(f"{s['id']:3d} {s['code']:36s} {s['class']} {s['name']}")
        elif args.action == "import":
            sid = svc.import_skill(args.path)
            print(f"导入 skill_id={sid}")
        elif args.action == "delete":
            svc.delete_skill(args.id)
            print(f"已删除 skill_id={args.id}")


def cmd_cases(args):
    client = getattr(args, "client", None)
    if client:
        if args.action == "list":
            for c in client.cases_list(args.skill):
                print(f"{c['id']:3d} {c['case_key']:10s} {c['level']} {c['origin']:7s} {c['name']}")
        elif args.action == "upload":
            data = json.load(open(args.file, encoding="utf-8"))
            if isinstance(data, dict):
                data = data.get("cases", [data])
            ids = client.cases_upload(args.skill, data, origin=args.origin)
            print(f"导入 {len(ids)} 条用例")
        elif args.action == "delete":
            client.case_delete(args.id)
            print(f"已删除用例 {args.id}")
        return
    from skillut.core import Service
    with _cli_app().app_context():
        svc = Service()
        if args.action == "list":
            for c in svc.list_cases(args.skill):
                print(f"{c['id']:3d} {c['case_key']:10s} {c['level']} {c['origin']:7s} {c['name']}")
        elif args.action == "upload":
            data = json.load(open(args.file, encoding="utf-8"))
            if isinstance(data, dict):
                data = data.get("cases", [data])
            ids = svc.upload_cases(args.skill, data, origin=args.origin)
            print(f"导入 {len(ids)} 条用例")
        elif args.action == "delete":
            svc.delete_case(args.id)
            print(f"已删除用例 {args.id}")


def cmd_executions(args):
    client = getattr(args, "client", None)
    if client:
        if args.action == "list":
            for e in client.exec_list(args.skill):
                print(f"{e['id']:3d} skill={e['skill_id']} {e['status']:8s} {e['mode']} tok={e['token_total']} {e['started_at']}")
        elif args.action == "show":
            e = client.exec_get(args.id)["execution"]
            print(json.dumps({k: e.get(k) for k in ("id", "status", "mode", "metrics", "gates", "error",
                                                    "token_total", "duration_total")}, ensure_ascii=False, indent=2))
        elif args.action == "report":
            html = client.exec_report(args.id)
            out = args.out or f"execution_{args.id}_report.html"
            open(out, "w", encoding="utf-8").write(html)
            print(f"报告已写出: {out}")
        return
    from skillut.core import Service
    with _cli_app().app_context():
        svc = Service()
        if args.action == "list":
            for e in svc.list_executions(args.skill):
                print(f"{e['id']:3d} skill={e['skill_id']} {e['status']:8s} {e['mode']} tok={e['token_total']} {e['started_at']}")
        elif args.action == "show":
            e = svc.get_execution(args.id)
            print(json.dumps({k: e[k] for k in ("id", "status", "mode", "metrics", "gates", "error")}, ensure_ascii=False, indent=2))
        elif args.action == "report":
            html = svc.get_report_html(args.id)
            if html:
                out = args.out or f"execution_{args.id}_report.html"
                open(out, "w", encoding="utf-8").write(html)
                print(f"报告已写出: {out}")
            else:
                print("无报告")


def cmd_exec(args):
    """远程启动执行（平台进程后台跑），可选跟随实时进度。需 --server。"""
    import time
    client = getattr(args, "client", None)
    if not client:
        print(f"exec 需 --server 指定运行中的平台（如 --server {DEFAULT_SERVER}）", file=sys.stderr)
        sys.exit(2)
    if not args.skill:
        print("exec 需 --skill 指定 skill_id", file=sys.stderr)
        sys.exit(2)
    if not args.case and not args.template:
        print("exec 需 --case（用例如 C-13#0）或 --template（如 C-13）至少一个", file=sys.stderr)
        sys.exit(2)
    eid = client.exec_start(args.skill, case_keys=args.case, case_filter=args.template,
                            mode=args.mode, runner=args.runner, allow_write=args.allow_write)
    print(f"已提交执行 #{eid}（平台 {client.base}，mode={args.mode} runner={args.runner}）", flush=True)
    if args.no_follow:
        print(f"查看进度: skillut --server {client.base} executions show --id {eid}")
        return
    seen = 0
    while True:
        log = client.exec_log(eid)
        for line in log["lines"][seen:]:
            print(line, flush=True)
        seen = len(log["lines"])
        if log["status"] in ("done", "blocked", "error", "failed", "stopped", "paused") and not log["running"]:
            break
        time.sleep(3)
    for line in client.exec_log(eid)["lines"][seen:]:
        print(line, flush=True)
    e = client.exec_get(eid)["execution"]
    print(f"\n执行 #{eid} 结束：{e['status']}  token={e.get('token_total')}  耗时={e.get('duration_total')}s", flush=True)
    if e.get("error"):
        print(f"错误: {e['error']}")
    sys.exit(0 if e["status"] == "done" else 1)


def cmd_gitstore(args):
    """运行态 Git 化存储运维：status/config/pull/push/bootstrap（本地 Service）。"""
    from skillut.core import Service
    with _cli_app().app_context():
        _gitstore_action(args, Service())


def _gitstore_action(args, svc):
    a = args.action
    if a == "status":
        cfg = svc.get_git_config()
        st = cfg.get("status", {})
        print(f"启用: {cfg['enabled']}  仓库: {cfg['repo_url'] or '(未配置)'}  分支: {cfg['branch']}")
        print(f"认证: {cfg['auth']}  token: {'已配置' if cfg['token_set'] else '未配置'}")
        print(f"最近推送: {st.get('last_push_at') or '—'}  待推送: {st.get('pending', 0)}")
        if st.get("last_error"):
            print(f"最近错误: {st['last_error']}")
        return
    if a == "config":
        cfg = {}
        if args.repo is not None:
            cfg["repo_url"] = args.repo
        if args.branch is not None:
            cfg["branch"] = args.branch
        if args.enable:
            cfg["enabled"] = True
        if args.disable:
            cfg["enabled"] = False
        if args.token:
            print("提示：命令行传 token 会留在 shell 历史，建议改用 env SKILLUT_GIT_TOKEN "
                  "或 ~/.skillut/git_credentials.json", file=sys.stderr)
            cfg["token"] = args.token
            cfg["username"] = args.username
        if not cfg:
            print("无可更新项（--repo/--branch/--enable/--disable/--token）", file=sys.stderr)
            sys.exit(2)
        out = svc.set_git_config(cfg)
        print(f"已更新 gitstore 配置：启用={out['enabled']} 仓库={out['repo_url']} 分支={out['branch']} "
              f"认证={out['auth']}")
        return
    if a == "pull":
        print("拉取产物仓库并物化到本地 DB …", flush=True)
        r = svc.git_sync_now(kind="pull")
    else:  # push / bootstrap 均为全量导出并推送
        print("全量导出运行态产物并推送 …", flush=True)
        r = svc.git_sync_now(kind="all")
    print(json.dumps(r, ensure_ascii=False, indent=2))
    if r.get("status") == "error":
        sys.exit(1)


def main():
    ap = argparse.ArgumentParser(prog="skillut", description="Skill 单元测试平台")
    ap.add_argument("--server", default=os.environ.get("SKILLUT_SERVER"),
                    help=f"平台地址（远程模式，驱动运行中的 Web 平台）；默认取环境变量 SKILLUT_SERVER，否则本地。如 {DEFAULT_SERVER}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("parse", help="skill 包 → 契约草稿 + 解析报告")
    p.add_argument("paths", nargs="+")
    p.add_argument("--out", default=os.path.join(ROOT, "contracts"))
    p.add_argument("--from-platform", action="store_true", help="用 winnexo skill get 交叉校验 inputs")
    p.set_defaults(func=cmd_parse)

    p = sub.add_parser("gen", help="契约 → 物化用例清单")
    p.add_argument("--contracts-dir", default=os.path.join(ROOT, "contracts"))
    p.add_argument("--with-optional", action="store_true")
    p.add_argument("--skill")
    p.add_argument("--out", default=os.path.join(RUNS_DIR, "cases.json"))
    p.set_defaults(func=cmd_gen)

    p = sub.add_parser("run", help="执行用例（默认 dry-run）")
    p.add_argument("--contracts-dir", default=os.path.join(ROOT, "contracts"))
    p.add_argument("--runner", choices=["mock", "winnexo"], default="mock")
    p.add_argument("--runner-config")
    p.add_argument("--fixture-dir", default=os.path.join(ROOT, "fixtures", "mock_runs"))
    p.add_argument("--execute", action="store_true")
    p.add_argument("--allow-write", action="store_true")
    p.add_argument("--with-optional", action="store_true")
    p.add_argument("--skill", action="append")
    p.add_argument("--case", action="append", help="模板号如 C-01，可重复")
    p.add_argument("--doctor", default=None,
                   help="可选：显式传入 doctor.json 装配 X 源断言适配器。执行通道只依赖 winnexo，与本地系统连通性无关")
    p.add_argument("--skill-root", default=os.path.join(ROOT, "skills"))
    p.add_argument("--out", default=os.path.join(RUNS_DIR, "ut_results.json"))
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("report", help="结果 → 单技能报告 + 总览 + 基线存档")
    p.add_argument("--results", default=os.path.join(RUNS_DIR, "ut_results.json"))
    p.add_argument("--out-dir", default=os.path.join(RUNS_DIR, "report"))
    p.add_argument("--index", action="store_true")
    p.add_argument("--archive", help="基线存档目录如 baseline/")
    p.add_argument("--fail-on", choices=["not_met"], help="门禁 NOT_MET 时退出码非零（CI 用）")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("doctor", help="环境自检")
    p.add_argument("--out", default=os.path.join(RUNS_DIR, "doctor.json"))
    p.add_argument("--skill-root", default=os.path.join(ROOT, "skills"))
    p.add_argument("--git-repo", help="Git 测试仓库地址（登记后 Git 适配器才可用）")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("serve", help="启动 Web 工作台（服务端渲染）")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("migrate", help="迁移现有契约/技能到 SQLite")
    p.set_defaults(func=cmd_migrate)

    p = sub.add_parser("skills", help="技能管理（list/import/delete）")
    p.add_argument("action", choices=["list", "import", "delete"])
    p.add_argument("path", nargs="?", help="import 时的 skill 包路径")
    p.add_argument("--id", type=int, help="delete 时的 skill_id")
    p.set_defaults(func=cmd_skills)

    p = sub.add_parser("cases", help="用例管理（list/upload/delete）")
    p.add_argument("action", choices=["list", "upload", "delete"])
    p.add_argument("--skill", type=int, help="skill_id")
    p.add_argument("--file", help="upload 的 JSON 文件")
    p.add_argument("--origin", default="manual")
    p.add_argument("--id", type=int, help="delete 的用例 id")
    p.set_defaults(func=cmd_cases)

    p = sub.add_parser("executions", help="执行记录（list/show/report）")
    p.add_argument("action", choices=["list", "show", "report"])
    p.add_argument("--skill", type=int)
    p.add_argument("--id", type=int)
    p.add_argument("--out")
    p.set_defaults(func=cmd_executions)

    p = sub.add_parser("exec", help="远程启动执行（需 --server；平台进程后台跑，可跟随进度）")
    p.add_argument("--skill", type=int, required=True, help="skill_id")
    p.add_argument("--case", action="append", help="用例号如 C-13#0，可重复")
    p.add_argument("--template", action="append", help="模板号如 C-13，可重复")
    p.add_argument("--mode", choices=["execute", "dry-run"], default="execute")
    p.add_argument("--runner", choices=["chat", "winnexo", "mock"], default="chat")
    p.add_argument("--allow-write", action="store_true")
    p.add_argument("--no-follow", action="store_true", help="只提交不跟随进度")
    p.set_defaults(func=cmd_exec)

    p = sub.add_parser("user", help="用户管理（create）")
    p.add_argument("action", choices=["create"])
    p.add_argument("--username", required=True, help="用户名")
    p.add_argument("--password", help="密码（省略时交互输入）")
    p.add_argument("--admin", action="store_true", help="设为管理员")
    p.set_defaults(func=cmd_user)

    p = sub.add_parser("gitstore", help="运行态 Git 化存储（status/config/pull/push/bootstrap）")
    p.add_argument("action", choices=["status", "config", "pull", "push", "bootstrap"])
    p.add_argument("--repo", help="产物仓库地址（HTTPS 或 SSH）")
    p.add_argument("--branch", help="分支，默认 main")
    p.add_argument("--enable", action="store_true", help="启用 Git 化存储")
    p.add_argument("--disable", action="store_true", help="停用（回到纯本地）")
    p.add_argument("--token", help="HTTPS token（不推荐命令行传，建议 env/文件）")
    p.add_argument("--username", help="token 对应用户名，默认 oauth2")
    p.set_defaults(func=cmd_gitstore)

    args = ap.parse_args()
    if getattr(args, "server", None):
        args.client = PlatformClient(args.server)
    try:
        args.func(args)
    except PlatformError as e:
        print(f"[平台通信错误] {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()