from __future__ import annotations

import httpx
import pytest
import respx

from oikb.cli import _resolve_connector
from oikb.connectors import SourceFileUnavailable
from oikb.connectors import craft
from oikb.connectors.craft import CraftAPIError, CraftConnector, _to_markdown, parse_craft_source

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


def _doc(doc_id: str, title: str, modified: str | None = "2026-11-01T10:00:00Z") -> dict:
    doc = {
        "id": doc_id,
        "title": title,
        "createdAt": "2026-10-01T10:00:00Z",
        "clickableLink": f"craftdocs://open?blockId={doc_id}",
    }
    if modified:
        doc["lastModifiedAt"] = modified
    return doc


INBOX = _doc("aaaaaaaa-0000", "Inbox")
HOUSE = _doc("bbbbbbbb-0000", "House")
TOMATOES = _doc("cccccccc-0000", "Tomatoes")


def _mock_space(router: respx.MockRouter, tomatoes: dict = TOMATOES, folders: dict = FOLDERS) -> None:
    router.get(f"{API}/folders").respond(json=folders)
    router.get(f"{API}/documents", params={"location": "unsorted"}).respond(json={"items": [INBOX]})
    # A folderId query lists only that folder's own documents.
    router.get(f"{API}/documents", params={"folderId": "f-home"}).respond(json={"items": [HOUSE]})
    router.get(f"{API}/documents", params={"folderId": "f-garden"}).respond(json={"items": [tomatoes]})


@pytest.fixture(autouse=True)
def _craft_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRAFT_API_URL", API)
    monkeypatch.setenv("CRAFT_API_KEY", "secret")
    monkeypatch.setattr(craft, "MIN_INTERVAL", 0.0)


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    calls: list[float] = []
    monkeypatch.setattr(craft.time, "sleep", calls.append)
    return calls


# --- source parsing -----------------------------------------------------------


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
        "craft:?folder=",
        "craft:?location=",
    ],
)
def test_parse_source_rejects_invalid(source: str) -> None:
    with pytest.raises(ValueError):
        parse_craft_source(source)


# --- configuration and auth ----------------------------------------------------


def test_missing_url_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CRAFT_API_URL")
    with pytest.raises(ValueError, match="CRAFT_API_URL"):
        CraftConnector()


@respx.mock
def test_auth_block_overrides_env() -> None:
    other = "https://connect.craft.do/links/other/api/v1"
    route = respx.get(f"{other}/documents").respond(json={"items": [INBOX]})

    _resolve_connector("craft:?location=unsorted", auth={"api_url": other, "api_key": "k2"}).build_manifest()

    assert route.calls[0].request.headers["Authorization"] == "Bearer k2"


def test_unknown_auth_key_raises() -> None:
    with pytest.raises(TypeError):
        _resolve_connector("craft:", auth={"url": API})


@respx.mock
def test_public_connection_sends_no_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CRAFT_API_KEY")
    route = respx.get(f"{API}/documents").respond(json={"items": []})

    _resolve_connector("craft:?location=unsorted").build_manifest()

    assert "Authorization" not in route.calls[0].request.headers


@respx.mock
def test_url_without_scheme_is_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRAFT_API_URL", API.removeprefix("https://") + "/")
    route = respx.get(f"{API}/documents").respond(json={"items": []})

    _resolve_connector("craft:?location=unsorted").build_manifest()

    assert route.called


# --- manifest -------------------------------------------------------------------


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
    requested = [dict(c.request.url.params) for c in respx_mock.calls]
    assert {"location": "unsorted", "fetchMetadata": "true"} in requested
    for params in requested:
        assert params.get("location") not in ("trash", "templates", "daily_notes")
        assert params.get("folderId") != "f-empty"
    assert all(c.request.headers["Authorization"] == "Bearer secret" for c in respx_mock.calls)


@respx.mock(assert_all_called=False)
def test_document_listed_twice_keeps_deepest_path(respx_mock: respx.MockRouter) -> None:
    _mock_space(respx_mock)
    respx_mock.get(f"{API}/documents", params={"folderId": "f-home"}).respond(json={"items": [HOUSE, TOMATOES]})

    paths = [e.display_path for e in _resolve_connector("craft:").build_manifest()]

    assert "Home/Garden_Yard/Tomatoes_cccccccc.md" in paths
    assert "Home/Tomatoes_cccccccc.md" not in paths


@respx.mock(assert_all_called=False)
def test_daily_notes_go_under_daily_notes_folder(respx_mock: respx.MockRouter) -> None:
    folders = {"items": [{"id": "daily_notes", "name": "Daily Notes", "documentCount": 1, "folders": []}]}
    respx_mock.get(f"{API}/folders").respond(json=folders)
    respx_mock.get(f"{API}/documents", params={"location": "unsorted"}).respond(json={"items": []})
    respx_mock.get(f"{API}/documents", params={"location": "daily_notes"}).respond(
        json={"items": [_doc("dddddddd-0000", "2026.12.01")]}
    )

    manifest = _resolve_connector("craft:").build_manifest()

    assert [e.display_path for e in manifest] == ["Daily Notes/2026.12.01_dddddddd.md"]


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


@respx.mock
def test_checksum_falls_back_to_created_at() -> None:
    route = respx.get(f"{API}/documents")
    route.respond(json={"items": [_doc("aaaaaaaa-0000", "Inbox", modified=None)]})
    first = _resolve_connector("craft:?location=unsorted").build_manifest()[0]

    recreated = _doc("aaaaaaaa-0000", "Inbox", modified=None) | {"createdAt": "2026-12-02T10:00:00Z"}
    route.respond(json={"items": [recreated]})
    second = _resolve_connector("craft:?location=unsorted").build_manifest()[0]

    assert first.last_edited == "2026-10-01T10:00:00Z"
    assert first.checksum != second.checksum


@respx.mock
def test_long_titles_are_sanitized_then_truncated() -> None:
    title = "a/b" + "x" * 60
    respx.get(f"{API}/documents").respond(json={"items": [_doc("eeeeeeee-0000", title)]})

    [entry] = _resolve_connector("craft:?location=unsorted").build_manifest()

    assert entry.filename == f"a_b{'x' * 47}_eeeeeeee.md"


@respx.mock
def test_colliding_filenames_raise() -> None:
    docs = [_doc("ffffffff-0001", "Same"), _doc("ffffffff-0002", "Same")]
    respx.get(f"{API}/documents").respond(json={"items": docs})

    with pytest.raises(ValueError, match="same file"):
        _resolve_connector("craft:?location=unsorted").build_manifest()


# --- folder and location options -------------------------------------------------


@respx.mock(assert_all_called=False)
def test_folder_option_limits_scope_and_paths_are_relative(respx_mock: respx.MockRouter) -> None:
    _mock_space(respx_mock)

    manifest = _resolve_connector("craft:?folder=Home").build_manifest()

    assert [e.display_path for e in manifest] == ["Garden_Yard/Tomatoes_cccccccc.md", "House_bbbbbbbb.md"]


@respx.mock(assert_all_called=False)
def test_folder_option_by_nested_id(respx_mock: respx.MockRouter) -> None:
    _mock_space(respx_mock)

    manifest = _resolve_connector("craft:?folder=f-garden").build_manifest()

    assert [e.display_path for e in manifest] == ["Tomatoes_cccccccc.md"]
    assert not any(c.request.url.params.get("folderId") == "f-home" for c in respx_mock.calls)


@respx.mock(assert_all_called=False)
def test_unknown_folder_raises(respx_mock: respx.MockRouter) -> None:
    _mock_space(respx_mock)
    with pytest.raises(ValueError, match="not found"):
        _resolve_connector("craft:?folder=Nope").build_manifest()


@respx.mock(assert_all_called=False)
def test_ambiguous_nested_folder_name_raises(respx_mock: respx.MockRouter) -> None:
    notes = {"name": "Notes", "documentCount": 1, "folders": []}
    folders = {
        "items": [
            {"id": "f-a", "name": "A", "documentCount": 0, "folders": [{"id": "f-a-notes", **notes}]},
            {"id": "f-b", "name": "B", "documentCount": 0, "folders": [{"id": "f-b-notes", **notes}]},
        ]
    }
    _mock_space(respx_mock, folders=folders)

    with pytest.raises(ValueError, match="ambiguous"):
        _resolve_connector("craft:?folder=Notes").build_manifest()


@respx.mock
def test_location_option_lists_only_that_location() -> None:
    respx.get(f"{API}/documents", params={"location": "daily_notes"}).respond(
        json={"items": [_doc("dddddddd-0000", "2026.12.01")]}
    )

    manifest = _resolve_connector("craft:?location=daily_notes").build_manifest()

    assert [e.display_path for e in manifest] == ["2026.12.01_dddddddd.md"]


# --- malformed responses -----------------------------------------------------------


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"documents": []}),
        httpx.Response(200, json=[]),
        httpx.Response(200, text="<html>login</html>"),
        httpx.Response(200, json={"items": [], "nextCursor": "abc"}),
        httpx.Response(200, json={"items": [INBOX], "total": 2}),
        httpx.Response(200, json={"items": ["not-a-doc"]}),
    ],
)
@respx.mock
def test_unexpected_list_response_raises(response: httpx.Response) -> None:
    respx.get(f"{API}/documents").mock(return_value=response)
    with pytest.raises(CraftAPIError):
        _resolve_connector("craft:?location=unsorted").build_manifest()


@respx.mock
def test_document_without_id_raises() -> None:
    respx.get(f"{API}/documents").respond(json={"items": [{"title": "No id"}]})
    with pytest.raises(CraftAPIError, match="without an id"):
        _resolve_connector("craft:?location=unsorted").build_manifest()


@respx.mock(assert_all_called=False)
def test_folder_without_id_raises(respx_mock: respx.MockRouter) -> None:
    _mock_space(respx_mock, folders={"items": [{"name": "Loose", "documentCount": 1, "folders": []}]})
    with pytest.raises(CraftAPIError, match="without an id"):
        _resolve_connector("craft:").build_manifest()


# --- errors and rate limits -----------------------------------------------------


@pytest.mark.parametrize("status", [401, 404, 500])
@respx.mock
def test_http_errors_do_not_leak_api_url(status: int) -> None:
    respx.get(f"{API}/documents").respond(status)

    with pytest.raises(CraftAPIError) as exc:
        _resolve_connector("craft:?location=unsorted").build_manifest()

    message = str(exc.value)
    assert "test-link" not in message
    assert "/documents?location=unsorted" in message
    assert exc.value.__cause__ is None and exc.value.__context__ is None


@respx.mock
def test_server_errors_are_retried(sleeps: list[float]) -> None:
    route = respx.get(f"{API}/documents").mock(
        side_effect=[httpx.Response(502), httpx.Response(503), httpx.Response(200, json={"items": [INBOX]})]
    )

    manifest = _resolve_connector("craft:?location=unsorted").build_manifest()

    assert route.call_count == 3
    assert sleeps == [1.0, 2.0]
    assert len(manifest) == 1


@respx.mock
def test_connection_errors_do_not_leak_api_url() -> None:
    respx.get(f"{API}/documents").mock(side_effect=httpx.ConnectError(f"cannot reach {API}/documents"))

    with pytest.raises(CraftAPIError) as exc:
        _resolve_connector("craft:?location=unsorted").build_manifest()

    assert "test-link" not in str(exc.value)


@respx.mock
def test_retries_after_rate_limit(sleeps: list[float]) -> None:
    route = respx.get(f"{API}/documents").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "1.5"}),
            httpx.Response(200, json={"items": [INBOX]}),
        ]
    )

    manifest = _resolve_connector("craft:?location=unsorted").build_manifest()

    assert route.call_count == 2
    assert sleeps == [1.5]
    assert [e.filename for e in manifest] == ["Inbox_aaaaaaaa.md"]


@respx.mock
def test_retry_uses_rate_limit_reset_and_caps_delay(sleeps: list[float]) -> None:
    respx.get(f"{API}/documents").mock(
        side_effect=[
            httpx.Response(429, headers={"X-RateLimit-Reset": "12"}),
            httpx.Response(429, headers={"Retry-After": "600"}),
            httpx.Response(200, json={"items": []}),
        ]
    )

    _resolve_connector("craft:?location=unsorted").build_manifest()

    assert sleeps == [12.0, craft.MAX_RETRY_DELAY]


@respx.mock
def test_gives_up_after_backing_off_past_the_rate_window(sleeps: list[float]) -> None:
    route = respx.get(f"{API}/documents").respond(429)

    with pytest.raises(CraftAPIError, match="rate limit") as exc:
        _resolve_connector("craft:?location=unsorted").build_manifest()

    assert route.call_count == craft.MAX_RETRIES + 1
    assert len(sleeps) == craft.MAX_RETRIES
    assert sleeps == sorted(sleeps)
    assert sum(sleeps) >= 60
    assert all(s <= craft.MAX_RETRY_DELAY for s in sleeps)
    assert "test-link" not in str(exc.value)


@respx.mock
def test_requests_are_paced(monkeypatch: pytest.MonkeyPatch, sleeps: list[float]) -> None:
    monkeypatch.setattr(craft, "MIN_INTERVAL", 0.6)
    monkeypatch.setattr(craft.time, "monotonic", lambda: 100.0)
    respx.get(f"{API}/folders").respond(json={"items": []})
    respx.get(f"{API}/documents").respond(json={"items": []})

    _resolve_connector("craft:").build_manifest()

    # /folders, then unsorted and daily_notes (counts unknown): the 2nd and 3rd wait.
    assert sleeps == pytest.approx([0.6, 0.6])


# --- reading documents -------------------------------------------------------------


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


@respx.mock
def test_read_file_uses_root_block_id() -> None:
    respx.get(f"{API}/documents").respond(json={"items": [INBOX | {"rootBlockId": "root-1"}]})
    route = respx.get(f"{API}/blocks", params={"id": "root-1"}).respond(text="Body")
    connector = _resolve_connector("craft:?location=unsorted")
    connector.build_manifest()

    assert connector.read_file("", "Inbox_aaaaaaaa.md") == b"# Inbox\n\nBody"
    assert route.called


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


# --- markdown conversion --------------------------------------------------------------


def test_nested_pages_get_deeper_headings() -> None:
    text = (
        '<page id="1">\n<pageTitle>Parent</pageTitle>\n<content>\nIntro\n'
        '<page id="2">\n<pageTitle>Child</pageTitle>\n<content>\nBody\n</content>\n</page>\n'
        "</content>\n</page>\n"
    )
    assert _to_markdown(text) == "# Parent\n\nIntro\n## Child\n\nBody"


def test_fenced_code_is_kept_verbatim() -> None:
    text = (
        '<page id="1">\n<pageTitle>Parent</pageTitle>\n<content>\n'
        "```xml\n<content>\n<page>\n</page>\n<pageTitle>x</pageTitle>\n```\n"
        '<page id="2">\n<pageTitle>Child</pageTitle>\n<content>\nBody\n</content>\n</page>\n'
        "</content>\n</page>\n"
    )
    assert _to_markdown(text) == (
        "# Parent\n\n```xml\n<content>\n<page>\n</page>\n<pageTitle>x</pageTitle>\n```\n## Child\n\nBody"
    )


def test_bare_page_tag_in_text_is_not_a_wrapper() -> None:
    text = '<page id="1">\n<pageTitle>T</pageTitle>\n<content>\n<page>\n</content>\n</page>\n'
    assert _to_markdown(text) == "# T\n\n<page>"
