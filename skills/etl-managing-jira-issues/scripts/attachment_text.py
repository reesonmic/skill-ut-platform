"""Read the contents of Jira attachments. Temporary converters only see generated paths."""

import codecs
from io import BytesIO
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile


TEXT_SUFFIXES = {".txt", ".md", ".csv", ".tsv", ".log", ".json", ".xml", ".yaml", ".yml", ".sql"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"}
OFFICE_EXPANDED_LIMIT = 128 * 1024 * 1024
LEGACY_CONVERSIONS = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx", ".rtf": ".docx",
                      ".odt": ".docx", ".ods": ".xlsx", ".odp": ".pptx"}
MIME_SUFFIXES = {
    "application/zip": ".zip", "application/x-zip-compressed": ".zip",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/msword": ".doc", "application/vnd.ms-excel": ".xls",
    "application/vnd.ms-powerpoint": ".ppt", "application/rtf": ".rtf", "text/rtf": ".rtf",
    "application/vnd.oasis.opendocument.text": ".odt",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.oasis.opendocument.presentation": ".odp",
    "application/json": ".json", "application/xml": ".xml", "application/yaml": ".yaml",
    "image/png": ".png", "image/jpeg": ".jpg", "image/tiff": ".tif", "image/gif": ".gif",
    "image/bmp": ".bmp", "image/webp": ".webp",
}
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
DRAWING = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
PRESENTATION = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
RELATION = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def attachment_format(name, mime, content=None):
    """Prefer recognized file signatures when Jira supplied a generic name or MIME type."""
    if content:
        for signature, suffix in ((b"%PDF-", ".pdf"), (b"\x89PNG\r\n\x1a\n", ".png"),
                                  (b"\xff\xd8\xff", ".jpg"), (b"II*\x00", ".tif"), (b"MM\x00*", ".tif"),
                                  (b"GIF87a", ".gif"), (b"GIF89a", ".gif"), (b"{\\rtf", ".rtf")):
            if content.startswith(signature):
                return suffix
        if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
            return ".webp"
        if (content.startswith(b"BM") and len(content) >= 26 and
                int.from_bytes(content[14:18], "little") in {12, 40, 52, 56, 64, 108, 124}):
            return ".bmp"
        if content.startswith((b"PK\x03\x04", b"PK\x05\x06")):
            try:
                with ZipFile(BytesIO(content)) as archive:
                    for part, suffix in (("word/document.xml", ".docx"), ("xl/workbook.xml", ".xlsx"),
                                         ("ppt/presentation.xml", ".pptx")):
                        if part in archive.NameToInfo:
                            return suffix
                    if "mimetype" in archive.NameToInfo and archive.getinfo("mimetype").file_size < 128:
                        kind = MIME_SUFFIXES.get(archive.read("mimetype").decode("ascii", errors="replace").strip())
                        if kind in {".odt", ".ods", ".odp"}:
                            return kind
                    return ".zip"
            except (BadZipFile, RuntimeError):
                pass
    mime = (mime or "").partition(";")[0].strip().lower()
    suffix = PurePosixPath(name or "").suffix.lower()
    if suffix in TEXT_SUFFIXES | IMAGE_SUFFIXES | set(MIME_SUFFIXES.values()):
        return suffix
    return MIME_SUFFIXES.get(mime) or (".txt" if mime.startswith("text/") else None)


def _plain_text(content):
    if content.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return content.decode("utf-32")
    if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return content.decode("utf-16")
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return content.decode("gb18030")


def _paragraphs(archive, name, namespace):
    root = ElementTree.fromstring(archive.read(name))
    def paragraph_text(node):
        for item in node:
            if item.tag == namespace + "t":
                yield item.text or ""
            elif item.tag in {namespace + "br", namespace + "cr", namespace + "tab"}:
                yield "\t" if item.tag.endswith("tab") else "\n"
            elif item.tag not in {namespace + "p", namespace + "pPr", namespace + "rPr", namespace + "endParaRPr"}:
                # Nested paragraphs are visited independently. Tab stops in styles are not content.
                yield from paragraph_text(item)
    return "\n".join("".join(paragraph_text(p)) for p in root.iter(namespace + "p"))


def _relationships(archive, part):
    folder, filename = posixpath.split(part)
    rels = posixpath.join(folder, "_rels", filename + ".rels")
    if rels not in archive.NameToInfo:
        return {}
    return {r.get("Id"): (r.get("Type", "").split("/")[-1],
                          posixpath.normpath(posixpath.join(folder, r.attrib["Target"])).lstrip("/"))
            for r in ElementTree.fromstring(archive.read(rels)) if r.get("TargetMode") != "External"}


def _presentation_parts(archive, warnings):
    part = "ppt/presentation.xml"
    try:
        slides = ElementTree.fromstring(archive.read(part)).find(PRESENTATION + "sldIdLst")
        rels = _relationships(archive, part)
        order = [rels.get(s.get(RELATION + "id")) for s in slides] if slides is not None else []
        if not order and any(re.fullmatch(r"ppt/slides/slide\d+\.xml", n) for n in archive.namelist()):
            raise ValueError("演示文稿缺少放映顺序")
    except (KeyError, ElementTree.ParseError, ValueError, BadZipFile) as exc:
        warnings.append(f"放映顺序未核实，按页文件编号读取：{exc}")
        numbered = [(int(match[1]), name) for name in archive.namelist()
                    if (match := re.fullmatch(r"ppt/slides/slide(\d+)\.xml", name))]
        order = [("slide", name) for _, name in sorted(numbered)]
    for index, relation in enumerate(order, 1):
        if not relation or relation[0] != "slide":
            warnings.append(f"幻灯片 {index} 缺少页面关联")
            continue
        _, name = relation
        yield f"幻灯片 {index}", name
        try:
            notes = _relationships(archive, name)
        except (KeyError, ElementTree.ParseError, BadZipFile) as exc:
            warnings.append(f"幻灯片 {index} 备注关联读取失败：{exc}")
            continue
        for kind, target in notes.values():
            if kind == "notesSlide":
                yield f"幻灯片 {index} 备注", target


def _recover_xlsx(content):
    """Recover stored cell values sheet by sheet when a broken XML header prevents opening the book."""
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    rows, gaps = [], ["工作簿常规解析失败，已按工作表恢复原始单元格值，显示格式未核实"]
    with ZipFile(BytesIO(content)) as archive:
        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        rels = _relationships(archive, "xl/workbook.xml")
        strings = []
        if "xl/sharedStrings.xml" in archive.NameToInfo:
            try:
                with archive.open("xl/sharedStrings.xml") as stream:
                    for _, node in ElementTree.iterparse(stream):
                        if node.tag == ns + "si":
                            strings.append("".join(t.text or "" for t in node.iter(ns + "t")))
                            node.clear()
            except (ElementTree.ParseError, BadZipFile) as exc:
                gaps.append(f"共享文本表未读全：{exc}")
        for sheet in workbook.iter(ns + "sheet"):
            name = sheet.get("name", "")
            rows.append(f"[{name}]")
            try:
                _, path = rels[sheet.attrib[RELATION + "id"]]
                with archive.open(path) as stream:
                    for _, cell in ElementTree.iterparse(stream):
                        if cell.tag != ns + "c":
                            continue
                        value = cell.findtext(ns + "v", "")
                        if cell.find(ns + "f") is not None:
                            value = "=" + cell.findtext(ns + "f", "")
                        elif cell.get("t") == "s":
                            value = strings[int(value)]
                        elif cell.get("t") == "inlineStr":
                            value = "".join(t.text or "" for t in cell.iter(ns + "t"))
                        rows.append(f'{cell.get("r", "")}\t{value}')
                        cell.clear()
            except (KeyError, ValueError, IndexError, ElementTree.ParseError, BadZipFile) as exc:
                gaps.append(f"工作表 {name} 未读全：{exc}")
    return "\n".join(rows), "\n".join(gaps)


def _spreadsheet_text(content, suffix):
    rows, warnings = [], []
    if suffix == ".xlsx":
        try:
            from openpyxl import load_workbook
            workbook = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
        except Exception:
            return _recover_xlsx(content)
        try:
            for sheet in workbook:
                rows.append("[" + sheet.title + "]")
                try:
                    sheet.reset_dimensions()
                    for row in sheet.iter_rows(values_only=True):
                        rows.append("\t".join("" if value is None else str(value) for value in row))
                except Exception as exc:
                    warnings.append(f"工作表 {sheet.title} 未读全：{exc}")
        finally:
            workbook.close()
    else:
        import xlrd
        workbook = xlrd.open_workbook(file_contents=content, on_demand=True)
        try:
            for name in workbook.sheet_names():
                rows.append("[" + name + "]")
                try:
                    sheet = workbook.sheet_by_name(name)
                    for i in range(sheet.nrows):
                        rows.append("\t".join(str(value) for value in sheet.row_values(i)))
                except Exception as exc:
                    warnings.append(f"工作表 {name} 未读全：{exc}")
        finally:
            workbook.release_resources()
    return "\n".join(rows), "\n".join(warnings) or None


def _office_text(content, suffix, *, include_embedded=True):
    texts, warnings = [], []
    with ZipFile(BytesIO(content)) as archive:
        remaining = OFFICE_EXPANDED_LIMIT - sum(part.file_size for part in archive.infolist())
        if remaining < 0:
            raise ValueError("Office 文件解压体积超过 128 MiB")
        if suffix == ".xlsx":
            text, warning = _spreadsheet_text(content, suffix)
            texts.append(text)
            if warning:
                warnings.append(warning)
        elif suffix == ".docx":
            parts = ["word/document.xml"] + sorted(n for n in archive.namelist() if n.endswith(".xml")
                    and (n.startswith(("word/header", "word/footer")) or
                         n in {"word/footnotes.xml", "word/endnotes.xml", "word/comments.xml"}))
            for name in parts:
                try:
                    texts.append(_paragraphs(archive, name, WORD))
                except (ElementTree.ParseError, KeyError, BadZipFile) as exc:
                    warnings.append(f"{name} 未读全：{exc}")
        else:
            for label, name in _presentation_parts(archive, warnings):
                try:
                    text = _paragraphs(archive, name, DRAWING)
                    if text.strip():
                        texts.extend(("[" + label + "]", text))
                except (ElementTree.ParseError, KeyError, BadZipFile) as exc:
                    warnings.append(f"{label} 未读全：{exc}")
        for part in archive.infolist():
            name = part.filename
            if part.is_dir():
                continue
            if "/embeddings/" in name:
                try:
                    if not include_embedded:
                        raise ValueError("多层嵌入的对象未展开")
                    data = archive.read(part)
                    kind = attachment_format(name, None, data)
                    if kind in {".docx", ".xlsx", ".pptx"}:
                        with ZipFile(BytesIO(data)) as child:
                            child_size = sum(member.file_size for member in child.infolist())
                        if child_size > remaining:
                            raise ValueError("内嵌文档超过 Office 累计解压上限")
                        remaining -= child_size
                        text, warning = _office_text(data, kind, include_embedded=False)
                    elif kind in TEXT_SUFFIXES | IMAGE_SUFFIXES | {".xls", ".pdf"}:
                        text, warning = extract_text(data, kind, include_embedded=False)
                    else:
                        raise ValueError("暂不支持此内嵌对象")
                    if text:
                        texts.extend((f"[内嵌 {PurePosixPath(name).name}]", text))
                    if warning:
                        warnings.append(f"{name}：{warning}")
                except Exception as exc:
                    warnings.append(f"{name} 未读全：{exc}")
            elif name.startswith("xl/drawings/drawing") and name.endswith(".xml"):
                try:
                    text = _paragraphs(archive, name, DRAWING)
                    if text.strip():
                        texts.extend((f"[图形 {PurePosixPath(name).name}]", text))
                except (ElementTree.ParseError, KeyError, BadZipFile) as exc:
                    warnings.append(f"{name} 中的图形文字未读全：{exc}")
            elif "/charts/chart" in name and name.endswith(".xml"):
                try:
                    root = ElementTree.fromstring(archive.read(part))
                    values = [e.text for e in root.iter() if e.text and e.tag in
                              {DRAWING + "t", "{http://schemas.openxmlformats.org/drawingml/2006/chart}v"}]
                    if values:
                        texts.extend((f"[图表 {PurePosixPath(name).name}]", "\n".join(values)))
                except (ElementTree.ParseError, KeyError, BadZipFile) as exc:
                    warnings.append(f"{name} 图表数据未读全：{exc}")
            elif "/media/" in name:
                try:
                    from attachment_ocr import image_text
                    data = archive.read(part)
                    if attachment_format(name, None, data) not in IMAGE_SUFFIXES:
                        warnings.append(f"{name} 的内嵌媒体格式暂不支持")
                        continue
                    text, warning = image_text(data)
                    if text:
                        texts.extend((f"[图片 {PurePosixPath(name).name}]", text))
                    if warning:
                        warnings.append(f"{name}：{warning}")
                except Exception as exc:
                    warnings.append(f"{name} 图片读取失败：{exc}")
    return "\n".join(texts), "\n".join(warnings) or None


def _convert_document(content, suffix, *, include_embedded):
    """Convert locally using a private, macro-disabled profile and fixed generated paths."""
    tool = shutil.which("soffice") or shutil.which("libreoffice")
    if not tool:
        raise ValueError(f"读取 {suffix} 需要本地 LibreOffice 转换器")
    if suffix in {".odt", ".odp", ".ods"}:
        with ZipFile(BytesIO(content)) as archive:
            if sum(part.file_size for part in archive.infolist()) > OFFICE_EXPANDED_LIMIT:
                raise ValueError("OpenDocument 文件解压体积超过 128 MiB")
    target = LEGACY_CONVERSIONS[suffix]
    with TemporaryDirectory(prefix="jira-office-") as temp:
        directory = Path(temp)
        profile = directory / "profile"
        user = profile / "user"
        user.mkdir(parents=True)
        (user / "registrymodifications.xcu").write_text(
            '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
            '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
            '<prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>'
            '<prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop></item>'
            '<item oor:path="/org.openoffice.Office.Calc/Content/Update">'
            '<prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item>'
            '<item oor:path="/org.openoffice.Office.Writer/Content/Update">'
            '<prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item></oor:items>', encoding="utf-8")
        input_path = directory / ("input" + suffix)
        input_path.write_bytes(content)
        result = subprocess.run([tool, "-env:UserInstallation=" + profile.as_uri(), "--headless",
                                 "--norestore", "--convert-to", target[1:], "--outdir",
                                 str(directory), str(input_path)], cwd=directory, timeout=60,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        output = input_path.with_suffix(target)
        if result.returncode or not output.is_file():
            raise ValueError(f"{suffix} 转换失败，请核对文件是否损坏、加密或格式不匹配")
        if output.stat().st_size > OFFICE_EXPANDED_LIMIT:
            raise ValueError("转换结果超过 128 MiB")
        return _office_text(output.read_bytes(), target, include_embedded=include_embedded)


def extract_text(content, suffix, *, include_embedded=True):
    """Return full extracted text and identify any unverified portions."""
    if suffix in TEXT_SUFFIXES:
        return _plain_text(content), None
    if suffix in IMAGE_SUFFIXES:
        from attachment_ocr import image_text
        return image_text(content)
    if suffix == ".pdf":
        from attachment_ocr import pdf_text
        return pdf_text(content)
    if suffix in {".docx", ".xlsx", ".pptx"}:
        return _office_text(content, suffix, include_embedded=include_embedded)
    if suffix == ".xls":
        if shutil.which("soffice") or shutil.which("libreoffice"):
            try:
                return _convert_document(content, suffix, include_embedded=include_embedded)
            except (ValueError, OSError, subprocess.TimeoutExpired):
                pass  # Retain readable BIFF cells if the full document conversion fails.
        text, warning = _spreadsheet_text(content, suffix)
        return text, "\n".join(filter(None, [warning, "已读取 XLS 单元格，内嵌图形与对象需用 LibreOffice 核实"]))
    if suffix == ".zip":
        from attachment_archive import zip_text
        def read_member(name, data):
            kind = attachment_format(name, None, data)
            if kind == ".zip":
                return "", "嵌套 ZIP 未展开"
            return extract_text(data, kind)
        return zip_text(content, read_member)
    if suffix in LEGACY_CONVERSIONS:
        return _convert_document(content, suffix, include_embedded=include_embedded)
    raise ValueError("暂不支持此附件格式")
