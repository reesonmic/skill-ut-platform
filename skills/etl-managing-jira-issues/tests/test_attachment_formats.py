"""Offline fixtures for Office text, original presentation order, and embedded images."""

from io import BytesIO
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from attachment_text import attachment_format, extract_text


def package(files):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, contents in files.items():
            archive.writestr(name, contents)
    return buffer.getvalue()


class AttachmentFormatsTest(unittest.TestCase):
    def test_presentation_order_notes_and_missing_media(self):
        ns = 'http://schemas.openxmlformats.org/'
        p = ns + 'presentationml/2006/main'
        a = ns + 'drawingml/2006/main'
        r = ns + 'officeDocument/2006/relationships'
        slide = '<p:sld xmlns:p="' + p + '" xmlns:a="' + a + '"><a:p><a:r><a:t>{}</a:t></a:r></a:p></p:sld>'
        def relationships(entries):
            return ('<Relationships>' + ''.join(
                f'<Relationship Id="{identifier}" Target="{path}" Type="{r}/{kind}"/>'
                for identifier, path, kind in entries) + '</Relationships>')
        data = package({
            'ppt/presentation.xml': f'<p:presentation xmlns:p="{p}" xmlns:r="{r}"><p:sldIdLst>'
                                    '<p:sldId r:id="b"/><p:sldId r:id="missing"/><p:sldId r:id="a"/>'
                                    '</p:sldIdLst></p:presentation>',
            'ppt/_rels/presentation.xml.rels': relationships([
                ('a', 'slides/slide1.xml', 'slide'), ('b', 'slides/slide2.xml', 'slide')]),
            'ppt/slides/_rels/slide2.xml.rels': relationships([('n', '../notesSlides/n.xml', 'notesSlide')]),
            'ppt/slides/slide1.xml': slide.format('末页字段'),
            'ppt/slides/slide2.xml': slide.format('首页字段'),
            'ppt/notesSlides/n.xml': slide.format('备注内容'),
            'ppt/media/audio1.wav': b'RIFF',
        })
        self.assertEqual(attachment_format('unknown.bin', 'application/octet-stream', data), '.pptx')
        result, warning = extract_text(data, '.pptx')
        self.assertLess(result.index('首页字段'), result.index('备注内容'))
        self.assertLess(result.index('备注内容'), result.index('末页字段'))
        self.assertIn('audio1.wav', warning)
        self.assertIn('幻灯片 2 缺少页面关联', warning)

    def test_embedded_workbook_keeps_intact_sheets_around_damaged_sheet(self):
        try:
            from openpyxl import Workbook
        except ImportError:
            self.skipTest('openpyxl is optional')
        book = Workbook()
        book.active.title = 'Before'
        book.active.append(['first row'])
        book.create_sheet('Damaged').append(['preserved part'])
        book.create_sheet('After').append(['last row'])
        buf = BytesIO()
        book.save(buf)
        with ZipFile(buf) as archive:
            files = {part: archive.read(part) for part in archive.namelist()}
        name = 'xl/worksheets/sheet2.xml'
        files[name] = files[name].replace(b'</sheetData>', b'<missing></sheetData>')
        doc = package({
            'word/document.xml': '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>',
            'word/embeddings/table.xlsx': package(files),
        })
        text, warning = extract_text(doc, '.docx')
        self.assertIn('first row', text)
        self.assertIn('preserved part', text)
        self.assertIn('last row', text)
        self.assertIn('Damaged', warning)
        self.assertIn('table.xlsx', warning)
        files[name] = b'<broken'
        text, warning = extract_text(package(files), '.xlsx')
        self.assertIn('first row', text)
        self.assertIn('last row', text)
        self.assertIn('Damaged', warning)

    def test_document_body_image_ocr_and_unread_objects(self):
        data = package({
            'word/document.xml': '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                                 '<w:p><w:r><w:t>会员编号</w:t></w:r></w:p></w:document>',
            'word/media/image1.png': b'\x89PNG\r\n\x1a\n',
            'word/embeddings/oleObject1.bin': b'other',
        })
        read_image = Mock(return_value=('字段清单', None))
        with patch.dict(sys.modules, {'attachment_ocr': SimpleNamespace(image_text=read_image)}):
            result, warning = extract_text(data, '.docx')
        read_image.assert_called_once()
        self.assertIn('会员编号', result)
        self.assertIn('字段清单', result)
        self.assertIn('oleObject1.bin', warning)
        self.assertNotIn('image1.png', warning)

    def test_zip_dispatch_keeps_text_and_rejects_disguised_nested_zip(self):
        nested = package({'x.txt': 'nested'})
        outer = package({'notes.txt': '成功', 'nested.dat': nested})
        kind = attachment_format('attachment.bin', None, outer)
        self.assertEqual(kind, '.zip')
        result, warning = extract_text(outer, kind)
        self.assertIn('成功', result)
        self.assertIn('nested.dat', warning)
        self.assertIn('嵌套', warning)

    @unittest.skipUnless(shutil.which('soffice') or shutil.which('libreoffice'), 'LibreOffice is optional')
    def test_rtf_local_conversion(self):
        text, warning = extract_text(b'{\\rtf1\\ansi First paragraph\\par Last paragraph}', '.rtf')
        self.assertIn('First paragraph', text)
        self.assertIn('Last paragraph', text)
        self.assertIsNone(warning)
