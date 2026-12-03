"""Internal download of discovered SSE announcement PDFs; no search capability."""
from .base import ProviderError


class SSEProvider:
    def __init__(self, http):
        self.http = http

    def fetch_filing(self, url: str) -> dict:
        document = self.http.request_document(url, headers={
            "User-Agent": "Mozilla/5.0 (compatible; FinancialAssistant/0.1)",
            "Referer": "https://www.sse.com.cn/", "Accept": "application/pdf"})
        if document["content_type"] not in {"application/pdf", "application/x-pdf"}:
            raise ProviderError("unsupported_content_type", "上交所原文没有返回 PDF 类型")
        if not document["body"].lstrip().startswith(b"%PDF-"):
            raise ProviderError("invalid_response", "上交所 PDF 文件头无效")
        return document
