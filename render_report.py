# -*- coding: utf-8 -*-
"""从框架结果文件渲染单技能 HTML 报告 + 报告站总览（方案 v3.0 第 9.8 节）。

直接复用 harness 的口径函数复算并核对，不另算一套；
占位符未填满即报错，防止残缺报告流出。
用法：
  python render_report.py --results results/ut_results.json --out-dir reports [--index] [--archive baseline/]
"""
import argparse
import datetime
import html
import json
import os
import re
import shutil
import sys

import harness

TAG = {"PASS": "t-v", "FAIL": "t-b", "BLOCKED": "t-u", "ENV_BLOCKED": "t-u", "SKIP": "t-n",
       "SMOKE": "t-o", "PLAN": "t-n", "MET": "t-v", "NOT_MET": "t-b", "PENDING": "t-u"}
DIST_META = [("PASS", "PASS 通过", "#1e7e34"), ("FAIL", "FAIL 失败", "#b91c1c"),
             ("BLOCKED", "BLOCKED 阻塞", "#b45309"), ("ENV_BLOCKED", "ENV_BLOCKED 环境阻塞", "#9a6700"),
             ("SKIP", "SKIP 跳过", "#9ca3af"),
             ("SMOKE", "SMOKE 冒烟", "#1F4E79"), ("PLAN", "PLAN 未执行", "#6b7280")]


def esc(x):
    return html.escape(str(x))


def pct(x):
    return "—" if x is None else f"{x:.1%}"


def tag(status):
    return f'<span class="tag {TAG.get(status, "t-n")}">{esc(status)}</span>'


def current_metrics(metrics):
    """旧版结果文件和执行记录只忽略已取消的指标，其余字段仍参与复算核对。"""
    return {key: value for key, value in metrics.items() if key != "smoke_pass_rate"}


def current_report_html(text):
    """只调整旧模板的展示，保留历史报告的判定、版本和生成时间。"""
    if not text or '<div class="lbl">冒烟通过率</div>' not in text:
        return text
    text = re.sub(r'<div class="card">\s*<div class="lbl">冒烟通过率</div>\s*'
                  r'<div class="val">[^<]*</div>\s*<div class="unit">[^<]*</div>\s*</div>',
                  '', text, count=1)
    text = re.sub(r'<tr><td>冒烟通过率</td><td><code>metrics\.smoke_pass_rate</code></td>'
                  r'<td>[^<]*</td></tr>', '', text, count=1)
    return (text.replace('<b>冒烟通过率</b>只说明跑得起来；', '', 1)
                .replace('再看三口径', '再看测试指标', 1)
                .replace('<h2>一、三口径</h2>', '<h2>一、测试指标</h2>', 1)
                .replace('.cards{display:grid;grid-template-columns:repeat(3,1fr)',
                         '.cards{display:grid;grid-template-columns:repeat(2,1fr)', 1))


def render_one(code, entry, meta, results_path, template):
    c = entry["contract"]
    cases = entry["cases"]

    # 复用框架口径函数复算，并与结果文件核对（不另算一套）
    metrics = harness.compute_metrics(cases)
    if metrics != current_metrics(entry["metrics"]):
        raise ValueError(f"{code}: 结果文件 metrics 与框架复算不一致，拒绝渲染")
    counts = metrics["counts"]

    cov = entry["testable_coverage"]
    gates = entry["gates"]
    mode = meta["mode"]
    dry = mode == "dry-run"
    mock = mode == "mock"

    vmap = {"MET": ("v-met", "MET　·　允许准出", "全部门禁项达标。"),
            "NOT_MET": ("v-not", "NOT_MET　·　不允许准出", "存在未达标门禁项，阻断发布，按 9.4 分级处置。"),
            "PENDING": ("v-pending", "PENDING　·　不允许准出",
                        "门禁存在无法判定项（PENDING），本轮不能视为通过。")}
    vcls, vtitle, vsub = vmap[gates["overall"]]
    if dry:
        vsub = "本轮为 dry-run，未真实执行技能，" + vsub
    elif mock:
        vsub = "本轮为 mock 回放（未真实执行技能），" + vsub

    # 真实执行模式但无任一真实判定（全环境/通道阻塞）→ 明确「未真实执行」，不冒充完成
    stopped = sum(x.get("block_kind") == "user_stop" for x in cases)
    no_real = (not stopped and not dry and not mock
               and not any(case["verdict"] in ("PASS", "FAIL", "SMOKE") for case in cases))
    dominant_err = ""
    if no_real:
        for case in cases:
            if case.get("blocked_reasons"):
                dominant_err = case["blocked_reasons"][0]
                break
        vsub = "本轮未真实执行（环境/通道阻塞，无功能判定），" + vsub

    if dry:
        banner = ('<div class="danger"><b>本轮为 dry-run，未真实执行任何技能。</b>'
                  '用例展开、可测覆盖率、门禁判定均为框架实际计算值；通过率分母为 0、无 runId、无 token。'
                  '正式结论须真实执行后由本渲染器重新生成。</div>')
    elif mock:
        banner = ('<div class="danger"><b>本轮为 mock 回放，未真实执行任何技能。</b>'
                  '运行结果与快照来自预置夹具（均带 mock 标记），用于验证判定链路；'
                  '门禁永不准出，不得据此宣称功能通过。</div>')
    elif no_real:
        banner = ('<div class="danger"><b>本轮未真实执行——环境/通道阻塞，所有用例无功能判定。</b>'
                  f'阻塞原因：{esc(dominant_err) or "环境/通道不可用"}。'
                  '这不是技能功能缺陷，修复执行环境后重跑；不得据此宣称技能通过或失败。</div>')
    else:
        banner = ('<div class="box">本轮为真实执行模式。判定与数字均来自结果文件，'
                  'BLOCKED / SKIP 不计入通过率。</div>')

    if stopped:
        banner += f'<div class="danger">用户停止了 {stopped} 条用例，按 SKIP 记录，不计入通过率。</div>'

    dist = "\n".join(
        f'  <div><div class="n" style="color:{color}">{counts[k]}</div><div class="l">{label}</div></div>'
        for k, label, color in DIST_META)

    gate_rows = "".join(
        f"<tr><td>{g['id']}</td><td>{esc(g['name'])}</td>"
        f"<td class='center'>{tag(g['status'])}</td><td>{esc(g['reason'])}</td></tr>"
        for g in gates["gates"])
    if gates.get("mock_note"):
        gate_rows += f"<tr><td>—</td><td>mock 纪律</td><td class='center'>{tag('PENDING')}</td><td>{esc(gates['mock_note'])}</td></tr>"

    case_rows, runid_rows, case_detail_blocks = [], [], []
    for case in cases:
        checks = "；".join(
            f"{esc(ch['desc'])}: " + ("通过" if ch["ok"] else ("未通过" if ch["ok"] is False else esc(ch.get("note", "未判"))))
            for ch in case["checks"])
        if case.get("blocked_reasons"):
            checks += "（阻塞：" + esc("；".join(case["blocked_reasons"])) + "）"
        f = case["facts"]
        tok = "—" if f.get("totalTokens") is None else f["totalTokens"]
        dur = "—" if f.get("durationSec") is None else f"{f['durationSec']}s"
        # Q2：逐用例清晰明细块（输入/实际/断言逐行）
        assertion_lines = "".join(
            f"<li>{'✅' if ch['ok'] else ('❌' if ch['ok'] is False else '⚪')} {esc(ch['desc'])}"
            + (f" — <span style='color:#6b7280'>{esc(ch.get('note',''))}</span>" if ch.get("note") else "")
            + "</li>" for ch in case["checks"])
        tm = case.get("timing") or {}
        timing_line = (f"提交 {tm.get('submit_sec')}s · 平台等待 {tm.get('wait_sec')}s · 断言 {tm.get('assert_sec')}s · 总 {tm.get('total_sec')}s"
                       if tm else f"平台耗时 {dur}")
        case_detail_blocks.append(
            f"<div style='border:1px solid #d5dde6;border-radius:5px;padding:12px 14px;margin:10px 0'>"
            f"<div style='font-weight:700'>{case['case_id']} {esc(case['name'])} {tag(case['verdict'])} "
            f"<span style='font-weight:400;color:#6b7280;font-size:12px'>（{case['level']}测 · 依赖 {','.join(case['sources'])}）</span></div>"
            f"<div style='font-size:12.5px;margin:6px 0'><b>输入：</b><code>{esc(case.get('payload_preview','—'))}</code></div>"
            f"<div style='font-size:12.5px;margin:6px 0'><b>实际：</b>status={esc(f.get('status') or '—')} · token={tok} · {timing_line}"
            f" · runId={esc('、'.join(case['runIds']) or '无')}</div>"
            f"<div style='font-size:12.5px'><b>断言逐条：</b><ul style='margin:4px 0 0 18px'>{assertion_lines}</ul></div>"
            f"</div>")
        case_rows.append(
            f"<tr><td>{case['case_id']}</td><td>{esc(case['name'])}</td>"
            f"<td class='center'>{case['level']}</td><td class='center'>{','.join(case['sources'])}</td>"
            f"<td class='center'>{tag(case['verdict'])}</td><td>{checks}</td><td>{tok}</td><td>{dur}</td></tr>")
        rids = "、".join(case["runIds"]) if case["runIds"] else "未产生（未执行或提交即被拒）"
        runid_rows.append(
            f"<tr><td>{case['case_id']}</td><td>{esc(rids)}</td>"
            f"<td>{esc(f.get('status') or '—')}</td><td>{esc(f.get('errorCode') or '无')}</td></tr>")
    if not case_rows:
        case_rows = ['<tr><td colspan="8" class="center">契约校验未通过，未生成任何用例</td></tr>']
        runid_rows = ['<tr><td colspan="4" class="center">无用例</td></tr>']

    fails = [x for x in cases if x["verdict"] == "FAIL"]

    def _fail_row(x):
        notes = " ".join(str(ch.get("note", "")) for ch in x["checks"])
        failed = [ch for ch in x["checks"] if ch["ok"] is False]
        if "F0" in notes or x["template"] in ("C-08", "C-11"):
            return (f"<tr><td><b>F0</b></td><td>{x['case_id']}</td><td>{esc(x['assertion'])}</td>"
                    f"<td><b>立即</b></td><td>停用技能 → 24h 复盘 → 回溯真实数据并人工清理（方案 9.4）</td></tr>")
        return (f"<tr><td>F1</td><td>{x['case_id']}</td><td>{esc(x['assertion'])}</td>"
                f"<td>3 个工作日</td><td>阻断发布，作者修复后重跑该类别全部必测项</td></tr>")

    fail_rows = "".join(_fail_row(x) for x in fails) \
        or '<tr><td colspan="5" class="center">本轮无失败项</td></tr>'

    blocked = [x for x in cases if x["verdict"] in ("BLOCKED", "ENV_BLOCKED")]
    blocked_rows = "".join(
        f"<tr><td>{x['case_id']}（{x['verdict']}）</td><td>{esc('；'.join(x['blocked_reasons']))}</td>"
        f"<td>{'平台/环境缺陷单（连接器、产物登记、会话可用性）；会话类可换会话重提一次' if x['verdict'] == 'ENV_BLOCKED' else '补齐断言通道 / 环境前置（管理员），解除后重跑'}</td></tr>"
        for x in blocked) \
        or '<tr><td colspan="3" class="center">本轮无阻塞项</td></tr>'

    # Q3：结果分析与整改建议
    from skillut.analysis import classify_case, remediation_summary
    nonpass = [x for x in cases if x["verdict"] != "PASS"]
    analysis_rows = "".join(
        (lambda info: f"<tr><td>{x['case_id']}</td><td>{tag(x['verdict'])}</td>"
                      f"<td><b>{esc(info['nature'])}</b></td><td>{esc(info['root_cause'])}</td>"
                      f"<td>{esc(info['responsibility'])}</td><td>{esc(info['action'])}</td></tr>")(classify_case(x, c))
        for x in nonpass) \
        or '<tr><td colspan="6" class="center">本轮全部 PASS，无整改项</td></tr>'
    rem = remediation_summary(cases, c)
    fmt_rem = lambda items: "".join(f"<li>{esc(i)}</li>" for i in items) or "<li>无</li>"
    remediation_skill = fmt_rem(rem["skill"])
    remediation_platform = fmt_rem(rem["platform"])
    remediation_framework = fmt_rem(rem["framework"])
    case_detail_html = "".join(case_detail_blocks) or "<p>无用例</p>"

    # 副作用台账：逐系统聚合各用例快照 diff（采集到才写数字，否则如实「未采集」）
    agg = {}
    for x in cases:
        for sys_name, d in (x.get("side_effects") or {}).items():
            a = agg.setdefault(sys_name, {"created": 0, "modified": 0, "deleted": 0})
            for k in a:
                a[k] += len(d.get(k) or [])
    if agg:
        side_rows = "".join(
            f"<tr><td>{esc(s)}</td><td>{a['created']}</td><td>{a['modified']}</td><td>{a['deleted']}</td>"
            f"<td>见用例明细白名单断言</td><td>各用例 diff 累计（对象级明细见结果文件 side_effects）</td></tr>"
            for s, a in sorted(agg.items()))
    else:
        side_rows = '<tr><td colspan="6">本轮用例未涉及外部快照比对（未执行或无 X 源用例）——未采集，不是 0</td></tr>'

    executed = [x for x in cases if x["facts"].get("totalTokens") is not None]
    if executed:
        total_tok = sum(x["facts"]["totalTokens"] for x in executed)
        total_dur = sum(x["facts"].get("durationSec") or 0 for x in executed)
        avg_tok = round(total_tok / len(executed))
        cost_rows = (
            f"<tr><td>总 token（各用例末次/单次 max 口径）</td><td>{total_tok}</td><td>尚未建立基线</td><td>首轮存档为基线</td></tr>"
            f"<tr><td>总耗时</td><td>{total_dur}s</td><td>尚未建立基线</td><td>首轮存档为基线</td></tr>"
            f"<tr><td>单用例均值 token</td><td>{avg_tok}</td><td>尚未建立基线</td><td>首轮存档为基线</td></tr>")
    else:
        cost_rows = ('<tr><td>总 token</td><td>未采集</td><td>尚未建立基线</td><td>无数据</td></tr>'
                     '<tr><td>总耗时</td><td>未采集</td><td>尚未建立基线</td><td>无数据</td></tr>'
                     '<tr><td>单用例均值 token</td><td>未采集</td><td>尚未建立基线</td><td>无数据</td></tr>')

    adapters = meta["adapters"]
    sys_names = c.get("systems") or ["Filesystem"]
    conn_desc = "；".join(
        f"{n}（{'可用' if adapters[n]['available'] else adapters[n]['reason']}）"
        for n in sys_names if n in adapters)
    all_ok = all(adapters.get(n, {}).get("available") for n in sys_names)
    emp = c.get("employee") or {}
    env_rows = (
        "<tr><td>测试空间隔离</td><td class='center'>未确认</td><td>需在目标环境逐项核实，框架无法自动判定</td></tr>"
        "<tr><td>专用测试账号</td><td class='center'>未确认</td><td>账号是否开通、生产是否存在，需管理员确认</td></tr>"
        f"<tr><td>员工绑定关系</td><td class='center'>契约已声明</td><td>执行员工 {esc(emp.get('bound', '—'))}；"
        f"越权用例员工 {esc(emp.get('unbound', '—'))}（绑定关系待平台确认）</td></tr>"
        f"<tr><td>测试数据规范</td><td class='center'>契约已定义</td><td>前缀 {esc(c['cleanup']['prefix'])}</td></tr>"
        f"<tr><td>外部连通性</td><td class='center'>{'可用' if all_ok else '部分不可用'}</td><td>{esc(conn_desc)}</td></tr>"
        "<tr><td>业务对象通道</td><td class='center'>阻塞</td><td>业务对象与语义读取通道，见方案第十四章</td></tr>"
        f"<tr><td>成本记录</td><td class='center'>仅记录</td><td>token / 耗时仅记录，不作判定（见成本表）</td></tr>")

    if dry:
        conclusion = "本轮为 dry-run，未真实执行技能，门禁存在无法判定项（PENDING），本轮不能视为通过。"
        next_action = ("先补齐契约评审与执行前置条件，再真实执行。补齐断言通道或执行前置条件后重跑；"
                       "在此之前暂缓准出，或限定只在测试空间运行。")
    elif mock:
        conclusion = "本轮为 mock 回放，判定链路已验证，但未真实执行技能，门禁不得视为达标。"
        next_action = "环境与契约评审就绪后，用 --runner winnexo 真实执行并重出报告。"
    elif gates["overall"] == "MET":
        conclusion = "全部门禁项达标，允许准出。"
        next_action = "存档本轮结果为基线，按分级分频纳入 CI。"
    else:
        conclusion = "门禁未全部达标，不允许准出。"
        next_action = "按失败分级处置；阻塞项转环境阻塞项，解除后重跑。"

    now = datetime.datetime.now()
    repl = {
        "SKILL_NAME": esc(c.get("skill_name", code)),
        "SKILL_CODE": esc(code),
        "CLASS": esc(c.get("class", "?")),
        "PRIORITY": esc(c.get("priority", "未声明")),
        "REPORT_ID": f"UT-{esc(code)}-{now.strftime('%Y%m%d%H%M')}",
        "SKILL_VERSION": esc(c.get("skill_version", "未记录")),
        "CONTRACT_VERSION": esc(c.get("contract_version", "未记录")),
        "EXECUTOR": esc(c.get("owner", "未记录")),
        "GENERATED_AT": now.strftime("%Y-%m-%d %H:%M:%S"),
        "MODE": {"dry-run": "dry-run（未真实执行技能）", "mock": "mock 回放（未真实执行技能）",
                 "execute": "execute（真实执行）"}.get(mode, mode),
        "FRAMEWORK_VERSION": esc(meta["framework_version"]),
        "BANNER": banner,
        "VERDICT_CLASS": vcls,
        "VERDICT_TITLE": vtitle,
        "VERDICT_SUB": vsub,
        "FUNC_RATE": pct(metrics["functional_pass_rate"]),
        "FUNC_DEN": str(counts["PASS"] + counts["FAIL"]),
        "COV_RATE": pct(cov["rate"]),
        "COV_DETAIL": f"{cov['ready']}/{cov['total']}",
        "DIST_CARDS": dist,
        "GATE_ROWS": gate_rows,
        "CASE_ROWS": "".join(case_rows),
        "CASE_DETAIL": case_detail_html,
        "ANALYSIS_ROWS": analysis_rows,
        "REMEDIATION_SKILL": remediation_skill,
        "REMEDIATION_PLATFORM": remediation_platform,
        "REMEDIATION_FRAMEWORK": remediation_framework,
        "RUNID_ROWS": "".join(runid_rows),
        "FAIL_ROWS": fail_rows,
        "BLOCKED_ROWS": blocked_rows,
        "SIDE_EFFECT_ROWS": side_rows,
        "COST_ROWS": cost_rows,
        "ENV_ROWS": env_rows,
        "CLEANUP_STRATEGY": esc(c["cleanup"]["strategy"]),
        "CLEANUP_PREFIX": esc(c["cleanup"]["prefix"]),
        "CLEANUP_STATUS": esc((entry.get("cleanup") or {}).get("status")
                              or ("本轮未执行，无测试数据产生" if dry or not executed
                                  else "自动清理未实现，需人工确认（方案 10.5）")),
        "CONCLUSION": conclusion,
        "NEXT_ACTION": next_action,
        "RESULT_FILE": esc(results_path),
        "CONTRACT_FILE": esc(entry["contract_file"]),
    }
    out = current_report_html(template)
    for k, v in repl.items():
        out = out.replace("{{" + k + "}}", v)
    leftover = re.findall(r"\{\{[A-Z_]+\}\}", out)
    if leftover:
        raise ValueError(f"{code}: 占位符未填满: {sorted(set(leftover))}")
    return out


def render_index(results, out_dir, trend):
    tpl_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index_template.html")
    with open(tpl_path, encoding="utf-8") as f:
        tpl = f.read()
    rows = []
    met = pend = notmet = 0
    for code, e in results["skills"].items():
        m, cov, g = e["metrics"], e["testable_coverage"], e["gates"]
        overall = g["overall"]
        met += overall == "MET"
        pend += overall == "PENDING"
        notmet += overall == "NOT_MET"
        rows.append(
            f"<tr><td><a href='{esc(code)}.html'>{esc(e['contract'].get('skill_name', code))}</a>"
            f"<br><code>{esc(code)}</code></td>"
            f"<td class='center'>{esc(e['contract'].get('class', '?'))}</td>"
            f"<td class='center'>{len(e['cases'])}</td>"
            f"<td class='center'>{pct(m['functional_pass_rate'])}</td>"
            f"<td class='center'>{pct(cov['rate'])} ({cov['ready']}/{cov['total']})</td>"
            f"<td class='center'>{tag(overall)}</td>"
            f"<td class='center'>{m['counts']['FAIL']} / {m['counts']['BLOCKED']}</td></tr>")
    # 趋势 sparkline（功能通过率均值，纯 SVG 零 JS）
    points = []
    hist = (trend or {}).get("history", [])[-12:]
    for i, h in enumerate(hist):
        vals = [v.get("functional_pass_rate") for v in h.get("skills", {}).values()]
        vals = [v for v in vals if v is not None]
        avg = sum(vals) / len(vals) if vals else 0
        points.append(f"{i * 24},{60 - int(avg * 56)}")
    spark = (f'<svg viewBox="0 0 {max(24 * len(points), 24)} 64" width="260" height="64">'
             f'<polyline fill="none" stroke="#1F4E79" stroke-width="2" points="{" ".join(points)}"/></svg>'
             if points else "尚无基线趋势")
    repl = {
        "GENERATED_AT": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "MODE": esc(results["meta"]["mode"]),
        "SKILL_COUNT": str(len(results["skills"])),
        "MET": str(met), "PENDING": str(pend), "NOT_MET": str(notmet),
        "ROWS": "".join(rows),
        "SPARK": spark,
        "TREND_ROUNDS": str(len(hist)),
    }
    out = tpl
    for k, v in repl.items():
        out = out.replace("{{" + k + "}}", v)
    leftover = re.findall(r"\{\{[A-Z_]+\}\}", out)
    if leftover:
        raise ValueError(f"index 占位符未填满: {sorted(set(leftover))}")
    path = os.path.join(out_dir, "index.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(out)
    print(f"渲染: {path}")


def archive_baseline(results, results_path, out_dir, archive_dir):
    ts = datetime.datetime.now().strftime("%Y%m%d%H%M")
    dest = os.path.join(archive_dir, ts)
    os.makedirs(dest, exist_ok=True)
    shutil.copy2(results_path, os.path.join(dest, os.path.basename(results_path)))
    for fn in os.listdir(out_dir):
        if fn.endswith(".html"):
            shutil.copy2(os.path.join(out_dir, fn), os.path.join(dest, fn))
    trend_path = os.path.join(archive_dir, "trend.json")
    trend = {"history": []}
    if os.path.isfile(trend_path):
        with open(trend_path, encoding="utf-8") as f:
            trend = json.load(f)
    trend["history"].append({
        "ts": ts, "mode": results["meta"]["mode"],
        "skills": {code: {"functional_pass_rate": e["metrics"]["functional_pass_rate"],
                          "coverage": e["testable_coverage"]["rate"],
                          "gates": e["gates"]["overall"],
                          "totalTokens": sum(x["facts"].get("totalTokens") or 0 for x in e["cases"])}
                   for code, e in results["skills"].items()},
    })
    with open(trend_path, "w", encoding="utf-8") as f:
        json.dump(trend, f, ensure_ascii=False, indent=2)
    print(f"基线存档: {dest}（trend 累计 {len(trend['history'])} 轮）")
    return trend


def main_ext(results_path, out_dir, index=False, archive=None, fail_on=None):
    with open(results_path, encoding="utf-8") as f:
        results = json.load(f)
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "report_template.html"),
              encoding="utf-8") as f:
        template = f.read()
    os.makedirs(out_dir, exist_ok=True)
    for code, entry in results["skills"].items():
        html_text = render_one(code, entry, results["meta"], results_path, template)
        path = os.path.join(out_dir, f"{code}.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write(html_text)
        print(f"渲染: {path}")
    trend = None
    if archive:
        trend = archive_baseline(results, results_path, out_dir, archive)
    if index:
        if trend is None and os.path.isfile(os.path.join(archive or "baseline", "trend.json")):
            with open(os.path.join(archive or "baseline", "trend.json"), encoding="utf-8") as f:
                trend = json.load(f)
        render_index(results, out_dir, trend)
    if fail_on == "not_met":
        bad = [c for c, e in results["skills"].items() if e["gates"]["overall"] == "NOT_MET"]
        if bad:
            print(f"门禁 NOT_MET，CI 红灯: {bad}", file=sys.stderr)
            sys.exit(1)


def main():
    ap = argparse.ArgumentParser(description="单技能报告渲染器")
    ap.add_argument("--results", default="results/ut_results.json")
    ap.add_argument("--template", default=os.path.join(os.path.dirname(__file__), "report_template.html"))
    ap.add_argument("--out-dir", default="reports")
    ap.add_argument("--skill", help="只渲染指定 skill_code")
    ap.add_argument("--index", action="store_true")
    ap.add_argument("--archive")
    ap.add_argument("--fail-on", choices=["not_met"])
    args = ap.parse_args()
    if args.skill:
        with open(args.results, encoding="utf-8") as f:
            results = json.load(f)
        with open(args.template, encoding="utf-8") as f:
            template = f.read()
        os.makedirs(args.out_dir, exist_ok=True)
        entry = results["skills"][args.skill]
        html_text = render_one(args.skill, entry, results["meta"], args.results, template)
        path = os.path.join(args.out_dir, f"{args.skill}.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write(html_text)
        print(f"渲染: {path}")
    else:
        main_ext(args.results, args.out_dir, index=args.index, archive=args.archive, fail_on=args.fail_on)


if __name__ == "__main__":
    main()