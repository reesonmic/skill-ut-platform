import tempfile
import unittest
from unittest.mock import patch

from skillut.core import service
from skillut.core.store import Store
from skillut.web import create_app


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

    def test_no_download_without_report(self):
        self.assertEqual(self.client.get(self.path + "?download=1").status_code, 404)
        self.assertEqual(self.client.get("/executions/999/report?download=1").status_code, 404)
