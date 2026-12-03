"""Bounded text-layer PDF parsing with page-local financial table geometry."""
import io
import time
import hashlib

import pdfplumber
from pypdf import PdfReader

from .chunker import Paragraph
from .pdf_continuations import PARSER_VERSION, annotate_continuations
from .pdf_tables import PdfLayoutLimitError, extract_page_layout, check_deadline

# 少于该字符量认为没有可用文本层（扫描件）
MIN_TEXT_CHARS = 30
MIN_CHARS_PER_PAGE = 10
MAX_PDF_PAGES = 500
MAX_PDF_BYTES = 50 * 1024 * 1024
MAX_TOTAL_CHARS = 3000000
MAX_SERIALIZED_CHARS = 8000000
MAX_TOTAL_TABLES = 1000
DEFAULT_PARSE_SECONDS = 180


class ScannedPdfError(Exception):
    """疑似扫描版（图片型）PDF，本版本不支持 OCR。"""


class PdfParseError(Exception):
    pass


def _page_to_paragraphs(page_no: int, page_text: str) -> list[Paragraph]:
    """保留文本层原有换行与页码；没有版面证据时不恢复表格行列。"""
    blocks = [b for b in page_text.split("\n\n") if b.strip()]
    if not blocks:
        blocks = [page_text]
    paragraphs: list[Paragraph] = []
    offset = 0
    for block in blocks:
        text = block.strip()
        if text:
            start = page_text.find(block, offset)
            if start < 0:
                start = offset
            start += len(block) - len(block.lstrip())
            paragraphs.append(Paragraph(page=page_no, index=len(paragraphs) + 1,
                                        char_start=start, char_end=start + len(text),
                                        text=text, metadata={'format': 'pdf',
                                            'parser': 'pypdf_text_v2', 'table_structure': 'unknown',
                                            'text_extraction': 'text_layer', 'tables': [],
                                            'warnings': ['PDF 表格行列、单位关联及跨页结构未恢复']}))
            offset = start + len(text)
    return paragraphs


def parse_pdf_source(data: bytes, *, deadline: float | None = None) -> list[Paragraph]:
    """Parse machine-generated PDFs with local geometry and conservative continuation references.

    Offsets address each page's serialized text, rather than PDF byte offsets.
    Deadline checks surround parser calls and each row/page; they are cooperative
    and cannot interrupt a third-party PDF decoder inside a single call.
    """
    deadline = min(deadline, time.monotonic() + DEFAULT_PARSE_SECONDS) if deadline is not None else time.monotonic() + DEFAULT_PARSE_SECONDS
    check_deadline(deadline)
    if len(data) > MAX_PDF_BYTES:
        raise PdfParseError('PDF 文件大小超过解析预算')
    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as e:  # pypdf 对损坏文件抛多种异常
        raise PdfParseError(f"PDF 文件无法解析：{e}") from e
    if getattr(reader, "is_encrypted", False):
        try:
            if not reader.decrypt(""):
                raise PdfParseError("PDF 已加密，无法读取")
        except Exception as e:
            raise PdfParseError("PDF 已加密，无法读取") from e
    try:
        page_count = len(reader.pages)
    except Exception as e:
        raise PdfParseError(f'PDF 页面目录无法解析：{e}') from e
    if not page_count:
        raise PdfParseError("PDF 没有任何页面")
    if page_count > MAX_PDF_PAGES:
        raise PdfParseError(f'PDF 页数超过解析预算（最多 {MAX_PDF_PAGES} 页）')
    check_deadline(deadline)
    total_chars = serialized_chars = table_count = 0
    paragraphs = []
    document_warnings = []
    raw_hash = hashlib.sha256(data).hexdigest()
    previous_pieces, previous_height = [], 0
    try:
        with pdfplumber.open(io.BytesIO(data)) as document:
            for page_no, page in enumerate(document.pages, 1):
                check_deadline(deadline)
                try:
                    total_chars += len(page.chars)
                    if total_chars > MAX_TOTAL_CHARS:
                        raise PdfLayoutLimitError('PDF 全文字符数超过解析预算')
                    pieces, count, warnings = extract_page_layout(page, page_no, deadline=deadline)
                    table_count += count
                    if table_count > MAX_TOTAL_TABLES:
                        raise PdfLayoutLimitError('PDF 全文表格数超过解析预算')
                    document_warnings.extend(f'page_{page_no}:{warning}' for warning in warnings)
                    offset = 0
                    for paragraph_index, (text, metadata, _) in enumerate(pieces, 1):
                        check_deadline(deadline)
                        serialized_chars += len(text)
                        if serialized_chars > MAX_SERIALIZED_CHARS:
                            raise PdfLayoutLimitError('PDF 表头上下文展开超过解析预算')
                        metadata.update(format='pdf', parser=PARSER_VERSION, parser_version=PARSER_VERSION,
                                        page=page_no, page_width=float(page.width), page_height=float(page.height),
                                        coordinate_system='pdf_points_top_left', text_extraction='text_layer',
                                        char_offset_basis='page_serialized_text', content_sha256=raw_hash,
                                        identity_kind='raw_material', raw_snapshot_saved=False)
                        metadata['warnings'] = sorted(set(metadata.get('warnings', []) + warnings))
                        if 'rotated_text_layout_not_supported' in warnings:
                            metadata['table_structure'] = 'unknown'
                            for table in metadata['tables']:
                                table['structure_status'] = 'unknown'
                                table['warnings'] = sorted(set(table['warnings'] + ['rotated_text_layout_not_supported']))
                        paragraphs.append(Paragraph(page=page_no, index=paragraph_index,
                                                    char_start=offset, char_end=offset + len(text), text=text, metadata=metadata))
                        offset += len(text) + 2
                    if not warnings or not set(warnings).intersection({
                            'rotated_text_layout_not_supported', 'overlapping_table_candidate_not_parsed',
                            'table_candidate_not_parsed', 'table_geometry_budget_exceeded'}):
                        annotate_continuations(previous_pieces, pieces, previous_height=previous_height, height=page.height)
                        previous_pieces, previous_height = pieces, page.height
                    else:
                        previous_pieces = []
                finally:
                    page.close()
    except (TimeoutError, ScannedPdfError):
        raise
    except PdfLayoutLimitError as e:
        raise PdfParseError(str(e)) from e
    except Exception as e:
        raise PdfParseError(f'PDF 版面解析失败：{e}') from e
    check_deadline(deadline)
    if total_chars < MIN_TEXT_CHARS or not paragraphs:
        raise ScannedPdfError(
            "未提取到足够的文本层，疑似扫描版/图片型 PDF，本版本暂不支持（无 OCR）"
        )
    # Mixed text/scanned documents retain their text, but every consumer can see
    # that some pages or embedded images have not been read. Never silently omit.
    warnings = sorted(set(document_warnings))
    for paragraph in paragraphs:
        paragraph.metadata['document_warnings'] = warnings
    return paragraphs
