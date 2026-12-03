"""TXT / Markdown 解析：按编码尝试解码，Markdown 不做语法转换（作为纯文本研究材料）。"""
from .chunker import Paragraph, split_paragraphs

SUPPORTED_EXTS = {".txt", ".md", ".markdown"}

_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "big5")


class TextDecodeError(Exception):
    pass


def decode_bytes(data: bytes) -> str:
    for enc in _ENCODINGS:
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    raise TextDecodeError("无法解码文件内容（尝试过 utf-8 / gb18030 / big5）")


def parse_text_source(data: bytes) -> list[Paragraph]:
    text = decode_bytes(data)
    if not text.strip():
        raise TextDecodeError("文件为空或不含可读文本")
    return split_paragraphs(text, page=None)
