from __future__ import annotations

import hashlib
import io
import os
import sys
import types
import zipfile
from typing import Any

import httpx
import pytest
import respx

from oikb.connectors import SourceFileUnavailable, SourceFileUnreadable
from oikb.connectors.zotero import ZoteroConnector, _snapshot_html

DOCLING = "http://docling:5001"
CONVERT = f"{DOCLING}/v1/convert/file"
PAGE = b"<html><body><h1>Saved page</h1><p>Body text</p></body></html>"


class _Zot:
    """The parts of pyzotero the connector calls."""

    def __init__(self, items: list[dict[str, Any]], children: dict[str, list[dict[str, Any]]]) -> None:
        self._items = items
        self._children = children
        self.files: dict[str, bytes] = {}
        self.fulltext_calls: list[str] = []

    def everything(self, result: Any) -> Any:
        return result

    def collections(self) -> list[dict[str, Any]]:
        return [{"key": "C1", "data": {"name": "Papers"}}]

    def collection_items(self, key: str) -> list[dict[str, Any]]:
        return self._items

    def items(self) -> list[dict[str, Any]]:
        return []

    def children(self, key: str) -> list[dict[str, Any]]:
        return self._children.get(key, [])

    def fulltext_item(self, key: str) -> dict[str, str]:
        self.fulltext_calls.append(key)
        return {"content": f"indexed text of {key}"}

    def file(self, key: str) -> bytes:
        return self.files[key]


def _item(key: str, title: str) -> dict[str, Any]:
    return {"key": key, "version": 1, "data": {"itemType": "journalArticle", "title": title}}


def _pdf(key: str) -> dict[str, Any]:
    return {"key": key, "version": 2, "data": {"itemType": "attachment", "contentType": "application/pdf"}}


def _snapshot(key: str, **data: Any) -> dict[str, Any]:
    data = {"contentType": "text/html", "linkMode": "imported_url", **data}
    return {"key": key, "version": 3, "data": {"itemType": "attachment", **data}}


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _version_checksum(*items: dict[str, Any]) -> str:
    """The checksum oikb has always given a file in version mode."""
    raw = ":".join(["version", *[f"{item['key']}:{item['version']}" for item in items]])
    return hashlib.sha256(raw.encode()).hexdigest()


@pytest.fixture
def connect(monkeypatch: pytest.MonkeyPatch):
    """Build a connector over a fake library. pyzotero itself is not needed."""
    for name in [name for name in os.environ if name.startswith("ZOTERO_")]:
        monkeypatch.delenv(name)

    def _connect(zot: _Zot, **env: str) -> ZoteroConnector:
        module = types.ModuleType("pyzotero")
        module.zotero = types.SimpleNamespace(Zotero=lambda *args: zot)
        monkeypatch.setitem(sys.modules, "pyzotero", module)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return ZoteroConnector(hierarchy="Papers", library_id="1", api_key="key")

    return _connect


def _library() -> _Zot:
    """Two items with the same title: one has only a snapshot, the next a PDF and a snapshot."""
    first, second = _item("I1", "Report"), _item("I2", "Report")
    return _Zot(
        [first, second],
        {"I1": [_snapshot("H1")], "I2": [_pdf("P2"), _snapshot("H2")]},
    )


# ── Existing files keep their name and checksum ────────────────


def test_default_manifest_is_unchanged(connect) -> None:
    manifest = connect(_library()).build_manifest()

    assert [(entry.path, entry.filename, entry.checksum) for entry in manifest] == [
        ("", "Report.txt", _version_checksum(_item("I2", "Report"), _pdf("P2"))),
    ]


def test_snapshots_never_rename_or_rechecksum_pdfs(connect) -> None:
    before = connect(_library()).build_manifest()
    after = connect(_library(), ZOTERO_INCLUDE_HTML="true").build_manifest()

    assert before[0] in after
    assert [entry.filename for entry in after] == ["Report.txt", "Report_2.txt", "Report_3.txt"]


def test_docling_keeps_names_and_checksums(connect) -> None:
    before = connect(_library()).build_manifest()

    assert connect(_library(), ZOTERO_DOCLING_URL=DOCLING).build_manifest() == before


def test_markdown_remembers_the_txt_name_of_existing_files(connect) -> None:
    before = connect(_library()).build_manifest()
    after = connect(_library(), ZOTERO_DOCLING_URL=DOCLING, ZOTERO_OUTPUT_FORMAT="md").build_manifest()

    assert [(entry.filename, entry.previous_filename, entry.checksum) for entry in after] == [
        ("Report.md", "Report.txt", before[0].checksum),
    ]
    assert before[0].previous_filename is None


# ── HTML snapshots ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("attachment", "expected"),
    [
        (_snapshot("H"), True),
        (_snapshot("H", contentType="text/html; charset=utf-8"), True),
        (_snapshot("H", contentType="", filename="page.HTML"), True),
        (_snapshot("H", contentType="", title="page.htm"), True),
        (_snapshot("H", linkMode="imported_file"), True),
        (_snapshot("H", linkMode="linked_url"), False),
        (_snapshot("H", linkMode="linked_file"), False),
        (_snapshot("H", contentType="image/png"), False),
        (_pdf("P"), False),
    ],
)
def test_html_attachment_detection(attachment: dict[str, Any], expected: bool) -> None:
    assert ZoteroConnector._is_html_attachment(attachment) is expected


def test_snapshot_text_is_read_from_the_file_not_from_zotero_fulltext(connect) -> None:
    zot = _library()
    zot.files["H1"] = _zip({"assets/logo.html": b"<p>x</p>", "site/page.html": PAGE})
    connector = connect(zot, ZOTERO_INCLUDE_HTML="true")
    connector.build_manifest()

    text = connector.read_file("", "Report_2.txt").decode()

    assert "Saved page" in text and "Body text" in text
    assert zot.fulltext_calls == []


def test_snapshot_is_decoded_with_its_declared_charset(connect) -> None:
    zot = _library()
    zot.files["H1"] = '<html><head><meta charset="iso-8859-1"></head><body>Größe</body></html>'.encode("latin-1")
    connector = connect(zot, ZOTERO_INCLUDE_HTML="true")
    connector.build_manifest()

    assert "Größe" in connector.read_file("", "Report_2.txt").decode()


def test_snapshot_html_picks_the_attachment_file_at_any_depth() -> None:
    archive = _zip({"big.html": b"<p>" + b"x" * 500 + b"</p>", "a/b/page.html": PAGE})

    assert _snapshot_html(archive, "page.html") == PAGE
    assert _snapshot_html(archive, "missing.html").startswith(b"<p>x")
    assert _snapshot_html(PAGE, "page.html") == PAGE


def _encrypted(archive: bytes) -> bytes:
    """Set the 'encrypted' flag in the local and central headers of a one-file zip."""
    data = bytearray(archive)
    data[6] |= 1
    data[data.index(b"PK\x01\x02") + 8] |= 1
    return bytes(data)


@pytest.mark.parametrize(
    "archive",
    [
        b"PK\x03\x04 not a zip",
        _zip({"image.png": b"png"}),
        _encrypted(_zip({"page.html": PAGE})),
    ],
    ids=["corrupt", "no-html", "encrypted"],
)
def test_unreadable_snapshot_archive_fails_only_that_file(archive: bytes) -> None:
    with pytest.raises(SourceFileUnreadable):
        _snapshot_html(archive, "page.html")


def test_snapshot_without_text_is_not_uploaded_as_notes_only(connect) -> None:
    zot = _library()
    zot._children["I1"].append({"key": "N1", "version": 1, "data": {"itemType": "note", "note": "my note"}})
    zot.files["H1"] = b"<html><body><img src='chart.png'></body></html>"
    connector = connect(zot, ZOTERO_INCLUDE_HTML="true", ZOTERO_INCLUDE_NOTES="true")
    connector.build_manifest()

    with pytest.raises(SourceFileUnreadable, match="No text found"):
        connector.read_file("", "Report_2.txt")


# ── Docling ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("env", "match"),
    [
        ({"ZOTERO_DOCLING_URL": "docling:5001"}, "ZOTERO_DOCLING_URL must be"),
        ({"ZOTERO_DOCLING_URL": "ftp://user:hunter2@docling"}, "ZOTERO_DOCLING_URL must be"),
        ({"ZOTERO_DOCLING_URL": "http://[bad"}, "ZOTERO_DOCLING_URL must be"),
        ({"ZOTERO_DOCLING_URL": "http://user:hunter2@docling:5001"}, "ZOTERO_DOCLING_URL must be"),
        ({"ZOTERO_DOCLING_URL": "http://docling:5001?key=hunter2"}, "ZOTERO_DOCLING_URL must be"),
        ({"ZOTERO_DOCLING_URL": DOCLING, "ZOTERO_DOCLING_PARAMS": '{"token": "hunter2"'}, "must be a JSON object"),
        ({"ZOTERO_DOCLING_URL": DOCLING, "ZOTERO_DOCLING_PARAMS": '["hunter2"]'}, "must be a JSON object"),
        ({"ZOTERO_DOCLING_URL": DOCLING, "ZOTERO_DOCLING_TIMEOUT": "0"}, "positive number"),
        ({"ZOTERO_DOCLING_URL": DOCLING, "ZOTERO_DOCLING_TIMEOUT": "-5"}, "positive number"),
        ({"ZOTERO_DOCLING_URL": DOCLING, "ZOTERO_DOCLING_TIMEOUT": "soon"}, "positive number"),
        ({"ZOTERO_DOCLING_URL": DOCLING, "ZOTERO_DOCLING_TIMEOUT": "inf"}, "positive number"),
        ({"ZOTERO_DOCLING_URL": DOCLING, "ZOTERO_CHECKSUM": "content"}, "ZOTERO_CHECKSUM=content"),
        ({"ZOTERO_OUTPUT_FORMAT": "html"}, "ZOTERO_OUTPUT_FORMAT must be"),
        ({"ZOTERO_OUTPUT_FORMAT": "md"}, "requires ZOTERO_DOCLING_URL"),
    ],
)
def test_invalid_settings_fail_at_startup_without_echoing_values(connect, env: dict[str, str], match: str) -> None:
    with pytest.raises(ValueError, match=match) as error:
        connect(_library(), **env)

    assert "hunter2" not in str(error.value)


def test_open_webui_docling_names_do_not_turn_docling_on(connect, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCLING_SERVER_URL", DOCLING)
    monkeypatch.setenv("DOCLING_PARAMS", "{}")

    assert connect(_library()).docling_url == ""


@respx.mock
def test_docling_is_not_contacted_until_a_file_is_read(connect) -> None:
    route = respx.route(host="docling").mock(return_value=httpx.Response(503))

    connect(_library(), ZOTERO_DOCLING_URL=DOCLING, ZOTERO_INCLUDE_HTML="true").build_manifest()

    assert not route.called


@respx.mock
@pytest.mark.parametrize(
    ("output_format", "to_formats", "expected"),
    [("txt", b"text", "plain text"), ("md", b"md", "# Markdown")],
)
def test_docling_converts_pdfs_in_the_chosen_format(connect, output_format: str, to_formats: bytes, expected: str) -> None:
    route = respx.post(CONVERT).mock(
        return_value=httpx.Response(
            200,
            json={"status": "success", "document": {"md_content": "# Markdown", "text_content": "plain text"}},
        )
    )
    zot = _library()
    zot.files["P2"] = b"%PDF-1.7"
    connector = connect(
        zot,
        ZOTERO_DOCLING_URL=f"{DOCLING}/",
        ZOTERO_DOCLING_PARAMS=(
            '{"do_ocr": true, "ocr_lang": ["en", "de"], "images_scale": 2.0,'
            ' "picture_description_custom_config": {"url": "http://llm"}, "to_formats": "json",'
            ' "pdf_backend": null}'
        ),
        ZOTERO_OUTPUT_FORMAT=output_format,
    )
    manifest = connector.build_manifest()

    assert connector.read_file("", manifest[0].filename).decode() == expected
    assert zot.fulltext_calls == []
    body = route.calls.last.request.content
    for field, value in [
        (b"do_ocr", b"true"),
        (b"ocr_lang", b"en"),
        (b"ocr_lang", b"de"),
        (b"images_scale", b"2.0"),
        (b"picture_description_custom_config", b'{"url": "http://llm"}'),
        (b"to_formats", to_formats),
    ]:
        assert b'name="' + field + b'"\r\n\r\n' + value + b"\r\n" in body
    assert body.count(b'name="to_formats"') == 1
    assert b"pdf_backend" not in body
    assert b'filename="P2.pdf"' in body and b"%PDF-1.7" in body


@respx.mock
def test_docling_also_converts_snapshots(connect) -> None:
    route = respx.post(CONVERT).mock(
        return_value=httpx.Response(200, json={"document": {"text_content": "page text"}})
    )
    zot = _library()
    zot.files["H1"] = _zip({"page.html": PAGE})
    connector = connect(zot, ZOTERO_DOCLING_URL=DOCLING, ZOTERO_INCLUDE_HTML="true")
    connector.build_manifest()

    assert connector.read_file("", "Report_2.txt") == b"page text"
    assert b'filename="H1.html"' in route.calls.last.request.content
    assert PAGE in route.calls.last.request.content


@respx.mock
@pytest.mark.parametrize(
    "response",
    [
        httpx.ConnectError("connection refused"),
        httpx.ReadTimeout("timed out"),
        httpx.Response(504, json={"detail": "Conversion is taking too long."}),
        httpx.Response(401),
        httpx.Response(200, text="not json"),
    ],
    ids=["down", "timeout", "504", "401", "bad-body"],
)
def test_docling_outage_is_retried_next_sync_and_hides_the_url(connect, response: Any) -> None:
    respx.post(CONVERT).mock(
        side_effect=response if isinstance(response, Exception) else None,
        return_value=None if isinstance(response, Exception) else response,
    )
    zot = _library()
    zot.files["P2"] = b"%PDF-1.7"
    connector = connect(zot, ZOTERO_DOCLING_URL=DOCLING)
    connector.build_manifest()

    with pytest.raises(SourceFileUnavailable) as error:
        connector.read_file("", "Report.txt")

    assert not isinstance(error.value, SourceFileUnreadable)
    assert "docling:5001" not in str(error.value)


@respx.mock
def test_file_docling_cannot_convert_is_reported_as_unreadable(connect) -> None:
    respx.post(CONVERT).mock(
        return_value=httpx.Response(200, json={"status": "failure", "document": {"text_content": ""}})
    )
    zot = _library()
    zot.files["P2"] = b"%PDF-1.7"
    connector = connect(zot, ZOTERO_DOCLING_URL=DOCLING)
    connector.build_manifest()

    with pytest.raises(SourceFileUnreadable, match="status: failure"):
        connector.read_file("", "Report.txt")


@respx.mock
def test_snapshot_falls_back_to_webdav(connect) -> None:
    respx.get("https://dav.example/zotero/H1.zip").mock(
        return_value=httpx.Response(200, content=_zip({"page.html": PAGE}))
    )
    connector = connect(_library(), ZOTERO_INCLUDE_HTML="true", ZOTERO_WEBDAV_URL="https://dav.example/zotero")
    connector._zot.file = lambda key: (_ for _ in ()).throw(RuntimeError("404 Not Found"))
    connector.build_manifest()

    assert b"Body text" in connector.read_file("", "Report_2.txt")
