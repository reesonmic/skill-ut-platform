import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import yaml

from skillut import parser
from skillut.core import service
from skillut.web import create_app


class SkillVersionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_zip_draft(self):
        package = self.root / "sample.zip"
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("sample/SKILL.md", "---\nname: sample\nversion: v1.10\n---\n")
        parsed = parser.parse_skill(str(package))
        draft, _, _ = parser.emit_draft(parsed, str(self.root))
        self.assertEqual(yaml.safe_load(Path(draft).read_text())["skill_version"], "v1.10")
        self.assertEqual(parser.resolve_version("sample", str(package)), "v1.10")

    def test_missing_version(self):
        (self.root / "SKILL.md").write_text("---\nname: sample\n---\n正文 v9.9")
        self.assertEqual(parser.resolve_version("sample", str(self.root), "old"), "未记录")
        self.assertEqual(parser.resolve_version("sample", None, "legacy"), "legacy")

    def test_live_version_and_report_snapshot(self):
        with patch.object(service, "SKILLS_DIR", str(self.root)), \
                patch.object(service, "build_gitstore", return_value=None):
            app = create_app(database_uri="sqlite:///:memory:")
        app.config.update(TESTING=True, LOGIN_DISABLED=True)
        ctx = app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        svc = app.extensions["svc"]
        code = "etl-clarifying-requirements"
        contract = yaml.safe_load((Path(service.ROOT) / "contracts" / f"{code}.yaml").read_text())
        contract["skill_version"] = "old"
        md = self.root / "SKILL.md"
        header = f"---\nname: {code}\nmetadata:\n  version: VERSION\n---\n"
        md.write_text(header.replace("VERSION", "v1.0"))
        sid = svc.import_skill(str(self.root), contract_override=contract)
        first = svc.run_test(sid, mode="dry-run", execute=False)
        md.write_text(header.replace("VERSION", "v1.1"))
        self.assertEqual(svc.list_skills()[0]["version"], "v1.1")
        self.assertEqual(svc.get_skill(sid)["contract"]["skill_version"], "v1.1")
        second = svc.run_test(sid, mode="dry-run", execute=False)
        self.assertIn("技能版本 v1.0", svc.get_report_html(first))
        self.assertIn("技能版本 v1.1", svc.get_report_html(second))
