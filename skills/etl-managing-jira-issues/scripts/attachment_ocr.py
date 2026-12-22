"""Extract readable text locally from images and individual PDF pages."""

from contextlib import closing, ExitStack
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unicodedata


def _recognize(image):
    from PIL import Image, ImageOps
    # Scale only the raster sent to OCR. Preserve the source bytes and orientation.
    if image.width * image.height > 50_000_000:
        raise ValueError("图片像素数超过单页 OCR 上限")
    image = ImageOps.exif_transpose(image).convert("RGBA")
    white = Image.new("RGB", image.size, "white")
    white.paste(image, mask=image.getchannel("A"))
    data = BytesIO()
    white.save(data, format="PNG")
    binary = shutil.which("tesseract")
    if binary:
        langs = os.environ.get("JIRA_OCR_LANG", "chi_sim+eng")
        command = [binary, "stdin", "stdout", "-l", langs]
    elif sys.platform == "darwin" and shutil.which("osascript"):
        command = ["/usr/bin/osascript", "-l", "JavaScript", str(Path(__file__).with_name("ocr_vision.js"))]
    else:
        raise ValueError("本地 OCR 不可用，请安装 Tesseract 和所需识别语言包")
    try:
        proc = subprocess.run(command, input=data.getvalue(), capture_output=True, timeout=90)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("本页 OCR 识别超时") from exc
    if proc.returncode:
        detail = "请核对 Tesseract 及 " + langs + " 语言包" if binary else "请核对本机系统文字识别服务"
        raise ValueError("OCR 未完成，" + detail)
    text = proc.stdout.decode("utf-8").strip()
    if not text:
        raise ValueError("未识别到可读文字")
    return text


def image_text(content):
    from PIL import Image
    texts, warnings = [], []
    with Image.open(BytesIO(content)) as image:
        for i in range(getattr(image, "n_frames", 1)):
            try:
                image.seek(i)
                texts.append(_recognize(image))
            except Exception as exc:
                warnings.append(f"图片第 {i + 1} 帧：{exc}")
    return "\n".join(texts), "\n".join(warnings) or None


def _raster_page(document, index):
    with closing(document[index]) as page:
        width, height = page.get_size()
        if width <= 0 or height <= 0:
            raise ValueError("无法确定页面尺寸")
        scale = min(3.0, (24_000_000 / (width * height)) ** 0.5)
        with closing(page.render(scale=scale)) as bitmap:
            return _recognize(bitmap.to_pil())


def _normalized(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()


def pdf_text(content):
    from pypdf import PdfReader
    with ExitStack() as stack:
        return _pdf_pages(PdfReader(BytesIO(content)), content, stack)


def _pdf_pages(document, content, stack):
    pages, warnings = [], []
    raster = None
    for idx in range(len(document.pages)):
        pieces = []
        native = ""
        try:
            page = document.pages[idx]
            try:
                native = page.extract_text() or ""
            except Exception:
                pass  # A complete raster read can recover a damaged text layer.
            if native.strip():
                pieces.append(native)
                # OCR each image, so text already present on the page is not read a second time.
                native_lines = {_normalized(line) for line in native.splitlines()}
                for i in range(len(page.images)):
                    try:
                        image = page.images[i].image
                        if image is None:
                            raise ValueError("无法解码内嵌图片")
                        recognized = _recognize(image)
                        extra = [line for line in recognized.splitlines() if _normalized(line) not in native_lines]
                        if extra:
                            pieces.append("\n".join(extra))
                    except Exception as exc:
                        warnings.append(f"PDF 第 {idx + 1} 页第 {i + 1} 张图片：{exc}")
            else:
                if raster is None:
                    import pypdfium2 as pdfium
                    raster = stack.enter_context(closing(pdfium.PdfDocument(content)))
                pieces.append(_raster_page(raster, idx))
        except Exception as exc:
            warnings.append(f"PDF 第 {idx + 1} 页：{exc}")
        pages.append("\n".join(pieces))
    return "\n".join(page for page in pages if page), "\n".join(warnings) or None
