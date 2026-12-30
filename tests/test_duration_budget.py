import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import yaml

from skillut import parser
from skillut.judge import execute_case


ROOT = Path(__file__).resolve().parents[1]


class DurationBudgetTest(unittest.TestCase):
    def test_generated_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "SKILL.md").write_text("---\nname: sample\n---\n", encoding="utf-8")
            draft, _, _ = parser.emit_draft(parser.parse_skill(tmp), tmp)
            contract = yaml.safe_load(Path(draft).read_text(encoding="utf-8"))
            self.assertEqual(contract["budget"]["max_duration_sec"], 1800)

    def test_template_and_bundled_contracts(self):
        bundled = sorted((ROOT / "contracts").glob("*.yaml"))
        self.assertTrue(bundled)
        for path in [ROOT / "contract_template.yaml", *bundled]:
            with self.subTest(contract=path.name):
                contract = yaml.safe_load(path.read_text(encoding="utf-8"))
                self.assertEqual(contract["budget"]["max_duration_sec"], 1800)

    def test_poll_uses_explicit_contract_budget(self):
        for seconds in (45, 1500, 1800):
            with self.subTest(seconds=seconds):
                runner = Mock()
                runner.submit.return_value = {"run_id": "sample"}
                runner.poll.return_value = {"status": "success", "content": '{"ok": true}'}
                contract = {"skill_code": "sample", "budget": {"max_duration_sec": seconds}}
                case = {"case_id": "C-13#1", "template": "C-13", "sources": ["A"],
                        "payload": {"employee": "test", "arguments": {}},
                        "scenario": {"expect": {"equals": {"ok": True}}}}
                execute_case(case, contract, {}, runner, {"mode": "mock", "templates": {}})
                runner.poll.assert_called_once_with("sample", seconds)
