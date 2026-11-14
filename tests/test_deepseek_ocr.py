from __future__ import annotations

import json

import pytest

from scholaraio.core.config import Config, _build_config
from scholaraio.providers import deepseek_ocr, pdf_fallback


def test_config_opt_in_and_key_isolation(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    cfg = _build_config(
        {
            "llm": {"base_url": "https://other.example/v1", "api_key": "other-secret"},
            "ingest": {"pdf_preferred_parser": "deepseek-ocr", "deepseek_ocr_chunk_pages": 2000},
        },
        tmp_path,
    )
    assert cfg.ingest.pdf_preferred_parser == "deepseek-ocr"
    assert cfg.ingest.deepseek_ocr_chunk_pages == 1000
    assert cfg.resolved_deepseek_ocr_api_key() == ""
    cfg.llm.base_url = "https://api.deepseek.com/v1"
    assert cfg.resolved_deepseek_ocr_api_key() == "other-secret"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dedicated")
    assert cfg.resolved_deepseek_ocr_api_key() == "dedicated"
    cfg.ingest.deepseek_ocr_api_key = "ocr-only"
    assert cfg.resolved_deepseek_ocr_api_key() == "ocr-only"
    monkeypatch.setattr(pdf_fallback, "detect_available_parsers", lambda: ["pymupdf"])
    assert "deepseek-ocr" not in pdf_fallback.resolve_parser_order(["auto"])


@pytest.mark.parametrize(
    "pages",
    [
        [],
        [{"index": 1, "text": "text", "finish_reason": "stop"}],
        [{"index": 0, "text": "text", "finish_reason": "length"}],
        [{"index": 0, "text": None, "finish_reason": "stop"}],
    ],
)
def test_incomplete_pages_rejected(pages):
    with pytest.raises(deepseek_ocr.DeepSeekOCRError):
        deepseek_ocr.validate_pages({"page_count": len(pages), "pages": pages}, 1)


def test_invalid_layout_is_not_silently_dropped():
    for value in ["<｜ref｜>image", "<｜ref｜>image<｜/ref｜><｜box｜>[[0,0,1001,100]]<｜/box｜>"]:
        with pytest.raises(deepseek_ocr.DeepSeekOCRError):
            deepseek_ocr.parse_regions(value)


def test_http_200_error_is_not_success(tmp_path, monkeypatch):
    pdf = tmp_path / "test.pdf"
    pdf.write_bytes(b"%PDF")

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"error": {"code": "gateway_timeout_error"}}

    monkeypatch.setattr(deepseek_ocr.requests, "post", lambda *a, **kw: Response())
    with pytest.raises(deepseek_ocr.DeepSeekOCRError, match="gateway_timeout_error"):
        deepseek_ocr.recognize_pdf(pdf, api_key="test", purpose="text_recognition")


@pytest.mark.parametrize("truncate", [False, True])
def test_conversion_preserves_page_evidence_and_never_publishes_partial_md(tmp_path, monkeypatch, truncate):
    fitz = pytest.importorskip("fitz")
    pdf = tmp_path / "test.pdf"
    with fitz.open() as doc:
        for _ in range(2):
            page = doc.new_page(width=200, height=300)
            page.insert_text((20, 30), "Test")
        doc.save(pdf)
    cfg = Config()
    cfg.ingest.deepseek_ocr_api_key = "test"
    cfg.ingest.deepseek_ocr_chunk_pages = 1
    calls = []

    def recognize(path, **kwargs):
        with fitz.open(path) as doc:
            assert len(doc) == 1
        calls.append(path)
        text = (
            "<｜ref｜>title<｜/ref｜><｜box｜>[[0,0,500,200]]<｜/box｜> # Test\n"
            "<｜ref｜>image<｜/ref｜><｜box｜>[[100,200,600,600]]<｜/box｜>\n"
            "<｜ref｜>table<｜/ref｜><｜box｜>[[0,600,900,900]]<｜/box｜> <table><tr><td>42</td></tr></table>"
        )
        return {
            "page_count": 1,
            "pages": [
                {"index": 0, "text": text, "finish_reason": "length" if truncate and len(calls) == 2 else "stop"}
            ],
        }

    monkeypatch.setattr(deepseek_ocr, "recognize_pdf", recognize)
    md = tmp_path / "output" / "paper.md"
    ok, err = deepseek_ocr.convert_pdf(pdf, md, cfg)
    assert len(calls) == 2
    evidence = json.loads((md.parent / "paper_deepseek_ocr.json").read_text())
    assert [c["start_page"] for c in evidence["chunks"]] == [1, 2]
    if truncate:
        assert not ok and "incomplete" in err
        assert not md.exists()
        assert not (md.parent / "images").exists()
        md.write_text("previous complete document")
        raw = md.parent / "paper_deepseek_ocr.json"
        raw.write_text('{"previous": true}')
        calls.clear()
        ok, _ = deepseek_ocr.convert_pdf(pdf, md, cfg)
        assert not ok
        assert md.read_text() == "previous complete document"
        assert json.loads(raw.read_text()) == {"previous": True}
        assert (md.parent / "paper_deepseek_ocr.failed.json").exists()
    else:
        assert ok and err is None
        content = md.read_text()
        assert "<!-- page: 2 -->" in content and "<table>" in content
        assert "<｜ref｜>" not in content
        assert "# #" not in content
        assert len(list((md.parent / "images").glob("*.png"))) == 2
        for path in (md.parent / "images").glob("*.png"):
            pix = fitz.Pixmap(path)
            assert (pix.width, pix.height) == (200, 240)


def test_explicit_fallback_passes_runtime_config(tmp_path, monkeypatch):
    cfg = Config()
    seen = []

    def convert(pdf, md, config):
        seen.append(config)
        md.write_text("ok")
        return True, None

    monkeypatch.setattr(deepseek_ocr, "convert_pdf", convert)
    ok, parser, _ = pdf_fallback.convert_pdf_with_fallback(
        tmp_path / "a.pdf", tmp_path / "a.md", ["deepseek-ocr"], cfg=cfg
    )
    assert ok and parser == "deepseek-ocr" and seen == [cfg]
