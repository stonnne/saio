"""Exercise OCR artifact handling through real PDF conversion and CLI routes."""

from __future__ import annotations

import hashlib
import json
import re
from argparse import Namespace
from pathlib import Path

import pytest

from scholaraio.core.config import Config
from scholaraio.interfaces.cli import attach_asset, attach_pdf
from scholaraio.providers import deepseek_ocr, mineru
from scholaraio.services.ingest import pipeline
from scholaraio.services.ingest_metadata._models import PaperMetadata
from scholaraio.stores.papers import iter_paper_dirs


@pytest.fixture()
def ocr_case(tmp_path, monkeypatch):
    fitz = pytest.importorskip("fitz")
    pdf = tmp_path / "source.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=200, height=300)
        page.draw_rect((20, 60, 120, 180), fill=(1, 0, 0))
        page.insert_text((20, 30), "OCR regression")
        doc.save(pdf)
    cfg = Config()
    cfg._root = tmp_path
    cfg.ingest.pdf_preferred_parser = "deepseek-ocr"
    cfg.ingest.pdf_fallback_order = ["deepseek-ocr"]
    cfg.ingest.pdf_fallback_auto_detect = False
    cfg.ingest.deepseek_ocr_api_key = "test-ocr-key"
    body = {
        "page_count": 1,
        "pages": [
            {
                "index": 0,
                "finish_reason": "stop",
                "text": (
                    "<｜ref｜>title<｜/ref｜><｜box｜>[[0,0,800,200]]<｜/box｜>Original title\n"
                    "<｜ref｜>image<｜/ref｜><｜box｜>[[100,200,600,600]]<｜/box｜>\n"
                    "<｜ref｜>image<｜/ref｜><｜box｜>[[0,0,1000,1000]]<｜/box｜>"
                ),
            }
        ],
    }
    calls = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return body

    def post(url, *, headers, data, files, timeout):
        assert url == deepseek_ocr.ENDPOINT
        assert headers["Authorization"] == "Bearer test-ocr-key"
        assert data == {"purpose": "rich_layout_recognition"}
        with fitz.open(stream=files["file"][1].read(), filetype="pdf") as chunk:
            assert len(chunk) == 1
        calls.append(url)
        return Response()

    monkeypatch.setattr(deepseek_ocr.requests, "post", post)
    monkeypatch.setattr("scholaraio.services.metrics.get_store", lambda: None)
    return pdf, cfg, body, calls


def _image_refs(md: Path) -> list[Path]:
    return [md.parent / ref for ref in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", md.read_text())]


@pytest.mark.parametrize(
    "stem", ["sample", "a" * 97, "a" * 140, "论文" * 25], ids=["short", "boundary", "long", "unicode"]
)
def test_inbox_ocr_moves_all_artifacts_with_long_and_unicode_names(tmp_path, monkeypatch, ocr_case, stem):
    pdf, cfg, _, calls = ocr_case
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    source = inbox / f"{stem}.pdf"
    source.write_bytes(pdf.read_bytes())

    def extract(ctx):
        ctx.meta = PaperMetadata(
            title="OCR evidence", first_author_lastname="Test", year=2026, doi="10.1000/ocr", abstract="Present"
        )
        return pipeline.StepResult.OK

    monkeypatch.setattr(pipeline.STEPS["extract"], "fn", extract)
    pipeline._process_inbox(
        inbox,
        cfg.papers_dir,
        tmp_path / "pending",
        {},
        ["mineru", "extract", "ingest"],
        cfg,
        {"no_api": True},
        False,
        [],
    )
    records = list(iter_paper_dirs(cfg.papers_dir))
    assert len(records) == len(calls) == 1
    paper = records[0]
    refs = _image_refs(paper / "paper.md")
    assert len(refs) == 2 and all(ref.is_file() for ref in refs)
    evidence = json.loads((paper / "deepseek_ocr.json").read_text())
    assert evidence["source_sha256"] == hashlib.sha256(pdf.read_bytes()).hexdigest()
    assert not list(inbox.iterdir())


@pytest.mark.parametrize(
    ("command", "name"),
    [("paper", "paper"), ("asset", "supplementary"), ("asset", "supplementary-" + "a" * 120)],
    ids=["paper", "asset", "long-asset"],
)
@pytest.mark.parametrize("preferred", ["deepseek-ocr", "mineru"])
def test_attach_commands_use_ocr_and_preserve_artifacts(tmp_path, monkeypatch, ocr_case, command, name, preferred):
    pdf, cfg, _, calls = ocr_case
    cfg.ingest.pdf_preferred_parser = preferred
    paper = cfg.papers_dir / "Test-2026-Paper"
    (paper / "images").mkdir(parents=True)
    (paper / "meta.json").write_text(json.dumps({"abstract": "Present"}))
    old_md = "![existing](images/existing.png)\n"
    (paper / "paper.md").write_text(old_md)
    (paper / "images" / "existing.png").write_bytes(b"existing figure")

    def check_server(*args):
        assert preferred == "mineru", "Explicit preferred parser must bypass MinerU"
        return False

    monkeypatch.setattr(mineru, "check_server", check_server)
    monkeypatch.setattr(cfg, "resolved_mineru_api_key", lambda: "")
    monkeypatch.setattr(attach_pdf, "_resolve_paper", lambda *args: paper)
    monkeypatch.setattr(attach_asset, "_resolve_paper", lambda *args: paper)
    indexed = []
    monkeypatch.setattr(pipeline, "step_embed", lambda *args: indexed.append("embed"))
    monkeypatch.setattr(pipeline, "step_index", lambda *args: indexed.append("index"))
    if command == "paper":
        attach_pdf.cmd_attach_pdf(Namespace(paper_id="test", pdf_path=str(pdf), dry_run=False, force=False), cfg)
        md = paper / "paper.md"
        assert indexed == ["embed", "index"]
    else:
        attach_asset.cmd_attach_asset(
            Namespace(paper_id="test", asset_path=str(pdf), name=name, dry_run=False, force=False), cfg
        )
        md = paper / f"{name}.md"
        assert (paper / "paper.md").read_text() == old_md
        assert not indexed
    assert len(calls) == 1
    refs = _image_refs(md)
    assert len(refs) == 2 and all(ref.is_file() for ref in refs)
    assert (paper / "images" / "existing.png").read_bytes() == b"existing figure"
    sidecars = list(paper.glob("*_deepseek_ocr.json"))
    assert len(sidecars) == 1
    evidence = json.loads(sidecars[0].read_text())
    assert evidence["source_sha256"] == hashlib.sha256(pdf.read_bytes()).hexdigest()


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("failure", ["image", "evidence", "markdown"])
def test_failed_publication_restores_previous_outputs(tmp_path, monkeypatch, ocr_case, existing, failure):
    pdf, cfg, body, _ = ocr_case
    output = tmp_path / "output"
    output.mkdir()
    md = output / "paper.md"
    raw = output / "paper_deepseek_ocr.json"
    if existing:
        assert deepseek_ocr.convert_pdf(pdf, md, cfg) == (True, None)
        (output / "images" / "unrelated.png").write_bytes(b"preserve unrelated image")
    before = {p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()}
    body["pages"][0]["text"] = (
        body["pages"][0]["text"]
        .replace("Original title", "New title")
        .replace("[[100,200,600,600]]", "[[0,0,500,500]]")
    )
    real_replace = Path.replace
    failures = []

    def fail_replace(path, target):
        target = Path(target)
        # Fail on the second crop so a preceding replacement must be undone.
        is_image = target.parent == output / "images" and target.name.endswith("-p1-2-0.png")
        if not failures and (
            (failure == "image" and is_image) or target == {"evidence": raw, "markdown": md}.get(failure)
        ):
            failures.append(target)
            raise OSError("injected publication failure")
        return real_replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_replace)
    ok, err = deepseek_ocr.convert_pdf(pdf, md, cfg)
    assert failures and not ok and "injected publication failure" in err
    failed_evidence = output / ("paper_deepseek_ocr.failed.json" if existing else raw.name)
    assert json.loads(failed_evidence.read_text())["chunks"]
    after = {p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file() and p != failed_evidence}
    assert after == before


def test_attach_asset_failed_replacement_keeps_old_markdown_and_evidence(tmp_path, monkeypatch, ocr_case):
    pdf, cfg, body, _ = ocr_case
    paper = tmp_path / "paper"
    paper.mkdir()
    monkeypatch.setattr(attach_asset, "_resolve_paper", lambda *args: paper)
    args = Namespace(paper_id="test", asset_path=str(pdf), name="supplementary", dry_run=False, force=False)
    attach_asset.cmd_attach_asset(args, cfg)
    md = paper / "supplementary.md"
    raw = paper / "supplementary_deepseek_ocr.json"
    original = {p: p.read_bytes() for p in [md, raw, *_image_refs(md)]}
    args.force = True
    body["pages"][0]["text"] = (
        body["pages"][0]["text"]
        .replace("Original title", "New title")
        .replace("[[100,200,600,600]]", "[[0,0,500,500]]")
    )
    real_replace = Path.replace

    def fail_replace(path, target):
        if target == md:
            raise OSError("injected attachment publication failure")
        return real_replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="injected attachment publication failure"):
        attach_asset.cmd_attach_asset(args, cfg)
    assert all(path.read_bytes() == content for path, content in original.items())


def test_successful_replacement_keeps_unrelated_assets(tmp_path, ocr_case):
    pdf, cfg, body, _ = ocr_case
    md = tmp_path / "output" / "paper.md"
    assert deepseek_ocr.convert_pdf(pdf, md, cfg) == (True, None)
    unrelated = md.parent / "images" / "supplement.png"
    unrelated.write_bytes(b"supplement")
    previous_image = _image_refs(md)[0].read_bytes()
    body["pages"][0]["text"] = (
        body["pages"][0]["text"]
        .replace("Original title", "New title")
        .replace("[[100,200,600,600]]", "[[0,0,500,500]]")
    )
    assert deepseek_ocr.convert_pdf(pdf, md, cfg) == (True, None)
    assert "New title" in md.read_text()
    assert _image_refs(md)[0].read_bytes() != previous_image
    assert unrelated.read_bytes() == b"supplement"
    evidence = json.loads((md.parent / "paper_deepseek_ocr.json").read_text())
    assert "New title" in evidence["chunks"][0]["response"]["pages"][0]["text"]
