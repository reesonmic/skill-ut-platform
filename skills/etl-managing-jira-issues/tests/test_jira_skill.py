"""Offline contract tests. All Jira reads, attachments and writes are in memory."""

import copy
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from collections import Counter
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from itertools import combinations
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from issue_reads import list_issues, read_issue
from issue_writes import comment_issue, create_issue, update_issue
from jira_client import JiraClient, JiraError
import jira_ops


def make_issue(number, summary="Example"):
    return {
        "id": str(number),
        "key": f"DEMO-{number}",
        "names": {"customfield_10702": "期望完成日期", "customfield_10703": "需求用户代表"},
        "fields": {
            "project": {"key": "DEMO"},
            "issuetype": {"id": "10001", "name": "Task"},
            "summary": summary,
            "description": "Original request",
            "status": {"id": "1", "name": "Open"},
            "reporter": {"displayName": "张三", "name": "reporter"},
            "assignee": None,
            "created": "2026-12-10T14:32:11.000+0800",
            "customfield_10702": None,
            "customfield_10703": None,
            "issuelinks": [],
            "labels": ["etl"],
            "attachment": [],
        },
    }


class MemoryJira(JiraClient):
    """Use the real key/link parser and replace every transport operation."""

    def __init__(self):
        super().__init__("https://jira.example.invalid/jira", token="")
        self.issues = {f"DEMO-{i}": make_issue(i) for i in range(1, 4)}
        self.comments = {key: [] for key in self.issues}
        self.attachments = {}
        self.calls = []
        self.writes = Counter()
        self.statuses = [{"id": "1", "name": "Open"}, {"id": "8", "name": "Open"}]
        self.transitions = [{"id": "3", "name": "Finish", "to": {"id": "2", "name": "Done"}}]
        self.lose_receipt_for = None

    def get(self, path, params=None):
        params = params or {}
        self.calls.append(("GET", path, copy.deepcopy(params)))
        if path == "/status":
            return copy.deepcopy(self.statuses)
        if path == "/search":
            return self.page(list(self.issues.values()), "issues", params)
        parts = path.strip("/").split("/")
        if len(parts) < 2 or parts[0] != "issue":
            raise AssertionError(f"Unexpected GET {path}")
        key = parts[1]
        if key not in self.issues:
            raise JiraError(404, "Not visible")
        if len(parts) == 2:
            return copy.deepcopy(self.issues[key])
        if parts[2:] == ["transitions"]:
            return {"transitions": copy.deepcopy(self.transitions)}
        if parts[2:] == ["comment"]:
            comments = self.comments[key]
            if params.get("orderBy") in {"created", "+created"}:
                comments = sorted(comments, key=lambda item: item.get("created", ""))
            return self.page(comments, "comments", params)
        if len(parts) == 4 and parts[2] == "comment":
            for comment in self.comments[key]:
                if comment["id"] == parts[3]:
                    return copy.deepcopy(comment)
            raise JiraError(404, "Comment not visible")
        raise AssertionError(f"Unexpected GET {path}")

    @staticmethod
    def page(records, key, params):
        start = int(params.get("startAt", 0))
        # The server may cap the page size below the requested maxResults.
        size = min(2, int(params.get("maxResults", 50)))
        return {"startAt": start, "maxResults": size, "total": len(records),
                key: copy.deepcopy(records[start:start + size])}

    def attachment(self, content_url):
        self.calls.append(("ATTACHMENT", content_url, None))
        response = self.attachments[content_url]
        if isinstance(response, Exception):
            raise response
        return response

    def upload_attachment(self, key, path):
        source = Path(path)
        content = source.read_bytes()
        route = f"/issue/{key}/attachments"
        self.calls.append(("UPLOAD", route, source.name))
        self.writes["UPLOAD", route] += 1
        attachment_id = str(100 + len(self.attachments))
        content_url = f"{self.base_url}/attachment/{attachment_id}/{source.name}"
        metadata = {"id": attachment_id, "filename": source.name, "size": len(content),
                    "mimeType": "text/plain", "content": content_url}
        self.attachments[content_url] = content
        self.issues[key]["fields"]["attachment"].append(metadata)
        return [copy.deepcopy(metadata)]

    def post(self, path, payload):
        self.calls.append(("POST", path, copy.deepcopy(payload)))
        self.writes["POST", path] += 1
        if path == "/issue":
            number = len(self.issues) + 1
            issue = make_issue(number)
            issue["fields"].update(copy.deepcopy(payload["fields"]))
            key = issue["key"]
            self.issues[key] = issue
            self.comments[key] = []
            result = {"key": key, "id": str(number)}
        else:
            _, key, action = path.strip("/").split("/")
            if action == "comment":
                comment = {"id": str(10 + len(self.comments[key])), "body": payload["body"]}
                self.comments[key].append(comment)
                result = copy.deepcopy(comment)
            elif action == "transitions":
                target = next(t["to"] for t in self.transitions
                              if t["id"] == payload["transition"]["id"])
                self.issues[key]["fields"]["status"] = copy.deepcopy(target)
                self.issues[key]["fields"].update(copy.deepcopy(payload.get("fields", {})))
                result = {}
            else:
                raise AssertionError(f"Unexpected POST {path}")
        if path == self.lose_receipt_for:
            raise JiraError(None, "Connection lost after the server applied the change")
        return result

    def put(self, path, payload):
        self.calls.append(("PUT", path, copy.deepcopy(payload)))
        self.writes["PUT", path] += 1
        parts = path.strip("/").split("/")
        if parts[0] == "issue" and len(parts) == 2:
            self.issues[parts[1]]["fields"].update(copy.deepcopy(payload["fields"]))
            return {}
        if len(parts) == 4 and parts[2] == "comment":
            comment = next(c for c in self.comments[parts[1]] if c["id"] == parts[3])
            comment["body"] = payload["body"]
            return copy.deepcopy(comment)
        raise AssertionError(f"Unexpected PUT {path}")

    def offsets(self, path):
        return [int(params.get("startAt", 0)) for method, route, params in self.calls
                if method == "GET" and route == path]


class JiraSkillTest(unittest.TestCase):
    def setUp(self):
        self.jira = MemoryJira()

    def run_cli(self, action, *args):
        stdout = StringIO()
        with redirect_stdout(stdout), patch.object(jira_ops, "bound_token", return_value=""), \
             patch.object(jira_ops, "JiraClient", return_value=self.jira):
            code = jira_ops.main(["--action", action, *args])
        return code, json.loads(stdout.getvalue())

    def test_cli_dispatches_all_five_actions_and_reports_unknown_write(self):
        requests = [
            ("list", "--status", "Open", "--label", "etl"),
            ("read", "--issue", "DEMO-1"),
            ("create", "--project", "DEMO", "--issue-type", "Task", "--title", "New title",
             "--description", "Original description"),
            ("update", "--issue", "DEMO-4", "--description", "Edited description", "--status", "Done"),
            ("comment", "--issue", "DEMO-4", "--body", "Recorded"),
        ]
        for action, *args in requests:
            with self.subTest(action=action):
                code, result = self.run_cli(action, *args)
                self.assertEqual(code, 0, result)
                self.assertTrue(result["success"])
                self.assertEqual(result["action"], action)
        created = next(payload["fields"] for method, path, payload in self.jira.calls
                       if method == "POST" and path == "/issue")
        self.assertEqual(created["summary"], "New title")
        self.assertEqual(created["issuetype"], {"name": "Task"})
        self.assertEqual(created["description"], "Original description")
        self.assertEqual(self.jira.issues["DEMO-4"]["fields"]["description"], "Edited description")
        self.assertEqual(self.jira.issues["DEMO-4"]["fields"]["status"]["name"], "Done")
        self.assertEqual(self.jira.comments["DEMO-4"][0]["body"], "Recorded")
        self.jira.lose_receipt_for = "/issue/DEMO-4/comment"
        code, result = self.run_cli("comment", "--issue", "DEMO-4", "--body", "Different request")
        self.assertEqual(code, 3)
        self.assertEqual(result["status"], "UNVERIFIED")
        self.assertEqual(len(self.jira.comments["DEMO-4"]), 2)

    def test_cli_repeatable_list_filters_reach_jira_together(self):
        self.jira.statuses.append({"id": "2", "name": "Done"})
        code, result = self.run_cli("list", "--status", "Open", "--status", "Done",
                                    "--label", "etl", "--label", "release", "--issue-type", "Task")
        self.assertEqual(code, 0, result)
        jql = next(params["jql"] for _, path, params in self.jira.calls if path == "/search")
        conditions = jql.split(" ORDER BY ")[0].split(" AND ")
        self.assertCountEqual(conditions, ['status IN ("1", "8", "2")',
                                           'labels IN ("etl", "release")', 'issuetype IN ("Task")'])
        self.assertEqual({path for _, path, _ in self.jira.calls}, {"/status", "/search"})
        self.assertEqual(self.jira.writes, {})

    def test_cli_filters_by_type_name_and_id_without_a_metadata_lookup(self):
        type_name = r'业务 "变更"\A'
        self.jira.issues["DEMO-1"]["fields"]["issuetype"] = {"id": "12", "name": type_name}
        code, result = self.run_cli("list", "--issue-type", type_name, "--issue-type", "10001")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["filters"]["issue_types"], [type_name, "10001"])
        self.assertEqual({item["key"]: item["issue_type"] for item in result["issues"]},
                         {"DEMO-1": type_name, "DEMO-2": "Task", "DEMO-3": "Task"})
        for method, path, params in self.jira.calls:
            self.assertEqual((method, path), ("GET", "/search"))
            self.assertIn("issuetype", params["fields"].split(","))
            condition = params["jql"].split(" ORDER BY ")[0]
            self.assertEqual(condition, r'issuetype IN ("业务 \"变更\"\\A", "10001")')
        self.assertEqual(self.jira.writes, {})

    def test_cli_creates_one_issue_with_two_readable_attachments(self):
        files = {"验收 条件.txt": "保留表一", "mapping.md": "Source to target"}
        args = ["--project", "DEMO", "--issue-type", "Task", "--title", "Attach two files",
                "--description", "Read both attachments"]
        with TemporaryDirectory() as scratch:
            for filename, contents in files.items():
                source = Path(scratch) / filename
                source.write_text(contents, encoding="utf-8")
                args.extend(["--attachment", str(source)])
            code, created = self.run_cli("create", *args)
        self.assertEqual(code, 0, created)
        key = created["key"]
        receipts = created["attachments"]
        self.assertEqual(len(receipts), len(files))
        self.assertEqual({item["filename"] for item in receipts}, set(files))
        self.assertEqual({item["status"] for item in receipts}, {"UPLOADED"})
        for item in receipts:
            self.assertEqual(item["size"], len(files[item["filename"]].encode("utf-8")))
        self.assertEqual(self.jira.writes, {("POST", "/issue"): 1,
                                           ("UPLOAD", f"/issue/{key}/attachments"): 2})
        code, detail = self.run_cli("read", "--issue", key)
        self.assertEqual(code, 0, detail)
        self.assertTrue(detail["complete"])
        self.assertEqual({item["filename"]: item["text"] for item in detail["attachments"]}, files)
        self.assertEqual({item["id"] for item in detail["attachments"]},
                         {item["id"] for item in receipts})

    def test_cli_rejects_old_input_file_and_action_conflicts_before_any_jira_request(self):
        with TemporaryDirectory() as scratch:
            old_input = Path(scratch) / "input.json"
            old_input.write_text('{"issue":"DEMO-1"}', encoding="utf-8")
            invalid = [
                ("read", "--input", str(old_input)),
                ("read", "--issue", "DEMO-1", "--body", "Do not add this comment"),
                ("read", "--issue", "DEMO-1", "--include", "summary"),
                ("read", "--issue", "DEMO-1", "--include"),
                ("list", "--label", "etl", "--include", "comments"),
                ("list", "--label", "etl", "--issue-type", "  "),
                ("create", "--project", "DEMO", "--title", "Ambiguous type",
                 "--issue-type", "Task", "--issue-type", "Bug"),
                ("update", "--issue", "DEMO-1", "--status", "Open", "--status", "Done"),
                ("update", "--issue", "DEMO-1", "--description", "First",
                 "--fields", '{"description":"Second"}'),
            ]
            for action, *args in invalid:
                with self.subTest(action=action, args=args):
                    code, error = self.run_cli(action, *args)
                    self.assertEqual(code, 2, error)
                    self.assertEqual(error["status"], "INVALID_INPUT")
                    self.assertTrue(error["error"])
        self.assertEqual(self.jira.calls, [])

    def test_list_combines_status_ids_and_labels_across_server_pages(self):
        result = list_issues(self.jira, {"project": "DEMO", "statuses": ["Open"],
                                        "labels": ["etl"], "limit": 3})
        searches = [params for method, route, params in self.jira.calls if route == "/search"]
        self.assertEqual(self.jira.offsets("/search"), [0, 2])
        self.assertEqual(len({request["jql"] for request in searches}), 1)
        jql = searches[0]["jql"]
        for name in ("project", "DEMO", "status", "labels", "etl"):
            self.assertIn(name.lower(), jql.lower())
        self.assertRegex(jql, r'\b1\b')
        self.assertRegex(jql, r'\b8\b')
        self.assertEqual(jql.upper().count(" AND "), 2)
        self.assertEqual([item["key"] for item in result["issues"]], list(self.jira.issues))
        self.assertTrue(result["complete"])
        self.assertEqual(sum(self.jira.writes.values()), 0)

    def test_list_limit_and_offset_continue_without_repeating_last_item(self):
        first = list_issues(self.jira, {"labels": ["etl"], "limit": 2})
        self.assertEqual(first["returned"], 2)
        self.assertEqual(first["next_start_at"], 2)
        self.assertFalse(first["complete"])
        next_page = list_issues(self.jira, {"labels": ["etl"], "start_at": 2, "limit": 2})
        self.assertEqual([item["key"] for item in next_page["issues"]], ["DEMO-3"])
        self.assertTrue(next_page["complete"])

    def test_list_requires_filter_and_unknown_status_never_runs_a_broad_search(self):
        for data in ({}, {"project": "DEMO"}, {"statuses": ["No such status"]}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                list_issues(self.jira, data)
        self.assertEqual(self.jira.offsets("/search"), [])

    def test_interrupted_list_preserves_valid_pages_and_resumes(self):
        normal_get = self.jira.get
        def interrupt(path, params=None):
            if path == "/search" and params["startAt"] == 2:
                raise JiraError(429, "Rate limited")
            return normal_get(path, params)

        query = {"labels": ["etl"], "limit": 3}
        with patch.object(self.jira, "get", side_effect=interrupt):
            partial = list_issues(self.jira, query)
        self.assertEqual(partial["status"], "PARTIAL")
        self.assertFalse(partial["success"])
        self.assertEqual(partial["next_start_at"], 2)
        self.assertEqual(partial["filters"]["labels"], query["labels"])
        resumed = list_issues(self.jira, {**query, "start_at": partial["next_start_at"]})
        self.assertEqual([i["key"] for i in partial["issues"] + resumed["issues"]], list(self.jira.issues))

    def test_cli_read_selection_controls_sections_and_transport(self):
        key = "DEMO-1"
        issue_url = self.jira.base_url + "/browse/" + key
        url = self.jira.base_url + "/attachment/61/note.txt"
        self.jira.attachments[url] = b"h1. attachment-only marker"
        comment = {"id": "19", "body": "h1. comment-only marker"}
        self.jira.comments[key] = [comment]
        description = "description-only marker\n\n||字段||类型||\n|ID|STRING|\n[说明|https://example.org/]"
        fields = self.jira.issues[key]["fields"]
        fields.update(description=description, comment={"comments": [comment]}, attachment=[
            {"id": "61", "filename": "note.txt", "content": url, "mimeType": "text/plain"}])
        parts = ("description", "comments", "attachments")
        for size in range(1, 4):
            for selected in combinations(parts, size):
                with self.subTest(selected=selected):
                    self.jira.calls.clear()
                    options = [item for part in selected for item in ("--include", part)]
                    code, result = self.run_cli("read", "--issue", issue_url, *options)
                    self.assertEqual(code, 0, result)
                    self.assertTrue(result["complete"])
                    self.assertEqual(result["issue"]["key"], key)
                    self.assertEqual(result["issue"]["url"], issue_url)
                    self.assertNotIn("fields", result["issue"])
                    self.assertNotIn("description", result["issue"])
                    self.assertEqual("description" in result, "description" in selected)
                    if "description" in selected:
                        rendered = result["description"]
                        self.assertIn("| 字段 | 类型 |", rendered)
                        self.assertIn("| --- | --- |", rendered)
                        self.assertIn("| ID | STRING |", rendered)
                        self.assertIn("[说明](https://example.org/)", rendered)
                    if "comments" in selected:
                        self.assertEqual(result["comments"][0]["body"], comment["body"])
                    if "attachments" in selected:
                        self.assertEqual(result["attachments"][0]["text"], "h1. attachment-only marker")
                    for section in ("comments", "attachments"):
                        self.assertEqual(section in result, section in selected)
                    serialized = json.dumps(result, ensure_ascii=False)
                    for part, marker in zip(parts, ("description-only", "comment-only", "attachment-only")):
                        self.assertEqual(serialized.count(marker), int(part in selected))
                    self.assertEqual(bool(self.jira.offsets(f"/issue/{key}/comment")), "comments" in selected)
                    downloads = [route for method, route, _ in self.jira.calls if method == "ATTACHMENT"]
                    self.assertEqual(downloads, [url] if "attachments" in selected else [])
                    self.assertEqual(self.jira.writes, {})

    def test_read_wiki_description_preserves_field_positions_and_literals(self):
        fields = self.jira.issues["DEMO-1"]["fields"]
        fields["description"] = (
            "h1. XX_CE_BANKS_V_RECON_V\r\n"
            " * 调度：{{{}0 0 5 * * ?{}}}\r\n"
            "h2. 字段\r\n"
            "||字段名||类型||注释||目标字段||\r\n"
            "|{{ROW_ID}}|{{rowid}}|\u00a0|{{row_id}}|\r\n"
            "|{{BANK_PARTY_ID}}|{{number(15,0)}}||{{bank_party_id}}|\r\n"
            "{code:sql}\nselect '{{keep}}', '${bizdate}' from T;\n{code}"
        )
        code, result = self.run_cli("read", "--issue", "DEMO-1", "--include", "description")
        self.assertEqual(code, 0, result)
        self.assertTrue(result["complete"])
        lines = result["description"].splitlines()
        self.assertIn("# XX_CE_BANKS_V_RECON_V", lines)
        self.assertIn("- 调度：`0 0 5 * * ?`", lines)
        self.assertIn("## 字段", lines)
        table = [[cell.strip() for cell in line[1:-1].split("|")] for line in lines if line.startswith("|")]
        self.assertEqual(table, [
            ["字段名", "类型", "注释", "目标字段"],
            ["---", "---", "---", "---"],
            ["`ROW_ID`", "`rowid`", "", "`row_id`"],
            ["`BANK_PARTY_ID`", "`number(15,0)`", "", "`bank_party_id`"],
        ])
        self.assertIn("select '{{keep}}', '${bizdate}' from T;", lines)

    def test_read_description_preserves_existing_markdown_and_plain_text(self):
        for description in (
            "普通文本，保留空行。\n\n每天 05:00 运行。\n",
            "# 已有标题\n\n- 调度：`0 0 5 * * ?`\n\n| 名称 |\n| --- |\n| ABC |\n"
            "\n```sql\nselect '{{keep}}';\nh1. literal\n```\n",
            {"type": "doc", "version": 1, "content": []},
        ):
            with self.subTest(description=description):
                self.jira.issues["DEMO-1"]["fields"]["description"] = description
                code, result = self.run_cli("read", "--issue", "DEMO-1", "--include", "description")
                self.assertEqual(code, 0, result)
                self.assertEqual(result["description"], description)

    def test_read_template_preserves_field_values_and_uses_named_custom_fields(self):
        record = self.jira.issues["DEMO-1"]
        fields = record["fields"]
        record["names"] = {"customfield_30101": "期望完成日期", "customfield_30102": "需求用户代表",
                           "customfield_10702": "其他日期", "customfield_10703": "其他人员"}
        representative = [{"displayName": "李四", "key": "user2"}]
        fields.update(customfield_30101="2026-12-20", customfield_30102=representative,
                      duedate="2026-12-25", customfield_10702="2027-01-15",
                      customfield_10703="其他人员原值", customfield_10000=0,
                      issuelinks=[{"outwardIssue": {"key": "DEMO-2"}}, {"inwardIssue": {"key": "DEMO-3"}}])
        code, result = self.run_cli("read", "--issue", "DEMO-1", "--include", "description")
        self.assertEqual(code, 0, result)
        issue = result["issue"]
        self.assertEqual(issue["summary"], fields["summary"])
        self.assertEqual(issue["status"], "Open")
        self.assertEqual(issue["reporter"], fields["reporter"])
        self.assertIsNone(issue["assignee"])
        self.assertEqual(issue["requirement_representative"], representative)
        self.assertEqual(issue["created"], "2026-12-10 14:32")
        self.assertEqual(issue["expected_completion_date"], "2026-12-20")
        self.assertEqual(issue["linked_issues"], "DEMO-2; DEMO-3")
        self.assertIsNotNone(datetime.fromisoformat(issue["read_at"]).tzinfo)
        self.assertNotIn("fields", issue)
        self.assertEqual((issue["project"], issue["issue_type"], issue["labels"]), ("DEMO", "Task", ["etl"]))

    def test_read_only_selected_missing_content_counts_as_unread(self):
        fields = self.jira.issues["DEMO-1"]["fields"]
        fields.pop("description")
        fields.pop("attachment")
        code, result = self.run_cli("read", "--issue", "DEMO-1", "--include", "comments")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["comments"], [])
        self.assertNotIn("errors", result)
        self.assertNotIn("attachments", result)
        code, result = self.run_cli("read", "--issue", "DEMO-1")
        self.assertEqual(code, 3, result)
        self.assertFalse(result["complete"])
        self.assertNotIn("description", result)
        self.assertTrue(any("description" in error for error in result["errors"]))
        self.assertTrue(any("附件" in error for error in result["errors"]))
        fields.update(description=None, attachment=[])
        code, result = self.run_cli("read", "--issue", "DEMO-1")
        self.assertEqual(code, 0, result)
        self.assertIsNone(result["description"])
        self.assertEqual(result["attachments"], [])
        self.assertNotIn("errors", result)

    def test_read_comments_preserves_rich_bodies_and_chronology_across_pages(self):
        key = "DEMO-1"
        body = {"type": "doc", "version": 1, "content": [{"type": "paragraph",
                "content": [{"type": "text", "text": "Reference",
                             "marks": [{"type": "link", "attrs": {"href": "https://example.org/doc"}}]}]}]}
        comments = [{"id": str(i), "created": f"2026-12-0{i}T11:02:00.000+0800",
                     "body": copy.deepcopy(body), "author": {"displayName": f"用户{i}"}}
                    for i in range(1, 4)]
        self.jira.comments[key] = [comments[2], comments[0], comments[1]]
        code, result = self.run_cli("read", "--issue", key, "--include", "comments")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["comments"], comments)
        self.assertEqual(self.jira.offsets(f"/issue/{key}/comment"), [0, 2])

    def test_read_skips_worklog_even_when_jira_returns_it(self):
        key = "DEMO-1"
        self.jira.issues[key]["fields"]["worklog"] = {"startAt": 0, "total": 3, "worklogs": [{"id": "1"}]}
        code, result = self.run_cli("read", "--issue", key, "--include", "description")
        self.assertEqual(code, 0, result)
        self.assertNotIn("worklog", json.dumps(result))
        self.assertEqual(self.jira.offsets(f"/issue/{key}/worklog"), [])

    def test_read_returns_all_comments_and_handles_each_attachment_independently(self):
        key = "DEMO-1"
        comments = [{"id": str(i), "body": f"Comment {i} " + "x" * 550} for i in range(4)]
        self.jira.comments[key] = comments
        raw_fields = self.jira.issues[key]["fields"]
        raw_fields["customfield_12345"] = "retain this custom field"
        raw_fields["comment"] = {"total": len(comments), "comments": comments[:1]}
        raw_fields["attachment"] = [
            {"id": "41", "filename": "note.txt", "mimeType": "text/plain", "size": 11,
             "content": self.jira.base_url + "/attachment/41/note.txt"},
            {"id": "42", "filename": "note.txt", "mimeType": "text/plain", "size": 7,
             "content": self.jira.base_url + "/attachment/42/note.txt"},
        ]
        self.jira.attachments = {
            raw_fields["attachment"][0]["content"]: b"hello world",
            raw_fields["attachment"][1]["content"]: JiraError(403, "Not readable"),
        }
        for identifier in [key, self.jira.base_url + "/browse/" + key]:
            with self.subTest(identifier=identifier):
                self.jira.calls.clear()
                result = read_issue(self.jira, {"issue": identifier})
                self.assertEqual(result["issue"]["key"], key)
                self.assertNotIn("fields", result["issue"])
                self.assertEqual(result["comments"], comments)
                self.assertEqual(self.jira.offsets(f"/issue/{key}/comment"), [0, 2])
                self.assertEqual(result["attachments"][0]["text"], "hello world")
                parsed, denied = result["attachments"]
                self.assertEqual(parsed, {"id": "41", "filename": "note.txt", "text": "hello world"})
                self.assertEqual((denied["id"], denied["filename"], denied["text"]), ("42", "note.txt", None))
                self.assertTrue(denied["error"])
                self.assertFalse(result["complete"])
                self.assertEqual(sum(self.jira.writes.values()), 0)

    def test_read_returns_full_non_text_attachment_with_ambiguous_mime(self):
        from zipfile import ZipFile
        stream = BytesIO()
        tail = "字段末尾"
        body = "字段说明" * 150 + tail
        with ZipFile(stream, "w") as archive:
            archive.writestr("word/document.xml",
                             '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                             '<w:body><w:p><w:r><w:t>' + body + '</w:t></w:r></w:p></w:body></w:document>')
        url = self.jira.base_url + "/attachment/55/spec"
        self.jira.attachments[url] = stream.getvalue()
        self.jira.issues["DEMO-1"]["fields"]["attachment"] = [
            {"id": "55", "filename": "需求附件", "mimeType": "application/octet-stream", "content": url}]
        code, result = self.run_cli("read", "--issue", "DEMO-1", "--include", "attachments")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["attachments"], [{"id": "55", "filename": "需求附件", "text": body}])

    def test_read_foreign_or_ambiguous_link_performs_no_operation(self):
        for link in ("https://other.example.invalid/jira/browse/DEMO-1",
                     self.jira.base_url + "/browse/DEMO-1?selectedIssue=DEMO-2"):
            with self.subTest(link=link), self.assertRaises(ValueError):
                read_issue(self.jira, {"issue": link})
        self.assertEqual(self.jira.calls, [])

    def test_partial_extraction_keeps_readable_content_and_continues_with_next_file(self):
        root = self.jira.base_url + "/attachment/"
        link1, link2 = root + "10/scan.pdf", root + "11/empty.txt"
        self.jira.attachments = {link1: b"%PDF-sample", link2: b""}
        self.jira.issues["DEMO-1"]["fields"]["attachment"] = [
            {"id": "10", "filename": "scan.pdf", "content": link1},
            {"id": "11", "filename": "empty.txt", "content": link2}]
        with patch("issue_reads.extract_text", side_effect=[("可读的第一页", "第 2 页无法识别"), ("", None)]):
            code, result = self.run_cli("read", "--issue", "DEMO-1", "--include", "attachments")
        self.assertEqual(code, 3)
        self.assertFalse(result["complete"])
        self.assertEqual(result["attachments"], [
            {"id": "10", "filename": "scan.pdf", "text": "可读的第一页", "error": "第 2 页无法识别",
             "url": self.jira.base_url + "/rest/api/2/attachment/10"},
            {"id": "11", "filename": "empty.txt", "text": ""}])

    def test_read_distinguishes_empty_comments_from_incomplete_comment_pages(self):
        key = "DEMO-1"
        empty = read_issue(self.jira, {"issue": key})
        self.assertTrue(empty["complete"])
        self.assertEqual(empty["comments"], [])
        self.jira.comments[key] = [{"id": str(i), "body": "Text"} for i in range(3)]
        normal_get = self.jira.get

        def deny_second_page(path, params=None):
            if path.endswith("/comment") and params["startAt"] == 2:
                raise JiraError(403, "Comment page not visible")
            return normal_get(path, params)

        with patch.object(self.jira, "get", side_effect=deny_second_page):
            denied = read_issue(self.jira, {"issue": key})
        self.assertFalse(denied["complete"])
        self.assertEqual(denied["comments"], self.jira.comments[key][:2])
        self.assertTrue(denied["errors"])

    def test_create_verifies_new_key_and_fields(self):
        fields = {"summary": "A new request", "issuetype": {"id": "10001"}}
        result = create_issue(self.jira, {"project": "DEMO", "fields": fields})
        key = result["key"]
        self.assertTrue(result["success"])
        self.assertEqual(result["status"], "CREATED")
        self.assertEqual(self.jira.issues[key]["fields"]["summary"], fields["summary"])
        self.assertEqual(self.jira.issues[key]["fields"]["project"]["key"], "DEMO")
        self.assertEqual(self.jira.writes, {("POST", "/issue"): 1})
        self.assertIn("GET", [method for method, path, _ in self.jira.calls if path == f"/issue/{key}"])

    def test_unknown_create_receipt_does_not_create_again(self):
        self.jira.lose_receipt_for = "/issue"
        result = create_issue(self.jira, {"project": "DEMO", "fields": {
            "summary": "A new request", "issuetype": {"id": "10001"}}})
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "UNVERIFIED")
        self.assertEqual(self.jira.writes, {("POST", "/issue"): 1})
        self.assertEqual(len(self.jira.issues), 4)

    def test_update_uses_field_edit_and_available_transition_then_skips_same_values(self):
        request = {"issue": "DEMO-1", "fields": {"summary": "Updated title"}, "status": "Done"}
        result = update_issue(self.jira, request)
        self.assertTrue(result["success"])
        self.assertEqual(result["status"], "UPDATED")
        self.assertEqual(self.jira.issues["DEMO-1"]["fields"]["summary"], "Updated title")
        self.assertEqual(self.jira.issues["DEMO-1"]["fields"]["status"]["name"], "Done")
        updates = [payload for method, _, payload in self.jira.calls if method == "PUT"]
        self.assertEqual(updates, [{"fields": {"summary": "Updated title"}}])
        duplicate = update_issue(self.jira, request)
        self.assertTrue(duplicate["success"])
        self.assertEqual(duplicate["status"], "NOOP")
        self.assertEqual(self.jira.writes, {("PUT", "/issue/DEMO-1"): 1,
                                           ("POST", "/issue/DEMO-1/transitions"): 1})

    def test_update_unavailable_transition_does_not_write_status(self):
        outcome = update_issue(self.jira, {"issue": "DEMO-1", "status": "Undeclared"})
        self.assertFalse(outcome["success"])
        self.assertEqual(self.jira.writes, {})
        self.assertEqual(self.jira.issues["DEMO-1"]["fields"]["status"]["name"], "Open")

    def test_specified_transition_checks_destination_and_submits_screen_fields_together(self):
        self.jira.transitions.extend([
            {"id": "4", "name": "Archive", "to": {"id": "8", "name": "Archived"}},
            {"id": "9", "name": "Complete after review", "to": {"id": "2", "name": "Done"}},
        ])
        key = "DEMO-1"
        self.jira.issues[key]["fields"]["resolution"] = None
        request = {"issue": key, "status": "Done", "transition_fields": {"resolution": {"name": "Fixed"}}}
        self.assertFalse(update_issue(self.jira, request)["success"])
        self.assertFalse(update_issue(self.jira, {**request, "transition_id": "4"})["success"])
        self.assertEqual(self.jira.writes, {})
        explicit = {**request, "transition_id": "9"}
        self.assertEqual(update_issue(self.jira, explicit)["status"], "UPDATED")
        path = "/issue/DEMO-1/transitions"
        posts = [payload for method, url, payload in self.jira.calls if method == "POST" and url == path]
        self.assertEqual(posts, [{"transition": {"id": "9"}, "fields": request["transition_fields"]}])
        self.assertEqual(update_issue(self.jira, explicit)["status"], "NOOP")
        self.jira.issues[key]["fields"]["resolution"] = None
        self.assertFalse(update_issue(self.jira, explicit)["success"])
        self.assertEqual(self.jira.writes, {("POST", path): 1})

    def test_resume_partial_update_only_transitions_and_keeps_prior_field_receipt(self):
        transitions = self.jira.transitions
        self.jira.transitions = []
        request = {"issue": "DEMO-1", "fields": {"summary": "Accepted"}, "status": "Done"}
        result = update_issue(self.jira, request)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["steps"]["fields"]["status"], "UPDATED")
        self.assertEqual(result["steps"]["status"]["status"], "FAILED")
        self.assertEqual(self.jira.writes, {("PUT", "/issue/DEMO-1"): 1})
        self.jira.transitions = transitions
        resumed = update_issue(self.jira, request)
        self.assertEqual(resumed["steps"]["fields"]["status"], "NOOP")
        self.assertEqual(resumed["steps"]["status"]["status"], "TRANSITIONED")
        self.assertEqual(self.jira.writes, {("PUT", "/issue/DEMO-1"): 1,
                                           ("POST", "/issue/DEMO-1/transitions"): 1})

    def test_comment_add_then_edit_and_skip_unchanged_comment(self):
        request = {"issue": "DEMO-1", "body": "New comment"}
        added = comment_issue(self.jira, request)
        self.assertEqual(added["status"], "ADDED")
        comment_id = added["comment_id"]
        edit = {"issue": "DEMO-1", "comment_id": comment_id, "body": "Corrected comment"}
        updated = comment_issue(self.jira, edit)
        self.assertEqual(updated["status"], "UPDATED")
        self.assertEqual(updated["comment_id"], comment_id)
        self.assertEqual(self.jira.comments["DEMO-1"], [{"id": comment_id, "body": edit["body"]}])
        self.assertEqual(comment_issue(self.jira, edit)["status"], "NOOP")
        self.assertEqual(self.jira.writes, {("POST", "/issue/DEMO-1/comment"): 1,
                                           ("PUT", f"/issue/DEMO-1/comment/{comment_id}"): 1})

    def test_unknown_comment_receipt_never_blindly_appends_again(self):
        self.jira.lose_receipt_for = "/issue/DEMO-1/comment"
        result = comment_issue(self.jira, {"issue": "DEMO-1", "body": "Receipt interrupted"})
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "UNVERIFIED")
        self.assertEqual(len(self.jira.comments["DEMO-1"]), 1)
        self.assertEqual(self.jira.writes, {("POST", "/issue/DEMO-1/comment"): 1})


class TransportTest(unittest.TestCase):
    def test_retry_budget_at_cli_boundary(self):
        cases = (
            (["--action", "read", "--issue", "DEMO-1", "--include", "description"], 503, 3, 4, 0),
            (["--action", "read", "--issue", "DEMO-1", "--include", "description"], 503, 4, 4, 1),
            (["--action", "read", "--issue", "DEMO-1", "--include", "description"], 403, 4, 1, 1),
            (["--action", "comment", "--issue", "DEMO-1", "--body", "note"], 429, 4, 4, 1),
            (["--action", "comment", "--issue", "DEMO-1", "--body", "note"], 503, 4, 1, 3),
        )
        for options, status, failures, calls, expected_exit in cases:
            with self.subTest(options=options, status=status, failures=failures):
                client = JiraClient("https://jira.example.invalid", "test-token")
                errors = [HTTPError(client.base_url, status, "failure", {}, BytesIO()) for _ in range(failures)]
                reply = BytesIO(json.dumps(make_issue(1)).encode())
                reply.status = 200
                output = StringIO()
                with patch.object(client.opener, "open", side_effect=[*errors, reply]) as sent, \
                     patch("jira_client.time.sleep"), patch.object(jira_ops, "JiraClient", return_value=client), \
                     patch.object(jira_ops, "bound_token", return_value="test-token"), redirect_stdout(output):
                    self.assertEqual(jira_ops.main(options), expected_exit)
                result = json.loads(output.getvalue())
                self.assertEqual(sent.call_count, calls)
                if failures == 4 and calls == 4:
                    self.assertIs(result["success"], False)
                    self.assertEqual(result["status"], "FAILED")
                    self.assertIn("重试 3 次", result["error"])

    def test_retry_exhaustion_keeps_already_read_content_and_stops_the_batch(self):
        client = JiraClient("https://jira.example.invalid", "test-token")
        issue = make_issue(1)
        issue["fields"]["attachment"] = [{"id": "1", "filename": "never.txt", "content": "/attachment/never"}]
        first = BytesIO(json.dumps(issue).encode())
        first.status = 200
        errors = [HTTPError(client.base_url, 503, "failure", {}, BytesIO()) for _ in range(4)]
        output = StringIO()
        with patch.object(client.opener, "open", side_effect=[first, *errors]) as sent, \
             patch("jira_client.time.sleep"), patch.object(jira_ops, "JiraClient", return_value=client), \
             patch.object(jira_ops, "bound_token", return_value="test-token"), redirect_stdout(output):
            self.assertEqual(jira_ops.main(["--action", "read", "--issue", "DEMO-1"]), 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["partial_result"]["description"], "Original request")
        self.assertEqual(sent.call_count, 5)

    def test_rest_path_query_and_bound_auth(self):
        client = JiraClient("https://jira.example.invalid/jira", "test-token")
        response = BytesIO(b'{"total": 0}')
        response.status = 200
        with patch.object(client.opener, "open", return_value=response) as opened:
            result = client.get("/search", {"jql": 'labels IN ("验收")'})
        self.assertEqual(result["total"], 0)
        request = opened.call_args.args[0]
        url = urlsplit(request.full_url)
        self.assertEqual(url.path, "/jira/rest/api/2/search")
        self.assertEqual(parse_qs(url.query), {"jql": ['labels IN ("验收")']})
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")

    def test_attachment_redirect_to_another_origin_stops_before_second_request(self):
        client = JiraClient("https://jira.example.invalid/jira", "test-token")
        address = client.base_url + "/secure/attachment/1/note.txt"
        moved = HTTPError(address, 302, "Found", {"Location": "https://elsewhere.invalid/file"}, BytesIO())
        with patch.object(client.opener, "open", side_effect=moved) as opened:
            with self.assertRaises(JiraError):
                client.attachment(address)
            self.assertEqual(opened.call_count, 1)


if __name__ == "__main__":
    unittest.main()
