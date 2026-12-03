"""解析与分块测试：TXT/MD/PDF、扫描件检测、段落定位。"""
import pytest

from app.ingestion import pdfs, texts
from app.ingestion.chunker import build_chunks, split_paragraphs
from conftest import build_empty_pdf, build_pdf


class TestTextParsing:
    def test_utf8_and_paragraphs(self):
        text = "第一段：营业收入 4.5 亿元。\n同段第二行。\n\n第二段：毛利率 68%。"
        paras = split_paragraphs(text, page=None)
        assert len(paras) == 2
        assert paras[0].index == 1 and paras[1].index == 2
        assert "同段第二行" in paras[0].text  # 单换行保留同段
        assert paras[0].char_start == 0

    def test_gbk_decode(self):
        raw = "中文内容测试，营业收入数据。".encode("gbk")
        assert "营业收入" in texts.decode_bytes(raw)

    def test_undecodable_raises(self):
        with pytest.raises(texts.TextDecodeError):
            texts.parse_text_source(b"\xff\xfe\x00\xd8\x00\xe7" * 100)

    def test_empty_file_raises(self):
        with pytest.raises(texts.TextDecodeError):
            texts.parse_text_source(b"   \n \n")


class TestChunker:
    def test_merge_and_locator(self):
        paras = [None] * 3
        base = split_paragraphs("甲" * 200, page=None)  # 单段
        paras = split_paragraphs(
            "一" * 200 + "\n\n" + "二" * 200 + "\n\n" + "三" * 400, page=None)
        chunks = build_chunks(paras)
        assert chunks, "至少一块"
        assert chunks[0].para_start == 1
        assert chunks[0].char_end > chunks[0].char_start
        joined = "".join(c.text for c in chunks)
        assert "一" in joined and "三" in joined

    def test_long_paragraph_split_by_sentence(self):
        paras = split_paragraphs("营收增长百分之十。" * 200, page=None)
        chunks = build_chunks(paras)
        assert len(chunks) > 1
        assert all(len(c.text) <= 1200 for c in chunks)

    def test_pdf_page_paragraph_numbering(self):
        paras = pdfs._page_to_paragraphs(3, "第一行\n第二行\n\n第三行")
        assert all(p.page == 3 for p in paras)
        assert [p.index for p in paras] == [1, 2]
        assert paras[0].text == "第一行\n第二行"  # 保留行边界，不能将表格数字黏连
        assert paras[0].metadata['table_structure'] == 'unknown'


class TestPdfParsing:
    def test_text_pdf(self):
        data = build_pdf("Revenue 2024: 4.5 billion. Net profit 0.6 billion. "
                         "Gross margin 68 percent for the year.")
        paras = pdfs.parse_pdf_source(data)
        assert paras and paras[0].page == 1
        assert "Revenue 2024" in paras[0].text

    def test_scanned_pdf_rejected(self):
        with pytest.raises(pdfs.ScannedPdfError) as e:
            pdfs.parse_pdf_source(build_empty_pdf())
        assert "扫描" in str(e.value)

    def test_corrupt_pdf_rejected(self):
        with pytest.raises(pdfs.PdfParseError):
            pdfs.parse_pdf_source(b"not a pdf at all")
