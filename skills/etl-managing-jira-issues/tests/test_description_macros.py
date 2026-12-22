"""Offline tests for the Jira Wiki character macros turned into Markdown.

A body made only of unsupported macros used to be returned verbatim, so the
reader got raw '{color:...}' and '{*}' in the middle of a table. These cases
pin the conversions and, just as importantly, pin what must stay untouched:
code blocks and bodies that are already Markdown.
"""

import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from jira_description import format_description


class DescriptionMacroTests(unittest.TestCase):
    def test_colour_macro_is_removed_and_text_kept(self):
        self.assertEqual(
            format_description("自{color:#de350b}不可同时参与{color}；"),
            "自不可同时参与；")

    def test_bold_macro_becomes_markdown_emphasis(self):
        self.assertEqual(
            format_description("自{*}2026年12月18日20:00{*}起，礼盒公开发售。"),
            "自**2026年12月18日20:00**起，礼盒公开发售。")

    def test_strike_and_underline_macros(self):
        self.assertEqual(format_description("原价{-}199{-}元"), "原价~~199~~元")
        self.assertEqual(format_description("{+}注意{+}：请核对"), "注意：请核对")

    def test_body_with_only_macros_is_no_longer_returned_verbatim(self):
        body = ("*公开发售*\r\n\r\n"
                "自{*}2026年12月18日20:00{*}起。\r\n\r\n"
                "|1|雅姿礼盒|\r\n")
        rendered = format_description(body)
        self.assertNotIn("{*}", rendered)
        self.assertIn("**2026年12月18日20:00**", rendered)

    def test_macros_inside_code_blocks_are_kept(self):
        body = "{code}\n{color:red}x{color} {*}y{*}\n{code}"
        rendered = format_description(body)
        self.assertIn("{color:red}x{color} {*}y{*}", rendered)

    def test_existing_markdown_is_returned_unchanged(self):
        body = ("# 标题\n\n- 列表 `code`\n\n| a | b |\n| --- | --- |\n| 1 | 2 |\n"
                "\n```sql\n{color:red}select 1{color}\n```\n")
        self.assertEqual(format_description(body), body)

    def test_plain_text_is_returned_unchanged(self):
        body = "普通文本，保留空行。\n\n每天 05:00 运行。\n"
        self.assertEqual(format_description(body), body)


if __name__ == "__main__":
    unittest.main()
