import unittest

from skillut.core.retry_resources import write_scope


def scope(system="Dataphin", **arguments):
    contract = {"class": "W", "external_writes": [{"system": system}]}
    return write_scope(contract, {"payload": {"arguments": arguments}}, "execute", "chat")


class RetryResourcesTest(unittest.TestCase):
    def test_only_real_writes(self):
        for kind in ("W", "C", "O"):
            contract = {"class": kind, "systems": ["Git"]}
            self.assertIsNotNone(write_scope(contract, {}, "execute", "winnexo"))
            for mode, runner in (("dry-run", "chat"), ("execute", "mock"), ("mock", "mock")):
                self.assertIsNone(write_scope(contract, {}, mode, runner))
        for kind in ("R", "G"):
            self.assertIsNone(write_scope({"class": kind}, {}, "execute", "chat"))

    def test_tables_and_shared_tasks(self):
        a = scope(req={"project_id": 1}, cloud_table=" Orders ", resources=[{"name": "ddl", "id": 42}])
        self.assertTrue(a.conflicts(scope(" dataphin ", target_table="ORDERS")))
        self.assertTrue(a.conflicts(scope(target_table="users", resources=[{"node_id": "42"}])))
        self.assertTrue(a.conflicts(scope(resources=[{"name": "DDL"}])))
        self.assertFalse(a.conflicts(scope(project_id="1", target_table="users", resources=[{"id": 99}])))
        self.assertFalse(a.conflicts(scope(handoff={"target_table": "orders"}, approval={"prod_project_id": 2})))

    def test_use_actual_arguments_before_scenario(self):
        contract = {"class": "W", "systems": ["Dataphin"]}
        case = {"scenario": {"input": {"cloud_table": "old"}}}
        self.assertTrue(write_scope(contract, case, "execute", "chat").conflicts(scope(target_table="old")))
        case["payload"] = {"arguments": {"cloud_table": "new"}}
        actual = write_scope(contract, case, "execute", "chat")
        self.assertTrue(actual.conflicts(scope(target_table="new")))
        self.assertFalse(actual.conflicts(scope(target_table="old")))

    def test_jira_git_and_explicit_ids(self):
        issue = scope("Jira", issue="UT-1")
        self.assertTrue(issue.conflicts(scope("jira", issue_key="ut-1")))
        self.assertFalse(issue.conflicts(scope("jira", issue="UT-2")))
        branch = scope("Git", repository="example.git", branch="dev")
        self.assertTrue(branch.conflicts(scope("git", repository="example/", branch="refs/heads/dev")))
        self.assertFalse(branch.conflicts(scope("git", repository="example.git", branch="test")))
        self.assertFalse(branch.conflicts(scope("git", repository="other.git", branch="dev")))
        self.assertTrue(scope("CRM", resource_id=42).conflicts(scope("crm", target_id="42")))
        self.assertFalse(scope("CRM", resource_id=42).conflicts(scope("crm", target_id=43)))

    def test_unknown_target_and_snapshot_exclude_other_writers(self):
        target = scope(cloud_table="orders")
        self.assertTrue(scope(req={"project_id": 1}).conflicts(target))
        self.assertTrue(scope(cloud_table="other", resources=123).conflicts(target))
        self.assertFalse(scope("Git").conflicts(target))
        self.assertTrue(write_scope({"class": "W"}, {}, "execute", "chat").conflicts(target))
        snapshot = write_scope(
            {"class": "W", "systems": ["Dataphin", "Jira"], "external_writes": [{"system": "Dataphin"}]},
            {"sources": ["A", "X"], "payload": {"arguments": {"cloud_table": "other"}}}, "execute", "chat")
        self.assertTrue(target.conflicts(snapshot))
        self.assertTrue(snapshot.conflicts(scope("Jira", issue="UT-1")))
        self.assertFalse(snapshot.conflicts(scope("Git")))
