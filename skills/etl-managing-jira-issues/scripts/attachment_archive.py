"""Read ZIP attachment members in archive order, without extracting to disk."""

from io import BytesIO
import stat
from zipfile import BadZipFile, ZipFile


ZIP_EXPANDED_LIMIT = 128 * 1024 * 1024


def zip_text(content, reader):
    """Return member text and any gaps. reader(name, data) handles individual files."""
    sections = []
    gaps = []
    remaining = ZIP_EXPANDED_LIMIT
    try:
        with ZipFile(BytesIO(content)) as archive:
            for member in archive.infolist():
                if member.is_dir():
                    continue
                name = member.filename
                try:
                    if member.flag_bits & 1:
                        raise ValueError("文件已加密")
                    if stat.S_ISLNK(member.external_attr >> 16):
                        raise ValueError("符号链接的目标内容未包含在此成员中")
                    if name.casefold().endswith(".zip"):
                        raise ValueError("嵌套 ZIP 未展开")
                    if member.file_size > remaining:
                        raise ValueError("读取此成员将超过 ZIP 的 128 MiB 解压上限")
                    remaining -= member.file_size
                    text, warning = reader(name, archive.read(member))
                    if text or not warning:
                        sections.append(f"[{name}]\n{text}")
                    if warning:
                        gaps.append(f"{name}：{warning}")
                except Exception as exc:
                    # One unreadable member must not discard text from its siblings.
                    gaps.append(f"{name}：{exc}")
    except (BadZipFile, OSError, UnicodeError) as exc:
        gaps.append(f"ZIP 文件无法读取：{exc}")
    if not sections and not gaps:
        return "", "ZIP 内没有文件"
    return "\n\n".join(sections), "\n".join(gaps) or None
