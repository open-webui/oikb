from __future__ import annotations

import httpx
import pytest
import respx

from oikb.cli import _resolve_connector
from oikb.connectors import SourceFileUnavailable
from oikb.connectors.craft import CraftConnector, _to_markdown, parse_craft_source

API = "https://connect.craft.do/links/test-link/api/v1"

FOLDERS = {
    "items": [
        {"id": "unsorted", "name": "Unsorted", "documentCount": 1, "folders": []},
        {"id": "daily_notes", "name": "Daily Notes", "documentCount": 0, "folders": []},
        {"id": "trash", "name": "Trash", "documentCount": 1, "folders": []},
        {"id": "templates", "name": "Templates", "documentCount": 1, "folders": []},
        {"id": "f-empty", "name": "Empty", "documentCount": 0, "folders": []},
        {
            "id": "f-home",
            "name": "Home",
            "documentCount": 1,
            "folders": [{"id": "f-garden", "name": "Garden/Yard", "documentCount": 1, "folders": []}],
        },
    ]
}


def _doc(doc_id: str, title: str, modified: str = "2026-11-01T10:00:00Z") -> dict:
    return {
        "id": doc_id,
        "title": title,
        "lastModifiedAt": modified,
        "createdAt": "2026-10-01T10:00:00Z",
        "clickableLink": f"craftdocs://open?blockId={doc_id}",
    }


INBOX = _doc("aaaaaaaa-0000", "Inbox")
HOUSE = _doc("bbbbbbbb-0000", "House")
TOMATOES = _doc("cccccccc-0000", "Tomatoes")


def _mock_space(router: respx.MockRouter, tomatoes: dict = TOMATOES) -> None:
    router.get(f"{API}/folders").respond(json=FOLDERS)
    router.get(f"{API}/documents", params={"location": "unsorted"}).respond(json={"items": [INBOX]})
    # A folderId query includes subfolders, so Tomatoes is listed under Home too.
    router.get(f"{API}/documents", params={"folderId": "f-home"}).respond(json={"items": [HOUSE, tomatoes]})
    router.get(f"{API}/documents", params={"folderId": "f-garden"}).respond(json={"items": [tomatoes]})


@pytest.fixture(autouse=True)
def _craft_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRAFT_API_URL", API)
    monkeypatch.setenv("CRAFT_API_KEY", "secret")
    monkeypatch.setattr("oikb.connectors.craft.time.sleep", lambda _s: None)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("craft:", {"folder": None, "location": None}),
        ("craft:?folder=Recipes", {"folder": "Recipes", "location": None}),
        ("craft:?location=daily_notes", {"folder": None, "location": "daily_notes"}),
    ],
)
def test_parse_source(source: str, expected: dict) -> None:
    assert parse_craft_source(source) == expected


@pytest.mark.parametrize(
    "source",
    [
        "craft:something",
        "craft:?space=1",
        "craft:?location=trash",
        "craft:?folder=a&location=unsorted",
    ],
)
def test_parse_source_rejects_invalid(source: str) -> None:
    with pytest.raises(ValueError):
        parse_craft_source(source)


def test_missing_url_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CRAFT_API_URL")
    with pytest.raises(ValueError, match="CRAFT_API_URL"):
        CraftConnector()


@respx.mock(assert_all_called=False)
def test_manifest_uses_folder_paths_and_skips_trash(respx_mock: respx.MockRouter) -> None:
    _mock_space(respx_mock)

    manifest = _resolve_connector("craft:").build_manifest()

    assert [e.display_path for e in manifest] == [
        "Home/Garden_Yard/Tomatoes_cccccccc.md",
        "Home/House_bbbbbbbb.md",
        "Inbox_aaaaaaaa.md",
    ]
    assert manifest[1].source_url == "craftdocs://open?blockId=bbbbbbbb-0000"
    assert manifest[1].last_edited == "2026-11-01T10:00:00Z"
    requested = {str(c.request.url.params) for c in respx_mock.calls}
    assert not any("trash" in p or "templates" in p or "f-empty" in p or "daily_notes" in p for p in requested)
    assert all(c.request.headers["Authorization"] == "Bearer secret" for c in respx_mock.calls)


@respx.mock(assert_all_called=False)
def test_checksum_changes_only_with_last_modified(respx_mock: respx.MockRouter) -> None:
    _mock_space(respx_mock)
    first = {e.filename: e.checksum for e in _resolve_connector("craft:").build_manifest()}
    again = {e.filename: e.checksum for e in _resolve_connector("craft:").build_manifest()}
    assert first == again

    respx_mock.reset()
    _mock_space(respx_mock, tomatoes=_doc("cccccccc-0000", "Tomatoes", "2026-12-01T10:00:00Z"))
    edited = {e.filename: e.checksum for e in _resolve_connector("craft:").build_manifest()}
    changed = {name for name in first if first[name] != edited[name]}
    assert changed == {"Tomatoes_cccccccc.md"}


@respx.mock(assert_all_called=False)
def test_folder_option_limits_scope_and_paths_are_relative(respx_mock: respx.MockRouter) -> None:
    _mock_space(respx_mock)

    manifest = _resolve_connector("craft:?folder=Home").build_manifest()

    assert [e.display_path for e in manifest] == ["Garden_Yard/Tomatoes_cccccccc.md", "House_bbbbbbbb.md"]


@respx.mock(assert_all_called=False)
def test_unknown_folder_raises(respx_mock: respx.MockRouter) -> None:
    _mock_space(respx_mock)
    with pytest.raises(ValueError, match="not found"):
        _resolve_connector("craft:?folder=Nope").build_manifest()


@respx.mock
def test_location_option_lists_only_that_location() -> None:
    respx.get(f"{API}/documents", params={"location": "daily_notes"}).respond(
        json={"items": [_doc("dddddddd-0000", "2026.12.01")]}
    )

    manifest = _resolve_connector("craft:?location=daily_notes").build_manifest()

    assert [e.display_path for e in manifest] == ["2026.12.01_dddddddd.md"]


@respx.mock(assert_all_called=False)
def test_read_file_returns_markdown(respx_mock: respx.MockRouter) -> None:
    _mock_space(respx_mock)
    route = respx_mock.get(f"{API}/blocks", params={"id": "bbbbbbbb-0000"}).respond(
        text='<page id="bbbbbbbb-0000">\n<pageTitle>House</pageTitle>\n<content>\nRoof needs work.\n</content>\n</page>\n',
        headers={"Content-Type": "text/markdown"},
    )
    connector = _resolve_connector("craft:")
    connector.build_manifest()

    content = connector.read_file("Home", "House_bbbbbbbb.md")

    assert content == b"# House\n\nRoof needs work."
    assert route.calls[0].request.headers["Accept"] == "text/markdown"


@respx.mock(assert_all_called=False)
def test_read_file_empty_raises(respx_mock: respx.MockRouter) -> None:
    _mock_space(respx_mock)
    respx_mock.get(f"{API}/blocks").respond(text='<page id="x">\n<content>\n</content>\n</page>\n')
    connector = _resolve_connector("craft:")
    connector.build_manifest()

    with pytest.raises(SourceFileUnavailable):
        connector.read_file("", "Inbox_aaaaaaaa.md")


def test_read_file_unknown_raises() -> None:
    with pytest.raises(FileNotFoundError):
        CraftConnector().read_file("", "missing.md")


@respx.mock
def test_retries_after_rate_limit() -> None:
    route = respx.get(f"{API}/documents").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(200, json={"items": [INBOX]}),
        ]
    )

    manifest = _resolve_connector("craft:?location=unsorted").build_manifest()

    assert route.call_count == 2
    assert [e.filename for e in manifest] == ["Inbox_aaaaaaaa.md"]


@respx.mock
def test_gives_up_after_repeated_rate_limits() -> None:
    respx.get(f"{API}/documents").respond(429)
    with pytest.raises(httpx.HTTPStatusError):
        _resolve_connector("craft:?location=unsorted").build_manifest()


def test_nested_pages_get_deeper_headings() -> None:
    text = (
        '<page id="1">\n<pageTitle>Parent</pageTitle>\n<content>\nIntro\n'
        '<page id="2">\n<pageTitle>Child</pageTitle>\n<content>\nBody\n</content>\n</page>\n'
        "</content>\n</page>\n"
    )
    assert _to_markdown(text) == "# Parent\n\nIntro\n## Child\n\nBody"
