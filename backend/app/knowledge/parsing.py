"""文档解析与上传校验。

支持 PDF、DOCX、TXT、Markdown 四种格式：
- PDF 用 pypdf 逐页提取文本，保留页码；
- DOCX 用 python-docx 读取段落与表格，识别标题样式；
- TXT/Markdown 按编码解码，Markdown 识别 # 标题；
- 统一规范化换行与空白，过滤空内容，计算规范化全文中的字符偏移。

解析器不接触数据库事务，只把文件字节转换为结构化文本块。
"""

import io
import re
from dataclasses import dataclass, field
from pathlib import Path

# 允许上传的扩展名 → 可接受的 MIME 类型。
_ALLOWED_MIME: dict[str, set[str]] = {
    "pdf": {"application/pdf"},
    "docx": {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/zip",
    },
    "txt": {"text/plain", "application/octet-stream"},
    "md": {"text/markdown", "text/x-markdown", "text/plain", "application/octet-stream"},
}

# 少于该字符数的文档视为没有可索引内容（例如扫描版 PDF）。
_MIN_TEXT_LENGTH = 10

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")
# 常见中文政策文档的标题形态（短行 + 章节前缀）。
_HEADING_RE = re.compile(
    r"^(第[一二三四五六七八九十百零〇0-9]+[章节条部分]|"
    r"[一二三四五六七八九十]+[、.]|\d+(\.\d+)*[、.\s])"
)


class UploadValidationError(ValueError):
    """上传文件不满足格式/大小/内容约束。"""


class DocumentParseError(ValueError):
    """文件内容无法解析或没有可索引文本。"""


@dataclass
class ParsedBlock:
    """一段规范化后的文本及其来源信息。"""

    text: str
    page_number: int | None = None
    section_title: str | None = None
    start_offset: int = 0
    end_offset: int = 0


@dataclass
class ParsedDocument:
    """一次解析的完整结果。"""

    full_text: str
    blocks: list[ParsedBlock] = field(default_factory=list)
    extension: str = ""


def sanitize_filename(filename: str) -> str:
    """清洗文件名：只保留基名，去掉控制字符并限制长度。

    真实存储路径不使用该名称，它只用于展示与下载时的 Content-Disposition。
    """

    name = Path(filename or "").name
    name = _CONTROL_RE.sub("", name).strip()
    # 去掉可能破坏响应头的字符。
    name = name.replace('"', "").replace("\\", "")
    if name in {"", ".", ".."}:
        name = "document"
    return name[:200]


def detect_extension(filename: str, mime_type: str | None) -> str:
    """根据扩展名与 MIME 判定文档类型，不支持时明确拒绝。"""

    extension = Path(filename or "").suffix.lower().lstrip(".")
    if extension not in _ALLOWED_MIME:
        raise UploadValidationError("仅支持 PDF、DOCX、TXT、Markdown 文件。")
    if mime_type:
        normalized = mime_type.split(";")[0].strip().lower()
        if normalized and normalized not in _ALLOWED_MIME[extension]:
            raise UploadValidationError("文件类型与扩展名不匹配。")
    return extension


def validate_upload(
    data: bytes, filename: str, mime_type: str | None, max_size: int
) -> str:
    """校验上传内容并返回扩展名。

    除了扩展名/MIME，还检查文件魔数与文本可解码性，防止把可执行文件
    或空文件写进知识库。
    """

    if not data:
        raise UploadValidationError("文件内容为空。")
    if len(data) > max_size:
        raise UploadValidationError(
            f"文件超过大小限制（{max_size // (1024 * 1024)} MB）。"
        )

    extension = detect_extension(filename, mime_type)

    if extension == "pdf" and not data.startswith(b"%PDF-"):
        raise UploadValidationError("PDF 文件内容不合法。")
    if extension == "docx":
        # DOCX 是 ZIP 容器；进一步确认包含 word/ 目录，避免普通 zip 混入。
        if not data.startswith(b"PK\x03\x04") or b"word/" not in data[:4096]:
            raise UploadValidationError("DOCX 文件内容不合法。")
    if extension in {"txt", "md"} and b"\x00" in data:
        raise UploadValidationError("文本文件包含非法二进制内容。")

    return extension


def normalize_text(text: str) -> str:
    """统一换行、去掉控制字符、压缩连续空行并清理行尾空白。"""

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_RE.sub("", text)
    lines = [line.rstrip() for line in text.split("\n")]
    text = "\n".join(lines)
    return _MULTI_BLANK_RE.sub("\n\n", text).strip()


def _looks_like_heading(line: str) -> bool:
    """判断一行是否像标题。

    - 带「第 X 章 / 一、 / 1.2」等章节前缀的短行；
    - 很短、且不含句末标点的独立行（例如「退款政策」），通常是人工写的标题。
    """

    stripped = line.strip()
    if not stripped or len(stripped) > 60:
        return False
    if _HEADING_RE.match(stripped):
        return True
    return len(stripped) <= 20 and not re.search(r"[。！？；，,：:!?;]", stripped)


def _split_paragraphs(text: str) -> list[str]:
    """按空行拆分段落；没有空行时按单行拆分，避免整页变成一个超大块。"""

    normalized = normalize_text(text)
    if not normalized:
        return []
    parts = [part.strip() for part in re.split(r"\n\s*\n", normalized)]
    return [part for part in parts if part]


def _parse_pdf(data: bytes) -> list[ParsedBlock]:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001 - pypdf 的异常类型随版本变化
        raise DocumentParseError("PDF 文件无法读取。") from exc

    blocks: list[ParsedBlock] = []
    for page_index, page in enumerate(reader.pages, start=1):
        try:
            page_text = page.extract_text() or ""
        except Exception:  # noqa: BLE001 - 单页失败不应中断整份文档
            page_text = ""
        section_title: str | None = None
        for paragraph in _split_paragraphs(page_text):
            lines = paragraph.split("\n")
            # 段落首行像标题时，后续内容归入该章节。
            if len(lines) > 1 and _looks_like_heading(lines[0]):
                section_title = lines[0].strip()
            blocks.append(
                ParsedBlock(
                    text=paragraph,
                    page_number=page_index,
                    section_title=section_title,
                )
            )
    return blocks


def _parse_docx(data: bytes) -> list[ParsedBlock]:
    from docx import Document as DocxDocument

    try:
        document = DocxDocument(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        raise DocumentParseError("DOCX 文件无法读取。") from exc

    blocks: list[ParsedBlock] = []
    section_title: str | None = None

    def add_paragraph(text: str, *, heading: bool = False) -> None:
        nonlocal section_title
        normalized = normalize_text(text)
        if not normalized:
            return
        if heading:
            section_title = normalized.split("\n")[0][:300]
        blocks.append(
            ParsedBlock(
                text=normalized,
                page_number=None,
                section_title=section_title,
            )
        )

    for paragraph in document.paragraphs:
        style_name = (paragraph.style.name if paragraph.style else "") or ""
        is_heading = style_name.lower().startswith(("heading", "标题"))
        add_paragraph(paragraph.text, heading=is_heading)

    # 表格内容同样属于知识，按行拼接成段落。
    for table in document.tables:
        for row in table.rows:
            cells = [normalize_text(cell.text) for cell in row.cells]
            line = " | ".join(cell for cell in cells if cell)
            if line:
                add_paragraph(line)

    return blocks


def _decode_text(data: bytes) -> str:
    """依次尝试 UTF-8 / GB18030，失败时明确报错。"""

    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise DocumentParseError("文本文件编码无法识别（请使用 UTF-8）。")


def _parse_markdown(data: bytes) -> list[ParsedBlock]:
    text = normalize_text(_decode_text(data))
    blocks: list[ParsedBlock] = []
    section_title: str | None = None
    buffer: list[str] = []

    def flush() -> None:
        if not buffer:
            return
        paragraph = normalize_text("\n".join(buffer))
        buffer.clear()
        if paragraph:
            blocks.append(
                ParsedBlock(text=paragraph, page_number=None, section_title=section_title)
            )

    in_code_block = False
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            in_code_block = not in_code_block
            flush()
            continue
        if not in_code_block and line.lstrip().startswith("#"):
            flush()
            heading = line.lstrip("#").strip()
            if heading:
                section_title = heading[:300]
                blocks.append(
                    ParsedBlock(
                        text=heading,
                        page_number=None,
                        section_title=section_title,
                    )
                )
            continue
        if not line.strip():
            flush()
            continue
        buffer.append(line)
    flush()
    return blocks


def _parse_plain_text(data: bytes) -> list[ParsedBlock]:
    text = normalize_text(_decode_text(data))
    blocks: list[ParsedBlock] = []
    section_title: str | None = None
    for paragraph in re.split(r"\n\s*\n", text):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        first_line = paragraph.split("\n")[0]
        if _looks_like_heading(first_line):
            section_title = first_line.strip()[:300]
        blocks.append(
            ParsedBlock(
                text=paragraph, page_number=None, section_title=section_title
            )
        )
    return blocks


def parse_document(data: bytes, filename: str, mime_type: str | None) -> ParsedDocument:
    """按扩展名解析文档并计算规范化全文偏移。"""

    extension = detect_extension(filename, mime_type)
    try:
        if extension == "pdf":
            blocks = _parse_pdf(data)
        elif extension == "docx":
            blocks = _parse_docx(data)
        elif extension == "md":
            blocks = _parse_markdown(data)
        else:
            blocks = _parse_plain_text(data)
    except DocumentParseError:
        raise
    except Exception as exc:  # noqa: BLE001 - 第三方库异常统一转换
        raise DocumentParseError("文档解析失败。") from exc

    # 去掉空白块后计算偏移；full_text 与偏移一一对应。
    cleaned = [block for block in blocks if block.text.strip()]
    offset = 0
    for index, block in enumerate(cleaned):
        if index > 0:
            offset += 2  # 段落之间用 "\n\n" 连接
        block.start_offset = offset
        offset += len(block.text)
        block.end_offset = offset
    full_text = "\n\n".join(block.text for block in cleaned)

    if len(full_text.strip()) < _MIN_TEXT_LENGTH:
        if extension == "pdf":
            raise DocumentParseError("PDF 未提取到文本内容（可能是扫描件）。")
        raise DocumentParseError("文档没有可索引的文本内容。")

    return ParsedDocument(full_text=full_text, blocks=cleaned, extension=extension)
