"""Attachment failures must preserve an already-created issue and its receipts."""

from email.parser import BytesParser
from email.policy import default
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_jira_skill import MemoryJira
from issue_writes import create_issue
from jira_client import JiraClient, JiraError


class CreateAttachmentsTest(unittest.TestCase):
    def setUp(self):
        self.jira = MemoryJira()
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        folder = Path(work.name)
        self.files = [folder / filename for filename in ("one.txt", "two.txt", "three.txt")]
        for file in self.files:
            file.write_text(file.name, encoding="utf-8")
        self.data = {"project": "DEMO", "fields": {"summary": "验收", "issuetype": "Task"},
                     "attachments": [str(p) for p in self.files]}

    def test_missing_last_file_stops_before_issue_creation(self):
        self.data["attachments"].append(str(self.files[-1].with_name("missing.txt")))
        with self.assertRaises(ValueError):
            create_issue(self.jira, self.data)
        self.assertEqual(self.jira.writes, {})

    def test_upload_denied_keeps_issue_and_previously_verified_file(self):
        upload = self.jira.upload_attachment

        def deny_second(key, file):
            if file == self.files[1]:
                raise JiraError(403, "No attachment permission")
            return upload(key, file)

        with patch.object(self.jira, "upload_attachment", side_effect=deny_second) as attempted:
            result = create_issue(self.jira, self.data)
        self.assertEqual(attempted.call_count, 2)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertFalse(result["success"])
        self.assertEqual([a["status"] for a in result["attachments"]], ["UPLOADED", "FAILED", "NOT_ATTEMPTED"])
        self.assertEqual(self.jira.writes["POST", "/issue"], 1)
        self.assertIn(result["key"], self.jira.issues)
        self.assertEqual(result["attachments"][1]["http_status"], 403)

    def test_unconfirmed_upload_never_replays_or_creates_another_issue(self):
        upload = self.jira.upload_attachment

        def lose_receipt(key, file):
            upload(key, file)
            raise JiraError(None, "Lost response")

        with patch.object(self.jira, "upload_attachment", side_effect=lose_receipt) as attempted:
            result = create_issue(self.jira, self.data)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual([x["status"] for x in result["attachments"]], ["UNVERIFIED", "NOT_ATTEMPTED", "NOT_ATTEMPTED"])
        self.assertEqual(attempted.call_count, 1)
        self.assertEqual(len(self.jira.issues[result["key"]]["fields"]["attachment"]), 1)
        self.assertEqual(self.jira.writes["POST", "/issue"], 1)

    def test_receipt_is_checked_against_attachments_on_created_issue(self):
        with patch.object(self.jira, "upload_attachment", return_value=[{"id": "999"}]):
            result = create_issue(self.jira, self.data)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["attachments"][0]["status"], "UNVERIFIED")
        self.assertEqual(result["attachments"][0]["id"], "999")

    def test_transport_posts_file_bytes_with_utf8_name(self):
        path = self.files[0].with_name("验收 清单.bin")
        path.write_bytes(bytes(range(256)) * 512)
        client = JiraClient("https://jira.example.invalid/jira", "test-token")

        def inspect_request(request, timeout):
            body = b"".join(request.data)
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.full_url, client.base_url + "/rest/api/2/issue/DEMO-2/attachments")
            self.assertEqual(request.get_header("X-atlassian-token"), "no-check")
            self.assertEqual(int(request.get_header("Content-length")), len(body))
            header = "Content-Type: " + request.get_header("Content-type")
            message = BytesParser(policy=default).parsebytes(header.encode() + b"\r\n\r\n" + body)
            part, = message.iter_parts()
            self.assertEqual(part.get_param("name", header="content-disposition"), "file")
            self.assertEqual(part.get_filename(), path.name)
            self.assertEqual(part.get_payload(decode=True), path.read_bytes())
            return BytesIO(b'[{"id":"7"}]')

        with patch.object(client.opener, "open", side_effect=inspect_request) as sent:
            self.assertEqual(client.upload_attachment("DEMO-2", path), [{"id": "7"}])
        self.assertEqual(sent.call_count, 1)
