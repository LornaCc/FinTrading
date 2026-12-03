"""段落切分与块（chunk）组织：保留页码/段落号/字符偏移，便于定位引用。"""
import re
from copy import deepcopy
from dataclasses import dataclass, field

_SENTENCE_SPLIT = re.compile(r"(?<=[。！？!?；;])|(?<=\.)\s")

MAX_CHUNK_CHARS = 1200  # 单块硬上限，超出按句子切分
TARGET_CHUNK_CHARS = 700  # 顺序合并段落的目标块大小


@dataclass
class Paragraph:
    page: int | None  # PDF 页码（1 起）；纯文本为 None
    index: int  # PDF：页内段落序号；纯文本：全文段落序号（1 起）
    char_start: int
    char_end: int
    text: str
    metadata: dict = field(default_factory=dict)


@dataclass
class Chunk:
    page: int | None
    para_start: int
    para_end: int
    char_start: int
    char_end: int
    text: str
    metadata: dict = field(default_factory=dict)


def _merge_metadata(paragraphs: list[Paragraph]) -> dict:
    """Combine table rows without duplicating original cells or inventing spans."""
    merged = {}
    tables = {}
    for paragraph in paragraphs:
        for key, value in paragraph.metadata.items():
            if key != 'tables':
                merged.setdefault(key, deepcopy(value))
        for table in paragraph.metadata.get('tables', []):
            key = table['table_id']
            if key not in tables:
                tables[key] = deepcopy(table)
                continue
            existing = tables[key]
            for field_name in ('cells', 'headers', 'footnotes'):
                id_name = 'id' if field_name == 'footnotes' else 'cell_id'
                items = {item[id_name]: item for item in existing.get(field_name, [])}
                for item in table.get(field_name, []):
                    items.setdefault(item[id_name], deepcopy(item))
                existing[field_name] = list(items.values())
            existing['row_indices'] = sorted(set(existing.get('row_indices', []) + table.get('row_indices', [])))
            if 'row_texts' in table:
                existing.setdefault('row_texts', {}).update(deepcopy(table['row_texts']))
            existing['warnings'] = sorted(set(existing.get('warnings', []) + table.get('warnings', [])))
            if table.get('structure_status') != 'parsed':
                existing['structure_status'] = 'unknown'
    if tables or any('tables' in paragraph.metadata for paragraph in paragraphs):
        merged['tables'] = list(tables.values())
    if tables:
        merged['table_structure'] = 'parsed' if all(table.get('structure_status') == 'parsed'
                                                   for table in tables.values()) else 'unknown'
    if any('warnings' in paragraph.metadata for paragraph in paragraphs):
        merged['warnings'] = sorted({warning for paragraph in paragraphs
                                     for warning in paragraph.metadata.get('warnings', [])})
    if merged.get('format') == 'pdf':
        regions = [{'page': paragraph.page, 'paragraph': paragraph.index,
                    'bbox': deepcopy(paragraph.metadata['bbox']),
                    'char_start': paragraph.char_start, 'char_end': paragraph.char_end}
                   for paragraph in paragraphs if paragraph.metadata.get('bbox')]
        if regions:
            merged['regions'] = regions
            boxes = [region['bbox'] for region in regions]
            merged['bbox'] = [min(b[0] for b in boxes), min(b[1] for b in boxes),
                              max(b[2] for b in boxes), max(b[3] for b in boxes)]
    return merged


def _pdf_block_kind(paragraph: Paragraph) -> tuple | None:
    """Keep PDF prose and distinct tables separate; rows retain their own headers."""
    if paragraph.metadata.get('format') != 'pdf':
        return None
    return tuple(table['table_id'] for table in paragraph.metadata.get('tables', []))


def split_paragraphs(text: str, page: int | None = None) -> list[Paragraph]:
    """按空行分段；单个换行保留在同一段内，并记录精确字符偏移。"""
    paragraphs: list[Paragraph] = []
    lines = text.split("\n")
    offset = 0
    buf: list[str] = []
    buf_start = 0

    def flush(end_offset: int) -> None:
        nonlocal buf, buf_start
        if buf:
            raw = "\n".join(buf)
            joined = raw.strip()
            if joined:
                text_start = buf_start + len(raw) - len(raw.lstrip())
                paragraphs.append(
                    Paragraph(page=page, index=len(paragraphs) + 1,
                              char_start=text_start, char_end=text_start + len(joined),
                              text=joined)
                )
            buf = []

    for line in lines:
        if line.strip():
            if not buf:
                buf_start = offset
            buf.append(line)
        else:
            flush(offset)
        offset += len(line) + 1
    flush(offset)

    # 纯文本（page=None）按全文重新编号；PDF 页内编号由调用方逐页重置
    if page is None:
        for i, p in enumerate(paragraphs, 1):
            p.index = i
    return paragraphs


def _split_long_paragraph(par: Paragraph) -> list[Paragraph]:
    """超长段落按句子边界切分，各片段保留原段落编号。"""
    pieces: list[Paragraph] = []
    start = 0
    while start < len(par.text):
        end = min(start + MAX_CHUNK_CHARS, len(par.text))
        if end < len(par.text):
            boundaries = [m.end() for m in _SENTENCE_SPLIT.finditer(par.text, start, end)
                          if m.end() > start]
            if boundaries:
                end = boundaries[-1]
        metadata = deepcopy(par.metadata)
        if metadata.get('tables'):
            metadata['table_fragment'] = True
            metadata['table_structure'] = 'unknown'
            for table in metadata['tables']:
                table['structure_status'] = 'unknown'
                table['warnings'] = sorted(set(table.get('warnings', []) + ['row_text_fragmented']))
        pieces.append(Paragraph(par.page, par.index, par.char_start + start,
                                par.char_start + end, par.text[start:end], metadata))
        start = end
    return pieces


def build_chunks(paragraphs: list[Paragraph],
                 target: int = TARGET_CHUNK_CHARS) -> list[Chunk]:
    target = min(max(1, target), MAX_CHUNK_CHARS)
    chunks: list[Chunk] = []
    cur_paras: list[Paragraph] = []

    def flush() -> None:
        nonlocal cur_paras
        if not cur_paras:
            return
        separator = "\n\n" if cur_paras[0].metadata.get('char_offset_basis') == 'page_serialized_text' else "\n"
        text = separator.join(p.text for p in cur_paras)
        chunks.append(Chunk(
            page=cur_paras[0].page,
            para_start=cur_paras[0].index,
            para_end=cur_paras[-1].index,
            char_start=cur_paras[0].char_start,
            char_end=cur_paras[-1].char_end,
            text=text,
            metadata=_merge_metadata(cur_paras),
        ))
        cur_paras = []

    for par in paragraphs:
        if len(par.text) > MAX_CHUNK_CHARS:
            flush()
            for piece in _split_long_paragraph(par):
                chunks.append(Chunk(piece.page, piece.index, piece.index,
                                    piece.char_start, piece.char_end, piece.text, piece.metadata))
            continue
        separator_size = 2 if par.metadata.get('char_offset_basis') == 'page_serialized_text' else 1
        cur_size = sum(len(p.text) for p in cur_paras) + max(0, len(cur_paras) - 1) * separator_size
        if cur_paras and (cur_paras[-1].page != par.page
                          or _pdf_block_kind(cur_paras[-1]) != _pdf_block_kind(par)
                          or cur_size + separator_size + len(par.text) > target):
            flush()
        cur_paras.append(par)
    flush()
    return chunks
