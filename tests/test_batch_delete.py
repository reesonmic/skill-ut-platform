import tempfile
import unittest
from unittest.mock import patch

from skillut.core import service
from skillut.web import create_app


class BatchDeleteTest(unittest.TestCase):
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
        self.sid = self.store.upsert_skill({"skill_code": "example"})
        other = self.store.upsert_skill({"skill_code": "other"})
        self.url = f"/api/skills/{self.sid}/cases"
        self.ids = [self.store.add_case(self.sid, {"case_id": key, "template": "C-13"})
                    for key in ("C-13#1", "C-13#2", "C-13#1")]
        self.foreign = self.store.add_case(other, {"case_id": "C-13#1"})

    def remaining(self):
        return [case["id"] for case in self.store.list_cases(self.sid)]

    def test_deletes_only_confirmed_ids_and_preserves_history(self):
        eid = self.store.create_execution(self.sid, "dry-run", False, ["C-13#1"])
        self.store.update_execution(eid, status="done", results=[{"case_id": "C-13#1"}])
        response = self.client.delete(self.url, json={"case_ids": self.ids[:2]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["deleted"], 2)
        self.assertEqual(self.remaining(), self.ids[2:])
        self.assertIsNotNone(self.store.get_case(self.foreign))
        self.assertEqual(self.store.get_execution(eid)["results"], [{"case_id": "C-13#1"}])

    def test_mixed_or_stale_selection_rolls_back(self):
        for invalid in (self.foreign, 99999):
            response = self.client.delete(self.url, json={"case_ids": self.ids + [invalid]})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(self.remaining(), self.ids)
            self.assertIsNotNone(self.store.get_case(self.foreign))

    def test_requires_explicit_ids(self):
        for selection in ([], None, [True], ["1"], [0], [-1], [2**63], [1, 1], "all"):
            response = self.client.delete(self.url, json={"case_ids": selection})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(self.remaining(), self.ids)

    def test_skill_page_has_confirm_dialog_and_handles_empty_list(self):
        page = self.client.get(f"/skills/{self.sid}").get_data(as_text=True)
        self.assertIn("批量删除", page)
        self.assertIn('id="deleteDialog"', page)
        for cid in self.ids:
            self.assertIn(f'data-case-id="{cid}"', page)
        response = self.client.delete(self.url, json={"case_ids": self.ids})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["deleted"], len(self.ids))
        self.assertEqual(self.remaining(), [])
        self.assertIn("暂无用例", self.client.get(f"/skills/{self.sid}").get_data(as_text=True))
