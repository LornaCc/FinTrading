"""Internal download of already discovered official CNinfo PDFs, not announcement search."""
from .base import ProviderError


class CNInfoProvider:
    def __init__(self, http):
        self.http = http

    def fetch_filing(self, url: str) -> dict:
        document = self.http.request_document(url, headers={
            "User-Agent": "Mozilla/5.0 (compatible; FinancialAssistant/0.1)",
            "Referer": "https://www.cninfo.com.cn/", "Accept": "application/pdf"})
        if document["content_type"] not in {"application/pdf", "application/x-pdf"}:
            raise ProviderError("unsupported_content_type", "巨潮原文没有返回 PDF 类型")
        if not document["body"].lstrip().startswith(b"%PDF-"):
            raise ProviderError("invalid_response", "巨潮 PDF 文件头无效")
        return document
