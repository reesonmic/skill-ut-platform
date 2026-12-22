from io import BytesIO
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from attachment_archive import zip_text


def zip_bytes(entries):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return buffer.getvalue()


def plain(name, data):
    return data.decode("utf-8"), None


class AttachmentArchiveTests(unittest.TestCase):
    def test_order_paths_and_full_text(self):
        long_text = "字段说明\n" * 1000
        data = zip_bytes([("交付/", ""), ("交付/字段.txt", long_text), ("其它/字段.txt", "第二份")])
        self.assertEqual(zip_text(data, plain), (f"[交付/字段.txt]\n{long_text}\n\n[其它/字段.txt]\n第二份", None))

    def test_partial_text_and_unreadable_member_do_not_hide_other_files(self):
        def reader(name, data):
            if name.endswith(".pdf"):
                return "第 1 页", "第 2 页无法识别"
            if name.endswith(".bin"):
                raise ValueError("格式不支持")
            return plain(name, data)

        data = zip_bytes([("页.pdf", b""), ("数据.bin", b""), ("附件.zip", b""), ("字段.txt", "会员号")])
        text, reason = zip_text(data, reader)
        self.assertEqual(text, "[页.pdf]\n第 1 页\n\n[字段.txt]\n会员号")
        for gap in ("页.pdf：第 2 页无法识别", "数据.bin：格式不支持", "附件.zip：嵌套 ZIP"):
            self.assertIn(gap, reason)

    def test_empty_and_corrupt_archives_are_identified(self):
        self.assertEqual(zip_text(zip_bytes([("empty/", "")]), plain), ("", "ZIP 内没有文件"))
        self.assertIn("ZIP 文件无法读取", zip_text(b"not a zip", plain)[1])

    def test_corrupt_member_does_not_hide_sibling(self):
        container = zip_bytes([("damaged.txt", b"content A"), ("readable.txt", b"content B")])
        text, reason = zip_text(container.replace(b"content A", b"content X", 1), plain)
        self.assertEqual(text, "[readable.txt]\ncontent B")
        self.assertIn("damaged.txt", reason)

    def test_larger_members_cannot_exhaust_remaining_expansion_budget(self):
        container = zip_bytes([("large.txt", b"12345"), ("fits.txt", b"123"), ("extra.txt", b"12")])
        with patch("attachment_archive.ZIP_EXPANDED_LIMIT", 4):
            text, reason = zip_text(container, plain)
        self.assertEqual(text, "[fits.txt]\n123")
        self.assertIn("large.txt", reason)
        self.assertIn("extra.txt", reason)

    @unittest.skipUnless(shutil.which("zip"), "系统缺少用于制作加密测试附件的 zip 工具")
    def test_encrypted_member_preserves_cleartext_sibling(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "locked.txt").write_text("private", encoding="utf-8")
            subprocess.run(["zip", "-q", "-P", "sample", "bundle.zip", "locked.txt"], cwd=root, check=True)
            with ZipFile(root / "bundle.zip", "a") as archive:
                archive.writestr("open.txt", "可读")
            text, reason = zip_text((root / "bundle.zip").read_bytes(), plain)
        self.assertEqual(text, "[open.txt]\n可读")
        self.assertIn("locked.txt：文件已加密", reason)


if __name__ == "__main__":
    unittest.main()
