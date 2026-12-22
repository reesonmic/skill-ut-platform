"""Regression tests for PDF receipts with mixed native and scanned content."""

from contextlib import ExitStack
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import attachment_ocr


def page(text, images=()):
    result = Mock()
    result.extract_text.return_value = text
    result.images = [Mock(image=image) for image in images]
    return result


class PdfPageTests(unittest.TestCase):
    def test_short_image_value_is_not_lost_when_it_is_part_of_a_native_value(self):
        pdf = Mock(pages=[page("订单 4200\n已确认", ["screenshot"])])
        with ExitStack() as stack, patch.object(attachment_ocr, "_recognize", return_value="已确认\n42"):
            text, warning = attachment_ocr._pdf_pages(pdf, b"", stack)
        self.assertEqual(text.splitlines(), ["订单 4200", "已确认", "42"])
        self.assertIsNone(warning)

    def test_all_unreadable_pages_do_not_return_separator_as_content(self):
        class UnreadablePage:
            def extract_text(self):
                return "x"

            @property
            def images(self):
                raise ValueError("损坏的图片目录")

        class UnreadablePages:
            def __len__(self):
                return 2

            def __getitem__(self, index):
                raise ValueError("损坏的页面目录")

        with ExitStack() as stack:
            text, warning = attachment_ocr._pdf_pages(Mock(pages=UnreadablePages()), b"", stack)
            self.assertEqual(text, "")
            self.assertIn("第 2 页", warning)
            partial, error = attachment_ocr._pdf_pages(Mock(pages=[UnreadablePage(), page("下一页")]), b"", stack)
            self.assertEqual(partial, "x\n下一页")
            self.assertIn("第 1 页", error)
