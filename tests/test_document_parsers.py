import json

import docx
import fitz
import pytest
from typer.testing import CliRunner

from cw.cli import app
from cw.config import bind, initialize
from cw.content.indexer import index
from cw.content.manifest import PARSER_VERSIONS, get_or_build_manifest, read_doc
from cw.core.database import database
from cw.core.exceptions import DocumentReadError, VaultAccessError
from cw.core.hashing import digest


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CW_HOME", str(tmp_path))
    initialize(tmp_path)
    return tmp_path


def _make_pdf_bytes(pages: list[str], toc: list[list] | None = None) -> bytes:
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        if text:
            page.insert_text((72, 72), text)
    if toc:
        doc.set_toc(toc)
    return doc.tobytes()


def _make_docx_bytes() -> bytes:
    import io

    doc = docx.Document()
    doc.add_heading("Project Overview", level=1)
    doc.add_paragraph("Single GPU offline inference constraint.")
    doc.add_heading("Benchmark Results", level=2)
    doc.add_paragraph("Latency is below 200ms.")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Model"
    table.cell(0, 1).text = "Latency"
    table.cell(1, 0).text = "EEGNet"
    table.cell(1, 1).text = "120ms"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_markdown_and_txt_parsing_and_read_doc(home):
    work = bind(home, "work")
    md_path = home / "sources/work/documents/arch.md"
    md_path.write_text(
        "# Architecture\nIntro paragraph.\n\n"
        "```python\n# not a heading\nx = 1\n```\n\n"
        "## Performance\nLatency target < 200ms.\n\n"
        "## Risks\nMemory pressure.\n",
        "utf8",
    )
    txt_path = home / "sources/work/documents/notes.txt"
    txt_path.write_text("line1\nline2\nline3\nline4\n", "utf8")

    report = index(work, list_docs=True)
    by_rel = {s["rel_path"]: s["doc_id"] for s in report["sources"]}
    md_id = by_rel["sources/work/documents/arch.md"]
    txt_id = by_rel["sources/work/documents/notes.txt"]

    with database(home) as db:
        md_manifest = get_or_build_manifest(db, work, md_id)
        assert md_manifest.cache_hit is True
        assert md_manifest.parser_id == "markdown"
        assert md_manifest.toc_confidence == "exact"
        assert [e.heading for e in md_manifest.toc] == [
            "Architecture",
            "Performance",
            "Risks",
        ]

    res_heading = read_doc(work, md_id, heading="Performance")
    assert res_heading.trust_level == "untrusted_source_excerpt"
    assert res_heading.content_hash == digest(md_path.read_bytes())
    assert "Latency target < 200ms." in res_heading.content
    assert "Memory pressure." not in res_heading.content

    res_lines = read_doc(work, txt_id, start_line=2, end_line=3)
    assert res_lines.content == "line2\nline3"
    assert res_lines.locator == {"start_line": 2, "end_line": 3}

    # TXT rejects heading locator
    with pytest.raises(DocumentReadError):
        read_doc(work, txt_id, heading="line1")


def test_pdf_variants_bookmarks_heuristic_page_only_and_scanned(home):
    work = bind(home, "work")
    (home / "sources/work/documents/bookmarked.pdf").write_bytes(
        _make_pdf_bytes(
            ["Chapter 1 Overview text", "Chapter 2 Metrics text"],
            toc=[[1, "Overview", 1], [1, "Metrics", 2]],
        )
    )
    (home / "sources/work/documents/heuristic.pdf").write_bytes(
        _make_pdf_bytes(
            ["1.1 Scope\nSystem scope details", "1.2 Constraints\nHardware limits"]
        )
    )
    (home / "sources/work/documents/plain.pdf").write_bytes(
        _make_pdf_bytes(["Just plain prose on page one.", "More prose on page two."])
    )
    (home / "sources/work/documents/scanned.pdf").write_bytes(_make_pdf_bytes(["", ""]))

    report = index(work, list_docs=True)
    by_rel = {s["rel_path"]: s["doc_id"] for s in report["sources"]}

    with database(home) as db:
        m_bm = get_or_build_manifest(
            db, work, by_rel["sources/work/documents/bookmarked.pdf"]
        )
        assert m_bm.toc_confidence == "embedded"
        assert [e.heading for e in m_bm.toc] == ["Overview", "Metrics"]

        m_heu = get_or_build_manifest(
            db, work, by_rel["sources/work/documents/heuristic.pdf"]
        )
        assert m_heu.toc_confidence == "heuristic"
        assert len(m_heu.toc) == 2

        m_plain = get_or_build_manifest(
            db, work, by_rel["sources/work/documents/plain.pdf"]
        )
        assert m_plain.toc_confidence == "page_only"
        assert m_plain.toc == []

        m_scan = get_or_build_manifest(
            db, work, by_rel["sources/work/documents/scanned.pdf"]
        )
        assert m_scan.toc_confidence == "unsupported_scanned_pdf"
        assert "OCR" in m_scan.short_summary

    # Read bookmarked PDF by heading
    r_bm = read_doc(
        work, by_rel["sources/work/documents/bookmarked.pdf"], heading="Metrics"
    )
    assert "Chapter 2 Metrics text" in r_bm.content
    assert r_bm.locator["start_page"] == 2

    # Read plain PDF by page; heading must fail (no fabricated TOC)
    r_plain = read_doc(
        work, by_rel["sources/work/documents/plain.pdf"], start_page=2, end_page=2
    )
    assert "More prose on page two." in r_plain.content
    with pytest.raises(DocumentReadError):
        read_doc(work, by_rel["sources/work/documents/plain.pdf"], heading="Chapter 1")

    # Scanned PDF must explicitly error about OCR
    with pytest.raises(DocumentReadError, match="unsupported_scanned_pdf"):
        read_doc(
            work, by_rel["sources/work/documents/scanned.pdf"], start_page=1, end_page=1
        )


def test_docx_headings_paragraphs_and_tables(home):
    work = bind(home, "work")
    (home / "sources/work/documents/report.docx").write_bytes(_make_docx_bytes())
    report = index(work, list_docs=True)
    doc_id = report["sources"][0]["doc_id"]

    with database(home) as db:
        m = get_or_build_manifest(db, work, doc_id)
        assert m.parser_id == "docx"
        assert m.toc_confidence == "exact"
        assert [e.heading for e in m.toc] == ["Project Overview", "Benchmark Results"]

    r_sec = read_doc(work, doc_id, heading="Benchmark Results")
    assert "Latency is below 200ms." in r_sec.content
    assert "[Table 1]" in r_sec.content
    assert "EEGNet" in r_sec.content

    r_para = read_doc(work, doc_id, start_paragraph=1, end_paragraph=2)
    assert "Single GPU offline inference constraint." in r_para.content


def test_read_doc_security_validation_cache_invalidation_and_cli(home, monkeypatch):
    work = bind(home, "work")
    personal = bind(home, "personal")
    (home / "sources/personal/documents/secret.md").write_text(
        "# Secret\nPrivate", "utf8"
    )
    work_doc = home / "sources/work/documents/pub.md"
    work_doc.write_text("# Sec1\nOld content\n", "utf8")

    p_rep = index(personal, list_docs=True)
    w_rep = index(work, list_docs=True)
    priv_id = p_rep["sources"][0]["doc_id"]
    work_id = w_rep["sources"][0]["doc_id"]

    # Cross-vault read_doc denied
    with pytest.raises(VaultAccessError):
        read_doc(work, priv_id, start_line=1, end_line=2)

    # Arbitrary file path denied
    with pytest.raises(VaultAccessError):
        read_doc(work, "sources/work/documents/pub.md", start_line=1, end_line=1)

    # Conflicting, missing, and out-of-range locators denied
    with pytest.raises(DocumentReadError):
        read_doc(work, work_id)
    with pytest.raises(DocumentReadError):
        read_doc(work, work_id, heading="Sec1", start_line=1)
    with pytest.raises(DocumentReadError):
        read_doc(work, work_id, start_line=1, end_line=99)

    # Cache invalidates when file content changes or parser version changes
    work_doc.write_text("# Sec1\nUpdated content\n", "utf8")
    with database(home) as db:
        refreshed = get_or_build_manifest(db, work, work_id)
        assert refreshed.cache_hit is False
        assert "Updated content" in refreshed.short_summary

    monkeypatch.setitem(PARSER_VERSIONS, "markdown", "2.0.0")
    with database(home) as db:
        bumped = get_or_build_manifest(db, work, work_id)
        assert bumped.cache_hit is False
        assert bumped.parser_version == "2.0.0"

    # CLI cw read-doc
    runner = CliRunner()
    res = runner.invoke(
        app, ["read-doc", work_id, "--vault", "work", "--heading", "Sec1", "--json"]
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert "Updated content" in data["content"]
