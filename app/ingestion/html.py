"""HTML → 纯文本提取（仅用于公开网页 URL 导入）。"""
import re
from datetime import date
from html.parser import HTMLParser

_DATE_IN_TEXT_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


def _normalize_date(raw: str) -> str | None:
    m = _DATE_IN_TEXT_RE.search(raw)
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not 1900 <= y <= 2100:
        return None
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


class _PublicationDates(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta_dates: list[str] = []
        self.time_dates: list[str] = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "meta":
            name = attributes.get("name") or attributes.get("property") or ""
            if name.casefold() in {"date", "article:published_time"}:
                self.meta_dates.append(attributes.get("content") or "")
        elif tag == "time":
            self.time_dates.append(attributes.get("datetime") or "")


def extract_publish_date(html: str, http_last_modified: str | None = None) -> str | None:
    """只接受发布日期标注；修改时间及 HTTP Last-Modified 不能替代发布日期。"""
    parser = _PublicationDates()
    parser.feed(html)
    for raw in parser.meta_dates + parser.time_dates:
        d = _normalize_date(raw)
        if d:
            return d
    return None


def html_to_text(data: bytes) -> tuple[str, str | None]:
    """兼容旧调用；结构化表格由 parse_html_source 同时保存。"""
    from .html_tables import parse_html_source
    document = parse_html_source(data)
    return document.text, document.title
