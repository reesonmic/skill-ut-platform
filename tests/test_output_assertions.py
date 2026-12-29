"""通用断言只依赖给定的业务路径和规则。"""
import json
import unittest

from skillut.judge import execute_case
from skillut.output_assertions import check_result, merge_expect


class Replies:
    def __init__(self, rows):
        self.rows = iter(rows)

    def submit(self, request):
        return {"run_id": "local-fixture"}

    def poll(self, run_id, timeout):
        row = next(self.rows)
        content = row if isinstance(row, str) else json.dumps(row, ensure_ascii=False)
        return {"status": "success", "content": content,
                "duration_sec": 1, "total_tokens": 1}


def run(template, rules, outputs, *, defaults=None):
    case = {"case_id": template+"#1", "template": template, "name": "订单检查", "level": "必",
            "sources": ["A"], "assertion": "按路径检查", "payload": {"arguments": {"id": "test"},
            "employee": "test", "client_token": None, "variant_field": "address"}, "scenario": {"expect": rules}}
    contract = {"skill_code": "order-check", "outputs": {"kind": "text",
                "must_contain": ["orders"], "pending_path": "issues.field"},
                "rejection_style": "honest_gap_list", "assertion_rules": defaults or {},
                "systems": [], "class": "R", "side_effect": "none", "budget": {"max_duration_sec": 30, "max_total_tokens": 1000}}
    return execute_case(case, contract, {}, Replies(outputs), {"mode": "mock", "templates": {}})


class OutputAssertions(unittest.TestCase):
    def test_final_json_after_incomplete_process_json(self):
        trace = '<think>{"partial":</think><tool>{"id":1}</tool><tool_end>{}</tool_end>'
        answer = '{"status":"blocked","orders":[]}'
        rules = {"equals": {"status": "blocked", "orders": []}}
        for reply in (answer, trace + answer, trace + '```json\n' + answer + '\n```'):
            with self.subTest(reply=reply):
                result = run("C-13", rules, [reply])
                self.assertEqual(result["verdict"], "PASS", result["checks"])

    def test_process_json_cannot_substitute_for_a_final_result(self):
        trace = '<tool_end>```json\n{"orders":[]}\n```</tool_end>'
        for mode in ("complete", "last"):
            rules = {"output_selection": mode, "equals": {"orders": []}}
            for reply in ("", "没有结果", '{"orders":[1]}', '<think>{"orders":[]}'):
                with self.subTest(mode=mode, reply=reply):
                    self.assertEqual(run("C-13", rules, [trace + reply])["verdict"], "FAIL")

    def test_output_selection_is_scoped_to_the_final_reply(self):
        reply = '<tool>{"orders":[0]}</tool>{"orders":[]}\n{"message":"done"}'
        for mode, expected in (("complete", {"orders": []}), ("last", {"message": "done"})):
            with self.subTest(mode=mode):
                rules = {"output_selection": mode, "equals": expected}
                self.assertEqual(run("C-13", rules, [reply])["verdict"], "PASS")

    def test_array_projection_scopes_text_to_one_value(self):
        rules = {"field_contains": {"issues.field": ["delivery", "address"]}}
        for values, ok in [(["delivery", "address"], False), (["delivery address"], True),
                           ([None, 123], False), ([], False)]:
            with self.subTest(values=values):
                obj = {"issues": [{"field": v} for v in values], "note": "delivery address"}
                self.assertEqual(check_result(obj, rules)[0]["ok"], ok)

    def test_generic_paths_across_templates(self):
        for template in ("C-01", "C-02", "C-03", "C-09", "C-13"):
            with self.subTest(template=template):
                rules = {"output_selection": "last", "field_contains": {"issues.field": "address"}}
                out = {"issues": [{"field": "address", "owner": "anyone"}]}
                self.assertEqual(run(template, rules, [out])["verdict"], "PASS")
                out["issues"][0].update(field="another", note="address")
                self.assertEqual(run(template, rules, [out])["verdict"], "FAIL")

    def test_contract_and_case_paths_are_both_applied(self):
        rules = {"equals": {"orders[0].amount": 0}}
        shared = {"field_contains": {"orders.name": "pear"}}
        obj = {"orders": [{"name": "pear juice", "amount": 0}]}
        self.assertEqual(run("C-13", rules, [obj], defaults=shared)["verdict"], "PASS")
        obj["orders"][0]["name"] = "apple"
        self.assertEqual(run("C-13", rules, [obj], defaults=shared)["verdict"], "FAIL")
        obj["orders"][0].update(name="pear", amount=False)
        self.assertEqual(run("C-13", rules, [obj], defaults=shared)["verdict"], "FAIL")

    def test_missing_explicit_schema_fails(self):
        case = run("C-13", {"validate_schema": True}, [{"orders": []}])
        self.assertEqual(case["verdict"], "FAIL")
        self.assertTrue(any(check["desc"] == "输出 Schema" and check["ok"] is False
                            for check in case["checks"]))

    def test_repeats_ignore_only_configured_values(self):
        rows = [{"orders": [{"id": 1, "trace": i}]} for i in range(5)]
        rules = {"ignore_paths": ["orders.trace"], "equals": {"orders.id": 1}}
        self.assertEqual(run("C-12", rules, rows)["verdict"], "PASS")
        rows[0]["orders"][0]["new"] = True
        self.assertEqual(run("C-12", rules, rows)["verdict"], "FAIL")

    def test_absent_null_and_invalid_path(self):
        obj = {"items": [{"id": 0, "other": None}]}
        for key, expected in [("items.price", True), ("items.other", False), ("items[", False)]:
            self.assertEqual(check_result(obj, {"absent_keys": [key]})[0]["ok"], expected)
        for rules in ({"field_contains": {"items.id": "0"}}, {"empty": {}}, {"cron": "invalid"},
                      {"optional_equals": {"items.id": False}}, {"field_contains": {"items.id": ""}}):
            self.assertFalse(check_result(obj, rules)[0]["ok"])

    def test_hidden_comparisons_are_not_inferred(self):
        output = {"items": [{"customer": "Mike", "owner": "new"}]}
        reference = {"items": [{"customer": "Mike", "owner": "old"}]}
        rules = {"field_contains": {"items.customer": "Mike"}}
        self.assertTrue(all(c["ok"] for c in check_result(output, rules, reference)))
        rules["array_match"] = reference
        self.assertFalse(all(c["ok"] for c in check_result(output, rules, reference)))

    def test_extra_settings_merge_and_legacy_form(self):
        base = {"absent_keys": ["a"], "one_of": {"items.id": [0, "0"]}}
        rules = merge_expect(base, {"absent_keys": ["a", "b"], "one_of": {"items.id": [1]}})
        self.assertEqual(rules, {"absent_keys": ["a", "b"], "one_of": {"items.id": [1]}})
        self.assertEqual(base["one_of"]["items.id"], [0, "0"])
        old = {"field_count": 1, "fields": ["ID"], "error_code": "X"}
        self.assertTrue(all(c["ok"] for c in check_result({"字段": [{"字段名": "ID"}], "错误码": "X"}, old)))
        self.assertTrue(any(not c["ok"] for c in check_result({"字段": [{"字段名": "other"}]}, old)))
