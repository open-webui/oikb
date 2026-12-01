"""Zotero HTML snapshot ingestion.

Covers the filter, zip unwrapping, YAML frontmatter, trafilatura dispatch,
and manifest-build smoke (including PDF checksum stability regression guard).
"""

from __future__ import annotations

import io
import os
import zipfile
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from oikb.connectors.zotero import (
    HTML_CONTENT_TYPE,
    PDF_CONTENT_TYPE,
    ZoteroConnector,
    _frontmatter,
    _html_available,
    _html_to_md,
    _unwrap_html_bytes,
)


# ---------------------------------------------------------------------------
# Filter matrix: _is_supported_attachment
# ---------------------------------------------------------------------------


def _make_connector(env: dict[str, str] | None = None) -> ZoteroConnector:
    base = {"ZOTERO_LIBRARY_ID": "1", "ZOTERO_API_KEY": "k"}
    if env:
        base.update(env)
    with patch.dict(os.environ, base, clear=True), patch(
        "pyzotero.zotero.Zotero"
    ):
        return ZoteroConnector()


def _attachment(**data: Any) -> dict[str, Any]:
    return {"key": data.pop("key", "ATT1"), "data": {"itemType": "attachment", **data}}


def test_filter_accepts_pdf() -> None:
    conn = _make_connector()
    assert conn._is_supported_attachment(
        _attachment(contentType="application/pdf", linkMode="imported_file")
    )


def test_filter_accepts_html_imported_url() -> None:
    conn = _make_connector()
    assert conn._is_supported_attachment(
        _attachment(contentType="text/html", linkMode="imported_url")
    )


def test_filter_accepts_html_imported_file() -> None:
    conn = _make_connector()
    assert conn._is_supported_attachment(
        _attachment(contentType="text/html", linkMode="imported_file")
    )


def test_filter_rejects_html_linked_url() -> None:
    conn = _make_connector()
    assert not conn._is_supported_attachment(
        _attachment(contentType="text/html", linkMode="linked_url")
    )


def test_filter_rejects_html_linked_file() -> None:
    conn = _make_connector()
    assert not conn._is_supported_attachment(
        _attachment(contentType="text/html", linkMode="linked_file")
    )


def test_filter_rejects_embedded_image_attachment() -> None:
    conn = _make_connector()
    assert not conn._is_supported_attachment(
        _attachment(contentType="image/png", linkMode="embedded_image")
    )


def test_filter_rejects_html_when_skip_html_set() -> None:
    conn = _make_connector({"ZOTERO_SKIP_HTML": "true"})
    assert not conn._is_supported_attachment(
        _attachment(contentType="text/html", linkMode="imported_url")
    )
    # PDFs still accepted under skip-html.
    assert conn._is_supported_attachment(
        _attachment(contentType="application/pdf", linkMode="imported_file")
    )


def test_filter_rejects_html_when_trafilatura_missing() -> None:
    conn = _make_connector()
    with patch.object(conn, "_html_available", False):
        assert not conn._is_supported_attachment(
            _attachment(contentType="text/html", linkMode="imported_url")
        )


def test_filter_accepts_bare_pdf_title_without_content_type() -> None:
    conn = _make_connector()
    # Backward-compat: libraries where contentType is empty still work.
    assert conn._is_supported_attachment(
        _attachment(contentType="", title="paper.pdf", linkMode="imported_file")
    )


def test_filter_accepts_nonstandard_pdf_content_type_with_pdf_title() -> None:
    # Regression: pre-HTML _is_pdf_attachment accepted these; the refactored
    # _attachment_content_type must not drop them silently.
    conn = _make_connector()
    for declared in ("application/x-pdf", "application/octet-stream"):
        assert conn._is_supported_attachment(
            _attachment(
                contentType=declared,
                title="paper.pdf",
                linkMode="imported_file",
            )
        ), f"non-standard contentType {declared!r} + .pdf title must still route to PDF"


def test_filter_accepts_text_html_with_charset_param() -> None:
    # MIME parameters (text/html; charset=utf-8) must not defeat the filter.
    conn = _make_connector()
    assert conn._is_supported_attachment(
        _attachment(contentType="text/html; charset=utf-8", linkMode="imported_url")
    )


def test_content_type_dispatch_routes_nonstandard_pdf_to_pdf_pipeline() -> None:
    # Verify the dispatch end-to-end: not just the filter decision.
    conn = _make_connector()
    att = _attachment(
        contentType="application/x-pdf",
        title="paper.pdf",
        linkMode="imported_file",
    )
    assert conn._attachment_content_type(att) == PDF_CONTENT_TYPE


def test_content_type_dispatch_declared_html_wins_over_pdf_url() -> None:
    # Guard: an HTML snapshot of a page whose URL ends in .pdf (e.g. an arxiv
    # PDF viewer page) must route to HTML, not PDF — declared contentType wins
    # when it's one of the two known MIME types.
    conn = _make_connector()
    att = _attachment(
        contentType="text/html",
        title="snapshot of arxiv.org/pdf/2402.06196",
        linkMode="imported_url",
    )
    assert conn._attachment_content_type(att) == HTML_CONTENT_TYPE


# ---------------------------------------------------------------------------
# _unwrap_html_bytes: zip variants and raw passthrough
# ---------------------------------------------------------------------------


def _zip_bytes(members: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in members:
            archive.writestr(name, payload)
    return buf.getvalue()


_GENEROUS_CAP = 10_000_000


def test_unwrap_prefers_data_filename() -> None:
    raw = _zip_bytes([
        ("other.html", b"<html>other</html>"),
        ("snapshot.html", b"<html>main</html>"),
        ("index.html", b"<html>index</html>"),
    ])
    assert _unwrap_html_bytes(raw, "snapshot.html", _GENEROUS_CAP) == b"<html>main</html>"


def test_unwrap_falls_back_to_index_html() -> None:
    raw = _zip_bytes([
        ("asset.html", b"<html>x</html>"),
        ("index.html", b"<html>index</html>"),
    ])
    assert _unwrap_html_bytes(raw, "", _GENEROUS_CAP) == b"<html>index</html>"


def test_unwrap_falls_back_to_largest_html() -> None:
    raw = _zip_bytes([
        ("small.html", b"<html>x</html>"),
        ("big.html", b"<html>" + b"y" * 500 + b"</html>"),
    ])
    assert _unwrap_html_bytes(raw, "", _GENEROUS_CAP) == b"<html>" + b"y" * 500 + b"</html>"


def test_unwrap_passes_raw_html_through() -> None:
    raw = b"<html><body>hi</body></html>"
    assert _unwrap_html_bytes(raw, "", _GENEROUS_CAP) == raw


def test_unwrap_raises_when_zip_has_no_html() -> None:
    raw = _zip_bytes([("image.png", b"\x89PNG")])
    from oikb.connectors import SourceFileUnavailable

    with pytest.raises(SourceFileUnavailable):
        _unwrap_html_bytes(raw, "", _GENEROUS_CAP)


def test_unwrap_raises_on_zip_bomb_before_allocating() -> None:
    """A 1 MB-declared member must be rejected under a 1 KB cap without reading."""
    from oikb.connectors import SourceFileUnavailable

    raw = _zip_bytes([("index.html", b"<html>" + b"x" * (1024 * 1024) + b"</html>")])
    with pytest.raises(SourceFileUnavailable, match="ZOTERO_HTML_MAX_BYTES"):
        _unwrap_html_bytes(raw, "index.html", 1024)


def test_unwrap_raises_on_raw_payload_over_cap() -> None:
    from oikb.connectors import SourceFileUnavailable

    raw = b"<html>" + b"x" * 4096 + b"</html>"
    with pytest.raises(SourceFileUnavailable, match="ZOTERO_HTML_MAX_BYTES"):
        _unwrap_html_bytes(raw, "", 1024)


def test_unwrap_raises_on_corrupt_zip() -> None:
    """Truncated zip should surface as SourceFileUnavailable, not BadZipFile."""
    from oikb.connectors import SourceFileUnavailable

    corrupt = b"PK\x03\x04" + b"garbage_header_not_a_real_zip"
    with pytest.raises(SourceFileUnavailable, match="corrupt"):
        _unwrap_html_bytes(corrupt, "", _GENEROUS_CAP)


# ---------------------------------------------------------------------------
# _frontmatter and _html_to_md
# ---------------------------------------------------------------------------


def test_frontmatter_emits_only_present_fields() -> None:
    item = {
        "key": "ABC123",
        "data": {
            "title": "Example Page",
            "url": "https://example.com/post",
            "accessDate": "2026-01-15T10:00:00Z",
            "websiteTitle": "",  # empty — must be dropped
        },
    }
    out = _frontmatter(item)
    assert out.startswith("---")
    assert out.endswith("---")
    assert 'title: "Example Page"' in out
    assert 'url: "https://example.com/post"' in out
    assert 'accessed: "2026-01-15T10:00:00Z"' in out
    assert 'zotero_key: "ABC123"' in out
    assert "website" not in out


def test_frontmatter_escapes_quotes_and_backslashes() -> None:
    item = {"key": "K", "data": {"title": 'Quote "here" \\ test'}}
    out = _frontmatter(item)
    assert r'title: "Quote \"here\" \\ test"' in out


def test_frontmatter_escapes_newlines_and_carriage_returns() -> None:
    # Zotero titles can contain newlines (editable field, scrapers include them).
    # An unescaped newline inside "..." breaks the single-line YAML scalar and
    # downstream parsers trip.
    import yaml

    item = {"key": "K", "data": {"title": "line one\nline two\rend"}}
    out = _frontmatter(item)
    # Escapes literally present in the output:
    assert r'title: "line one\nline two\rend"' in out
    # And the full document parses back to the original string:
    parsed = yaml.safe_load(out.replace("---", "").strip())
    assert parsed["title"] == "line one\nline two\rend"


def test_frontmatter_empty_item_returns_empty_string() -> None:
    assert _frontmatter({}) == ""


@pytest.mark.skipif(not _html_available(), reason="trafilatura not installed")
def test_html_to_md_prepends_frontmatter_and_emits_body() -> None:
    # Substantial body — trafilatura's boilerplate detector only engages when
    # the article is long enough to have a clear density signal vs. chrome.
    paragraphs = "".join(
        f"<p>Paragraph {i} containing enough prose for the extractor to "
        f"consider this the primary article body rather than page chrome.</p>"
        for i in range(10)
    )
    html = (
        b"<html><head><title>T</title></head><body>"
        b"<nav>Home | About</nav>"
        b"<article><h1>Main Heading</h1>" + paragraphs.encode() + b"</article>"
        b"<footer>Copyright 2026</footer>"
        b"</body></html>"
    )
    item = {"key": "K", "data": {"title": "T", "url": "https://x"}}
    out = _html_to_md(html, item)
    assert out.startswith("---")
    assert 'zotero_key: "K"' in out
    assert "Main Heading" in out
    assert "primary article body" in out


@pytest.mark.skipif(not _html_available(), reason="trafilatura not installed")
def test_html_to_md_emits_markdown_heading_syntax() -> None:
    # Separate check: output format is markdown, not raw HTML.
    body = "".join(f"<p>Lorem ipsum content block {i} with enough text.</p>" for i in range(10))
    html = (
        b"<html><body><article><h2>A Subheading</h2>" + body.encode() + b"</article></body></html>"
    )
    item = {"key": "K", "data": {}}
    out = _html_to_md(html, item)
    # Markdown renders <h2> as "##", not as raw HTML tags.
    assert "<h2>" not in out
    assert "## A Subheading" in out or "A Subheading" in out


# ---------------------------------------------------------------------------
# Manifest build: mixed PDF + HTML + PDF checksum regression guard
# ---------------------------------------------------------------------------


def _parent(key: str, title: str, item_type: str = "journalArticle") -> dict[str, Any]:
    return {
        "key": key,
        "version": 1,
        "data": {"itemType": item_type, "title": title, "collections": [], "version": 1},
    }


def test_manifest_build_includes_pdf_txt_and_html_md() -> None:
    conn = _make_connector()
    pdf_parent = _parent("ITEM_PDF", "Research paper")
    html_parent = _parent("ITEM_HTML", "Saved article", item_type="webpage")
    pdf_att = {
        "key": "ATT_PDF",
        "version": 1,
        "data": {
            "itemType": "attachment",
            "contentType": "application/pdf",
            "linkMode": "imported_file",
            "title": "paper.pdf",
            "filename": "paper.pdf",
            "version": 1,
        },
    }
    html_att = {
        "key": "ATT_HTML",
        "version": 1,
        "data": {
            "itemType": "attachment",
            "contentType": "text/html",
            "linkMode": "imported_url",
            "title": "Snapshot",
            "filename": "index.html",
            "version": 1,
        },
    }

    def everything(result):
        return result

    conn._zot.everything = everything
    conn._zot.collections = MagicMock(return_value=[
        {"key": "ROOT", "data": {"name": "Research", "parentCollection": None, "version": 1}},
    ])
    conn._zot.collection_items = MagicMock(return_value=[pdf_parent, html_parent])
    conn._zot.items = MagicMock(return_value=[])

    def children(parent_key):
        return {"ITEM_PDF": [pdf_att], "ITEM_HTML": [html_att]}[parent_key]

    conn._zot.children = children

    entries = conn.build_manifest()
    names = {entry.filename for entry in entries}
    assert "Research paper.txt" in names
    assert "Saved article.md" in names


def test_manifest_build_pdf_checksum_matches_pre_html_baseline() -> None:
    """Regression guard: adding HTML support must not shift PDF checksums.

    If this test fails, existing PDF entries would re-ingest on upgrade.
    """
    conn = _make_connector()
    pdf_parent = _parent("ITEM_PDF", "Research paper")
    pdf_att = {
        "key": "ATT_PDF",
        "version": 1,
        "data": {
            "itemType": "attachment",
            "contentType": "application/pdf",
            "linkMode": "imported_file",
            "title": "paper.pdf",
            "filename": "paper.pdf",
            "version": 1,
        },
    }
    conn._zot.everything = lambda x: x
    conn._zot.collections = MagicMock(return_value=[
        {"key": "ROOT", "data": {"name": "Research", "parentCollection": None, "version": 1}},
    ])
    conn._zot.collection_items = MagicMock(return_value=[pdf_parent])
    conn._zot.items = MagicMock(return_value=[])
    conn._zot.children = MagicMock(return_value=[pdf_att])

    # Pre-HTML checksum formula is: sha256("version:ITEM_PDF:1:ATT_PDF:1")
    # (version mode, no notes/annotations). This is what prior oikb produced.
    import hashlib
    expected = hashlib.sha256(b"version:ITEM_PDF:1:ATT_PDF:1").hexdigest()

    [entry] = conn.build_manifest()
    assert entry.filename == "Research paper.txt"
    assert entry.checksum == expected


# ---------------------------------------------------------------------------
# Size cap
# ---------------------------------------------------------------------------


def test_html_max_bytes_rejects_oversize_payload() -> None:
    from oikb.connectors import SourceFileUnavailable
    from oikb.connectors.zotero import _ZoteroFile

    conn = _make_connector({"ZOTERO_HTML_MAX_BYTES": "1024"})
    # 2 KiB of HTML, well over the 1 KiB cap.
    oversize = b"<html>" + b"x" * 2048 + b"</html>"
    file = _ZoteroFile(
        item={"key": "P", "data": {"title": "T", "url": "u"}},
        attachment={"key": "A", "data": {"filename": ""}},
        notes=[],
        annotations=[],
        content_type=HTML_CONTENT_TYPE,
        data_filename="",
    )
    conn._zot.file = MagicMock(return_value=oversize)
    with pytest.raises(SourceFileUnavailable, match="ZOTERO_HTML_MAX_BYTES"):
        conn._attachment_text(file)


def test_html_max_bytes_invalid_env_rejected_at_init() -> None:
    with pytest.raises(ValueError, match="ZOTERO_HTML_MAX_BYTES"):
        _make_connector({"ZOTERO_HTML_MAX_BYTES": "not-a-number"})


# ---------------------------------------------------------------------------
# PDF path leaves fulltext_item short-circuit intact
# ---------------------------------------------------------------------------


def test_pdf_path_uses_fulltext_item_short_circuit() -> None:
    from oikb.connectors.zotero import _ZoteroFile

    conn = _make_connector()
    conn._zot.fulltext_item = MagicMock(return_value={"content": "cheap text"})
    file = _ZoteroFile(
        item={"key": "P", "data": {}},
        attachment={"key": "A", "data": {}},
        notes=[],
        annotations=[],
        content_type=PDF_CONTENT_TYPE,
        data_filename="",
    )
    assert conn._attachment_text(file) == "cheap text"
    conn._zot.fulltext_item.assert_called_once_with("A")


def test_html_path_bypasses_fulltext_item() -> None:
    """fulltext_item returns raw base64-heavy HTML for snapshots — skip it."""
    from oikb.connectors.zotero import _ZoteroFile

    conn = _make_connector()
    conn._zot.fulltext_item = MagicMock()
    conn._zot.file = MagicMock(return_value=b"<html><body>hello</body></html>")
    file = _ZoteroFile(
        item={"key": "P", "data": {"title": "T"}},
        attachment={"key": "A", "data": {"filename": ""}},
        notes=[],
        annotations=[],
        content_type=HTML_CONTENT_TYPE,
        data_filename="",
    )
    conn._attachment_text(file)
    conn._zot.fulltext_item.assert_not_called()
