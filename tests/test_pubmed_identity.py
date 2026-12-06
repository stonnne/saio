"""Journal papers without a DOI are identified by their PubMed ID.

Older volumes of many journals never had DOIs registered. Such a paper must
enter the library as a journal article keyed on its PMID, not be parked in
the pending spool or filed under another document type.
"""

from __future__ import annotations

import json
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from scholaraio.interfaces.cli import compat as cli
from scholaraio.services.audit import audit_papers
from scholaraio.services.ingest.identifiers import collect_existing_pmids
from scholaraio.services.ingest.pipeline import InboxCtx, StepResult, step_dedup
from scholaraio.services.ingest_metadata._api import enrich_metadata, query_pubmed
from scholaraio.services.ingest_metadata._models import PaperMetadata, normalize_pmcid, normalize_pmid
from scholaraio.services.ingest_metadata._writer import metadata_to_dict

API = "scholaraio.services.ingest_metadata._api"

KAMATH_TITLE = "Observations on the length and diameter of vessels forming the circle of Willis"
KAMATH_SUMMARY = {
    "uid": "7328048",
    "pubdate": "1981 Oct",
    "source": "J Anat",
    "fulljournalname": "Journal of anatomy",
    "authors": [{"name": "Kamath S", "authtype": "Author"}],
    "sortfirstauthor": "Kamath S",
    "title": KAMATH_TITLE + ".",
    "volume": "133",
    "issue": "Pt 3",
    "pages": "419-23",
    "issn": "0021-8782",
    "pubtype": ["Journal Article"],
    "articleids": [
        {"idtype": "pubmed", "value": "7328048"},
        {"idtype": "pmc", "value": "PMC1167613"},
    ],
}
KAMATH_RECORD = {
    "pmid": "7328048",
    "pmcid": "PMC1167613",
    "doi": "",
    "title": KAMATH_TITLE,
    "authors": ["S Kamath"],
    "first_author_lastname": "Kamath",
    "year": 1981,
    "journal": "Journal of anatomy",
    "volume": "133",
    "issue": "Pt 3",
    "pages": "419-423",
    "issn": "0021-8782",
    "pubtypes": ["Journal Article"],
}


class _Response:
    status_code = 200

    def __init__(self, payload: dict):
        self._payload = payload

    def json(self) -> dict:
        return self._payload


@pytest.fixture()
def no_other_apis(monkeypatch):
    """Crossref, Semantic Scholar and OpenAlex know nothing unless a test says otherwise."""
    monkeypatch.setattr(f"{API}.query_crossref", lambda **_: {})
    monkeypatch.setattr(f"{API}.query_semantic_scholar", lambda **_: {})
    monkeypatch.setattr(f"{API}.query_openalex", lambda **_: {})
    monkeypatch.setattr(f"{API}._query_crossref_relaxed", lambda *_: {})
    monkeypatch.setattr(f"{API}._query_oa_relaxed", lambda *_: {})


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("7328048", "7328048"),
        (" PMID: 7328048 ", "7328048"),
        ("https://pubmed.ncbi.nlm.nih.gov/7328048/", "7328048"),
        (7328048, "7328048"),
        ("10.1000/xyz", ""),
        ("PMC1167613", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_pmid(raw, expected):
    assert normalize_pmid(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("PMC1167613", "PMC1167613"),
        ("1167613", "PMC1167613"),
        ("https://www.ncbi.nlm.nih.gov/pmc/articles/8367475", "PMC8367475"),
        ("https://pmc.ncbi.nlm.nih.gov/articles/PMC8367475/", "PMC8367475"),
        ("", ""),
    ],
)
def test_normalize_pmcid(raw, expected):
    assert normalize_pmcid(raw) == expected


def test_query_pubmed_by_pmid_returns_bibliographic_record(monkeypatch):
    requested: list[str] = []

    def fake_request(url, max_retries=3):
        requested.append(url)
        return _Response({"result": {"uids": ["7328048"], "7328048": KAMATH_SUMMARY}})

    monkeypatch.setattr(f"{API}._request_with_retry", fake_request)

    record = query_pubmed(pmid="PMID: 7328048")

    assert record == KAMATH_RECORD  # trailing period dropped, 419-23 expanded, surname last
    assert "esummary.fcgi" in requested[0] and "id=7328048" in requested[0]


def test_query_pubmed_by_title_keeps_only_a_matching_title(monkeypatch):
    other = dict(KAMATH_SUMMARY, uid="111", title="The circle of Willis in the rabbit.")

    def fake_request(url, max_retries=3):
        if "esearch.fcgi" in url:
            return _Response({"esearchresult": {"idlist": ["111", "7328048"]}})
        return _Response({"result": {"uids": ["111", "7328048"], "111": other, "7328048": KAMATH_SUMMARY}})

    monkeypatch.setattr(f"{API}._request_with_retry", fake_request)

    assert query_pubmed(title=KAMATH_TITLE)["pmid"] == "7328048"
    assert query_pubmed(title="An unrelated paper about turbulent boundary layers") == {}


def test_enrich_uses_pmid_from_openalex_hit_when_no_doi_exists(monkeypatch, no_other_apis):
    monkeypatch.setattr(
        f"{API}.query_openalex",
        lambda **kwargs: (
            {
                "id": "https://openalex.org/W1",
                "doi": None,
                "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/7328048"},
                "title": KAMATH_TITLE,
                "publication_year": 1981,
                "type": "article",
                "primary_location": {"source": {"display_name": "PubMed Central"}},
            }
            if kwargs.get("title")
            else {}
        ),
    )
    asked: list[dict] = []

    def fake_pubmed(**kwargs):
        asked.append(kwargs)
        return dict(KAMATH_RECORD)

    monkeypatch.setattr(f"{API}.query_pubmed", fake_pubmed)

    meta = PaperMetadata(title=KAMATH_TITLE, first_author_lastname="Kamath", year=1981)
    enrich_metadata(meta)

    assert asked == [{"pmid": "7328048"}]
    assert meta.doi == ""
    assert (meta.pmid, meta.pmcid) == ("7328048", "PMC1167613")
    assert (meta.volume, meta.issue, meta.pages) == ("133", "Pt 3", "419-423")
    assert meta.journal == "Journal of anatomy"  # not the repository OpenAlex lists as source
    assert meta.paper_type == "journal-article"
    assert meta.api_sources == ["pubmed", "openalex"]


def test_enrich_finds_doi_less_paper_by_pubmed_title_search(monkeypatch, no_other_apis):
    monkeypatch.setattr(f"{API}.query_pubmed", lambda **kw: dict(KAMATH_RECORD) if kw.get("title") else {})

    meta = PaperMetadata(title=KAMATH_TITLE, first_author_lastname="Kamath", year=1981)
    enrich_metadata(meta)

    assert meta.pmid == "7328048"
    assert meta.extraction_method == "title_search_pubmed"
    assert meta.api_sources == ["pubmed"]


def test_enrich_rejects_pubmed_title_hit_with_other_author_and_year(monkeypatch, no_other_apis):
    monkeypatch.setattr(f"{API}.query_pubmed", lambda **kw: dict(KAMATH_RECORD) if kw.get("title") else {})

    meta = PaperMetadata(title=KAMATH_TITLE, first_author_lastname="Smith", year=2015)
    enrich_metadata(meta)

    assert meta.pmid == ""
    assert meta.extraction_method == "local_only"


def test_enrich_with_known_pmid_corrects_type_and_keeps_local_title(monkeypatch, no_other_apis):
    monkeypatch.setattr(f"{API}.query_pubmed", lambda **kw: dict(KAMATH_RECORD) if kw.get("pmid") else {})

    local_title = "Observations on the Length and Diameter of Vessels Forming the Circle of Willis"
    meta = PaperMetadata(title=local_title, authors=["S. Kamath"], pmid="7328048", paper_type="thesis")
    enrich_metadata(meta)

    assert meta.paper_type == "journal-article"
    assert meta.title == local_title
    assert meta.authors == ["S. Kamath"]
    assert meta.pages == "419-423"
    assert meta.extraction_method == "pmid_lookup"


def test_enrich_with_known_pmid_keeps_local_title_against_title_search_hits(monkeypatch, no_other_apis):
    monkeypatch.setattr(f"{API}.query_pubmed", lambda **kw: dict(KAMATH_RECORD) if kw.get("pmid") else {})
    monkeypatch.setattr(
        f"{API}.query_openalex",
        lambda **kw: (
            {
                "id": "https://openalex.org/W1",
                "title": KAMATH_TITLE.lower(),
                "publication_year": 1981,
                "cited_by_count": 42,
                "authorships": [{"author": {"display_name": "Kamath S"}}],
            }
            if kw.get("title")
            else {}
        ),
    )

    local_title = "Observations on the Length and Diameter of Vessels Forming the Circle of Willis"
    meta = PaperMetadata(title=local_title, authors=["Sylvia Kamath"], first_author_lastname="Kamath", pmid="7328048")
    enrich_metadata(meta)

    assert meta.title == local_title
    assert meta.authors == ["Sylvia Kamath"]
    assert meta.citation_count_openalex == 42
    assert meta.extraction_method == "pmid_lookup"


def test_enrich_discards_pmid_that_belongs_to_another_title(monkeypatch, no_other_apis):
    monkeypatch.setattr(f"{API}.query_pubmed", lambda **kw: dict(KAMATH_RECORD) if kw.get("pmid") else {})

    meta = PaperMetadata(title="Turbulence modeling in boundary layers", pmid="7328048", paper_type="thesis")
    enrich_metadata(meta)

    assert meta.pmid == ""
    assert meta.pages == ""
    assert meta.paper_type == "thesis"


def test_enrich_does_not_ask_pubmed_when_a_doi_is_resolved(monkeypatch, no_other_apis):
    monkeypatch.setattr(
        f"{API}.query_crossref",
        lambda **kw: {"DOI": "10.1234/x", "title": ["Turbulence modeling in boundary layers"]} if kw.get("doi") else {},
    )

    def fail(**_):
        raise AssertionError("PubMed must not be queried for a paper that has a DOI")

    monkeypatch.setattr(f"{API}.query_pubmed", fail)

    meta = PaperMetadata(title="Turbulence modeling in boundary layers", doi="10.1234/x")
    enrich_metadata(meta)

    assert meta.doi == "10.1234/x"


def test_metadata_dict_carries_pubmed_ids():
    ids = metadata_to_dict(PaperMetadata(title="T", pmid="7328048", pmcid="PMC1167613"))["ids"]

    assert ids["pmid"] == "7328048"
    assert ids["pmid_url"] == "https://pubmed.ncbi.nlm.nih.gov/7328048/"
    assert ids["pmcid"] == "PMC1167613"


def _dedup_ctx(tmp_path: Path, meta: PaperMetadata) -> InboxCtx:
    (tmp_path / "papers").mkdir(exist_ok=True)
    return InboxCtx(
        pdf_path=None,
        inbox_dir=tmp_path / "inbox",
        papers_dir=tmp_path / "papers",
        existing_dois={},
        existing_pub_nums={},
        cfg=SimpleNamespace(_root=tmp_path),
        opts={"no_api": False, "dry_run": False},
        pending_dir=tmp_path / "pending",
        md_path=None,
        meta=meta,
    )


def _no_detection(monkeypatch):
    def unexpected(ctx):
        raise AssertionError("a PubMed record needs no patent/thesis/book detection")

    for name in ("_detect_patent", "_detect_thesis", "_detect_book"):
        monkeypatch.setattr(f"scholaraio.services.ingest.pipeline.{name}", unexpected)


def test_step_dedup_admits_doi_less_journal_paper_with_pmid(tmp_path: Path, monkeypatch):
    def fake_enrich(meta):
        meta.pmid = "7328048"
        return meta

    monkeypatch.setattr("scholaraio.services.ingest_metadata.enrich_metadata", fake_enrich)
    _no_detection(monkeypatch)
    ctx = _dedup_ctx(tmp_path, PaperMetadata(title=KAMATH_TITLE))

    assert step_dedup(ctx) == StepResult.OK
    assert ctx.meta.paper_type == "journal-article"
    assert not ctx.is_thesis


def test_step_dedup_rejects_second_copy_of_the_same_pmid(tmp_path: Path, monkeypatch):
    existing = tmp_path / "papers" / "Kamath-1981-Observations"
    existing.mkdir(parents=True)
    (existing / "meta.json").write_text(json.dumps({"doi": "", "ids": {"pmid": "7328048"}}), encoding="utf-8")
    assert collect_existing_pmids(tmp_path / "papers") == {"7328048": existing / "meta.json"}

    monkeypatch.setattr("scholaraio.services.ingest_metadata.enrich_metadata", lambda meta: meta)
    _no_detection(monkeypatch)
    moved: dict[str, object] = {}

    def fake_move_to_pending(ctx, *, issue="no_doi", message="", extra=None):
        moved.update(issue=issue, extra=extra or {})

    monkeypatch.setattr("scholaraio.services.ingest.pipeline._move_to_pending", fake_move_to_pending)
    ctx = _dedup_ctx(tmp_path, PaperMetadata(title=KAMATH_TITLE, pmid="7328048"))

    assert step_dedup(ctx) == StepResult.FAIL
    assert ctx.status == "duplicate"
    assert moved == {"issue": "duplicate", "extra": {"duplicate_of": "Kamath-1981-Observations", "pmid": "7328048"}}


def _write_thesis_filed_article(papers_dir: Path) -> Path:
    paper_d = papers_dir / "Kamath-1981-Observations-on-the-length-and-diameter-of-vessels-forming-the-circle-of-Willis"
    paper_d.mkdir(parents=True)
    (paper_d / "meta.json").write_text(
        json.dumps(
            {
                "id": "dddd-4444",
                "title": KAMATH_TITLE,
                "authors": ["S. Kamath"],
                "first_author": "S. Kamath",
                "first_author_lastname": "Kamath",
                "year": 1981,
                "doi": "",
                "journal": "Journal of Anatomy",
                "paper_type": "thesis",
                "ids": {},
                "toc": [{"title": "Introduction"}],
            }
        ),
        encoding="utf-8",
    )
    (paper_d / "paper.md").write_text(f"# {KAMATH_TITLE}\n\nBody.", encoding="utf-8")
    return paper_d


def _repair_args(**overrides) -> Namespace:
    values = {
        "paper_id": "Kamath-1981-Observations-on-the-length-and-diameter-of-vessels-forming-the-circle-of-Willis",
        "title": KAMATH_TITLE,
        "doi": "",
        "pmid": "",
        "paper_type": "",
        "journal": "",
        "author": "",
        "year": None,
        "no_api": False,
        "dry_run": False,
    }
    values.update(overrides)
    return Namespace(**values)


def test_repair_with_pmid_turns_thesis_filed_article_into_journal_article(tmp_path: Path, monkeypatch, no_other_apis):
    paper_d = _write_thesis_filed_article(tmp_path / "papers")
    monkeypatch.setattr(f"{API}.query_pubmed", lambda **kw: dict(KAMATH_RECORD) if kw.get("pmid") else {})
    cfg = SimpleNamespace(papers_dir=tmp_path / "papers", index_db=tmp_path / "index.db")

    cli.cmd_repair(_repair_args(pmid="7328048"), cfg)

    data = json.loads((paper_d / "meta.json").read_text(encoding="utf-8"))  # directory name unchanged
    assert data["paper_type"] == "journal-article"
    assert data["ids"]["pmid"] == "7328048"
    assert data["ids"]["pmcid"] == "PMC1167613"
    assert (data["volume"], data["issue"], data["pages"]) == ("133", "Pt 3", "419-423")
    assert data["journal"] == "Journal of Anatomy"
    assert data["id"] == "dddd-4444"
    assert data["toc"] == [{"title": "Introduction"}]
    assert not [i for i in audit_papers(tmp_path / "papers") if i.rule == "missing_doi"]


def test_repair_refuses_pmid_of_another_paper(tmp_path: Path, monkeypatch, no_other_apis):
    paper_d = _write_thesis_filed_article(tmp_path / "papers")
    wrong = dict(KAMATH_RECORD, title="Turbulence modeling in boundary layers")
    monkeypatch.setattr(f"{API}.query_pubmed", lambda **kw: dict(wrong) if kw.get("pmid") else {})
    cfg = SimpleNamespace(papers_dir=tmp_path / "papers", index_db=tmp_path / "index.db")
    before = (paper_d / "meta.json").read_text(encoding="utf-8")

    with pytest.raises(SystemExit):
        cli.cmd_repair(_repair_args(pmid="7328048"), cfg)

    assert (paper_d / "meta.json").read_text(encoding="utf-8") == before


def test_repair_type_option_sets_paper_type_without_api(tmp_path: Path):
    paper_d = _write_thesis_filed_article(tmp_path / "papers")
    cfg = SimpleNamespace(papers_dir=tmp_path / "papers", index_db=tmp_path / "index.db")

    cli.cmd_repair(_repair_args(paper_type="Journal Article", pmid="7328048", no_api=True), cfg)

    data = json.loads((paper_d / "meta.json").read_text(encoding="utf-8"))
    assert data["paper_type"] == "journal-article"
    assert data["ids"]["pmid"] == "7328048"


def test_repair_journal_option_wins_over_stored_and_api_names(tmp_path: Path, monkeypatch, no_other_apis):
    paper_d = _write_thesis_filed_article(tmp_path / "papers")
    monkeypatch.setattr(f"{API}.query_pubmed", lambda **kw: dict(KAMATH_RECORD) if kw.get("pmid") else {})
    monkeypatch.setattr(
        f"{API}.query_crossref",
        lambda **kw: (
            {"DOI": "10.1234/x", "title": [KAMATH_TITLE], "container-title": ["J. Anat."]} if kw.get("title") else {}
        ),
    )
    cfg = SimpleNamespace(papers_dir=tmp_path / "papers", index_db=tmp_path / "index.db")

    cli.cmd_repair(_repair_args(pmid="7328048", journal=" Journal of Anatomy and Physiology "), cfg)

    data = json.loads((paper_d / "meta.json").read_text(encoding="utf-8"))
    assert data["journal"] == "Journal of Anatomy and Physiology"
    assert data["pages"] == "419-423"


def test_repeated_repair_lists_each_api_source_once(tmp_path: Path, monkeypatch, no_other_apis):
    paper_d = _write_thesis_filed_article(tmp_path / "papers")
    monkeypatch.setattr(f"{API}.query_pubmed", lambda **kw: dict(KAMATH_RECORD) if kw.get("pmid") else {})
    monkeypatch.setattr(
        f"{API}.query_openalex",
        lambda **kw: {"id": "https://openalex.org/W1", "title": KAMATH_TITLE} if kw.get("title") else {},
    )
    cfg = SimpleNamespace(papers_dir=tmp_path / "papers", index_db=tmp_path / "index.db")

    cli.cmd_repair(_repair_args(pmid="7328048"), cfg)
    cli.cmd_repair(_repair_args(pmid="7328048"), cfg)

    data = json.loads((paper_d / "meta.json").read_text(encoding="utf-8"))
    assert data["api_sources"] == ["pubmed", "openalex"]


def test_audit_still_warns_about_journal_article_with_neither_doi_nor_pmid(tmp_path: Path):
    paper_d = _write_thesis_filed_article(tmp_path / "papers")
    data = json.loads((paper_d / "meta.json").read_text(encoding="utf-8"))
    data["paper_type"] = "journal-article"
    (paper_d / "meta.json").write_text(json.dumps(data), encoding="utf-8")

    assert [i.rule for i in audit_papers(tmp_path / "papers") if i.rule == "missing_doi"] == ["missing_doi"]
