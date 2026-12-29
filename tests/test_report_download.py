import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import harness
import render_report
from skillut.core import service
from skillut.models import Execution, db
from skillut.web import create_app


class ReportMetricsTest(unittest.TestCase):
    def test_smoke_is_a_verdict_only(self):
        for verdicts, expected in [(("PASS", "FAIL", "SMOKE"), 0.5), (("SMOKE",), None)]:
            with self.subTest(verdicts=verdicts):
                metrics = harness.compute_metrics([{"verdict": v} for v in verdicts])
                self.assertEqual(metrics["counts"]["SMOKE"], 1)
                self.assertEqual(metrics["functional_pass_rate"], expected)
                self.assertNotIn("smoke_pass_rate", metrics)

    def test_static_reports_and_trend_accept_old_results_and_verify_remaining_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code = "etl-clarifying-requirements"
            source = root / "results.json"
            reports, archive = root / "reports", root / "baseline"
            results = harness.run(str(Path(service.ROOT) / "contracts"), service.COMMON_CASES,
                                  str(source), skill_filter={code})
            metrics = results["skills"][code]["metrics"]
            self.assertNotIn("smoke_pass_rate", metrics)
            # 旧结果仍能重新生成报告，旧字段不进入新报告和趋势。
            metrics["smoke_pass_rate"] = 0.875
            source.write_text(json.dumps(results))
            render_report.main_ext(str(source), str(reports), index=True, archive=str(archive))
            for name in (f"{code}.html", "index.html"):
                html = (reports / name).read_text()
                self.assertIn("功能通过率", html)
                self.assertIn("可测覆盖率", html)
                for removed in ("冒烟通过率", "三口径", "smoke_pass_rate", "87.5%"):
                    self.assertNotIn(removed, html)
            trend = json.loads((archive / "trend.json").read_text())
            self.assertNotIn("smoke_pass_rate", trend["history"][0]["skills"][code])
            metrics["functional_pass_rate"] = 1.0
            source.write_text(json.dumps(results))
            with self.assertRaisesRegex(ValueError, "复算不一致"):
                render_report.main_ext(str(source), str(reports))


class ReportDownloadTest(unittest.TestCase):
    def setUp(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(service, "SKILLS_DIR", tmp), \
                patch.object(service, "build_gitstore", return_value=None):
            app = create_app(database_uri="sqlite:///:memory:")
        app.config.update(TESTING=True, LOGIN_DISABLED=True)
        ctx = app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.store = app.extensions["svc"].store
        self.client = app.test_client()
        sid = self.store.upsert_skill({"skill_code": "sample"})
        self.eid = self.store.create_execution(sid, "execute", False, [])
        self.path = f"/executions/{self.eid}/report"

    def test_existing_report_preview_and_original_html_download(self):
        html = ('<!DOCTYPE html><html><head><meta charset="UTF-8"></head>'
                '<body><div class="page"><h1>测试报告</h1>需求梳理 {{原文}}</div></body></html>')
        self.store.update_execution(self.eid, status="done", report_html=html)
        preview = self.client.get(self.path)
        self.assertEqual(preview.status_code, 200)
        self.assertNotIn("Content-Disposition", preview.headers)
        link = self.path + "?download=1"
        self.assertIn(f'href="{link}"', preview.get_data(as_text=True))
        self.assertIn("下载 HTML", preview.get_data(as_text=True))
        download = self.client.get(link)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content_type, "text/html; charset=utf-8")
        self.assertEqual(download.headers["Content-Disposition"],
                         f"attachment; filename=skill-report-{self.eid}.html")
        self.assertEqual(download.data, html.encode("utf-8"))
        self.assertEqual(self.store.get_execution(self.eid)["report_html"], html)

    def test_legacy_report_omits_retired_metric_without_changing_archive(self):
        html = """<html><body><div class="page"><h1>Skill 单元测试报告</h1>
<div class="box">
<b>怎么读这份报告：</b>先看上面的准出判定，再看三口径。<b>功能通过率</b>才是功能正确性；<b>冒烟通过率</b>只说明跑得起来；<b>可测覆盖率</b>说明有多少用例具备断言条件。
BLOCKED 与 SKIP 不计入通过率，SMOKE 不等于功能通过。门禁为 PENDING 时不得视为达标。
</div>
<h2>一、三口径</h2>
<div class="cards">
  <div class="card"><div class="lbl">功能通过率</div><div class="val">50.0%</div><div class="unit">分母 2（PASS+FAIL）</div></div>
  <div class="card"><div class="lbl">冒烟通过率</div><div class="val">66.7%</div><div class="unit">不代表功能正确</div></div>
  <div class="card"><div class="lbl">可测覆盖率</div><div class="val">100.0%</div><div class="unit">3/3 条断言源齐备</div></div>
</div>
<div class="dist">SMOKE 1</div>
<table>
<tr><td>冒烟通过率</td><td><code>metrics.smoke_pass_rate</code></td><td>(PASS + SMOKE) ÷ (PASS + FAIL + SMOKE)</td></tr>
<tr><td>判定分布</td><td><code>metrics.counts</code></td></tr>
</table></div></body></html>"""
        self.store.update_execution(self.eid, status="done", report_html=html)
        for url in (self.path, self.path + "?download=1", "/api" + self.path):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                body = response.get_data(as_text=True)
                for removed in ("冒烟通过率", "三口径", "smoke_pass_rate", "66.7%"):
                    self.assertNotIn(removed, body)
                for kept in ("功能通过率", "50.0%", "可测覆盖率", "100.0%", "SMOKE 1", "metrics.counts"):
                    self.assertIn(kept, body)
        db.session.expire_all()
        self.assertEqual(db.session.get(Execution, self.eid).report_html, html)

    def test_legacy_execution_api_omits_retired_metric(self):
        metrics = {"functional_pass_rate": 0.5, "counts": {"PASS": 1, "FAIL": 1, "SMOKE": 1}}
        original = dict(metrics, smoke_pass_rate=2 / 3)
        self.store.update_execution(self.eid, status="done", metrics=original)
        response = self.client.get(f"/api/executions/{self.eid}")
        self.assertEqual(response.status_code, 200)
        execution = response.json["execution"]
        self.assertEqual(execution["metrics"], metrics)
        self.assertNotIn("smoke_pass_rate", response.get_data(as_text=True))
        db.session.expire_all()
        self.assertEqual(db.session.get(Execution, self.eid).metrics_json, original)

    def test_no_download_without_report(self):
        self.assertEqual(self.client.get(self.path + "?download=1").status_code, 404)
        self.assertEqual(self.client.get("/executions/999/report?download=1").status_code, 404)
