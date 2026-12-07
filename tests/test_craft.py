from __future__ import annotations

import httpx
import pytest
import respx

from oikb.cli import _resolve_connector
from oikb.connectors import SourceFileUnavailable
from oikb.connectors.craft import CraftConnector, parse_craft_source
from oikb.kb_sync import _SourceHeaderConnector

API_URL = "https://connect.craft.do/links/secret-link-id/api/v1"


def _doc(doc_id: str, title: str, modified: str = "2026-05-01T10:00:00Z", **extra: object) -> dict[str, object]:
    return {
        "id": doc_id,
        "title": title,
        "lastModifiedAt": modified,
        "clickableLink": f"craftdocs://open?blockId={doc_id}",
        **extra,
    }


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("craft:", {"folder": None, "location": None}),
        ("craft:?folder=Recipes", {"folder": "Recipes", "location": None}),
        ("craft:?location=%20daily_notes%20", {"folder": None, "location": "daily_notes"}),
    ],
)
def test_parse_craft_source(source: str, expected: dict[str, str | None]) -> None:
    assert parse_craft_source(source) == expected


@pytest.mark.parametrize(
    ("source", "match"),
    [
        ("craft:Recipes", "Invalid Craft source"),
        ("craft:?folder=A&location=unsorted", "not both"),
        ("craft:?folder=A&folder=B", "Duplicate parameter"),
        ("craft:?unknown=1", "Unknown parameter"),
        ("craft:?folder=", "needs a value"),
        ("craft:?location=trash", "Expected location="),
    ],
)
def test_parse_craft_source_rejects_invalid(source: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        parse_craft_source(source)


@pytest.mark.parametrize(
    "bad_url",
    ["", "https://", "http://", "ftp://connect.craft.do/api", "https://:80", "https://connect.craft.do/api?x=1"],
)
def test_invalid_api_url_raises(bad_url: str) -> None:
    with pytest.raises(ValueError, match="Craft API URL"):
        CraftConnector(base_url=bad_url)


@respx.mock
def test_auth_explicit_empty_token_overrides_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRAFT_API_URL", API_URL)
    monkeypatch.setenv("CRAFT_API_KEY", "env-secret")
    route = respx.get(f"{API_URL}/documents").mock(return_value=httpx.Response(200, json={"items": []}))

    with _resolve_connector("craft:?location=unsorted", auth={"token": ""}) as connector:
        assert connector.build_manifest() == []

    assert route.called
    assert "Authorization" not in route.calls[0].request.headers


@respx.mock
def test_manifest_folders_null_count_and_id_collisions() -> None:
    respx.get(f"{API_URL}/folders").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {"id": "unsorted", "name": "Unsorted", "documentCount": None},
                    {"id": "daily_notes", "name": "Daily Notes", "documentCount": 1},
                    {"id": "trash", "name": "Trash", "documentCount": 5},
                    {"id": "templates", "name": "Templates", "documentCount": 2},
                    {
                        "id": "f1",
                        "name": "Engineering / Docs",
                        "documentCount": 0,
                        "folders": [{"id": "f2", "name": "Specs", "documentCount": None}],
                    },
                ]
            },
        )
    )
    respx.get(f"{API_URL}/documents", params={"fetchMetadata": "true", "location": "unsorted"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    _doc("aaaaaaaa1111", "Shared"),
                    _doc("aaaaaaaa2222", "Shared"),
                ]
            },
        )
    )
    respx.get(f"{API_URL}/documents", params={"fetchMetadata": "true", "location": "daily_notes"}).mock(
        return_value=httpx.Response(200, json={"items": [_doc("day12345678", "2026-05-01")]})
    )
    respx.get(f"{API_URL}/documents", params={"fetchMetadata": "true", "folderId": "f2"}).mock(
        return_value=httpx.Response(200, json={"items": [_doc("spec12345678", "API Design")]})
    )

    with CraftConnector(base_url=API_URL, token="key") as connector:
        manifest = connector.build_manifest()

    assert [entry.display_path for entry in manifest] == [
        "Daily Notes/2026-05-01_day12345678.md",
        "Engineering _ Docs/Specs/API Design_spec12345678.md",
        "Shared_aaaaaaaa1111.md",
        "Shared_aaaaaaaa2222.md",
    ]


@respx.mock
def test_folder_filter_id_precedence_and_ambiguous_name() -> None:
    respx.get(f"{API_URL}/folders").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "f1",
                        "name": "Recipes",
                        "documentCount": 1,
                        "folders": [{"id": "f2", "name": "Desserts", "documentCount": 1}],
                    },
                    {"id": "f3", "name": "Dup", "documentCount": 1},
                    {"id": "f4", "name": "Dup", "documentCount": 1},
                    {"id": "f5", "name": "f1", "documentCount": 1},
                ]
            },
        )
    )
    respx.get(f"{API_URL}/documents", params={"fetchMetadata": "true", "folderId": "f1"}).mock(
        return_value=httpx.Response(200, json={"items": [_doc("d11111111", "Pasta")]})
    )
    respx.get(f"{API_URL}/documents", params={"fetchMetadata": "true", "folderId": "f2"}).mock(
        return_value=httpx.Response(200, json={"items": [_doc("d22222222", "Cake")]})
    )

    with CraftConnector(base_url=API_URL, folder="f1") as connector:
        manifest = connector.build_manifest()
    assert [entry.display_path for entry in manifest] == ["Desserts/Cake_d22222222.md", "Pasta_d11111111.md"]

    with CraftConnector(base_url=API_URL, folder="Recipes") as connector:
        manifest = connector.build_manifest()
    assert [entry.display_path for entry in manifest] == ["Desserts/Cake_d22222222.md", "Pasta_d11111111.md"]

    with CraftConnector(base_url=API_URL, folder="Missing") as connector, pytest.raises(ValueError, match="not found"):
        connector.build_manifest()

    with CraftConnector(base_url=API_URL, folder="Dup") as connector, pytest.raises(ValueError, match="ambiguous"):
        connector.build_manifest()


@respx.mock
def test_read_file_markdown_fences_headings_and_source_header() -> None:
    respx.get(f"{API_URL}/documents").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    _doc("doc111111", "Guide"),
                    _doc("doc222222", "   "),
                    _doc("doc333333", "Subheading"),
                    _doc("doc444444", "Empty"),
                ]
            },
        )
    )
    respx.get(f"{API_URL}/blocks", params={"id": "doc111111"}).mock(
        return_value=httpx.Response(
            200,
            text=(
                '<page type="page" id="doc111111">\n'
                "<pageTitle>Guide</pageTitle>\n"
                "<content>\n"
                "    ```indented\n"
                "```inline```\n"
                "````markdown\n"
                "\t````\n"
                "```python\n"
                "<pageTitle>Literal</pageTitle>\n"
                "```\n"
                "````\n"
                '<page id="sub">\n'
                "<pageTitle>Section</pageTitle>\n"
                "<content>Inline body</content>\n"
                "</page>\n"
                "</content>\n"
                "</page>"
            ),
        )
    )
    respx.get(f"{API_URL}/blocks", params={"id": "doc222222"}).mock(
        return_value=httpx.Response(200, text="<content>literal</content>\n#todo buy milk")
    )
    respx.get(f"{API_URL}/blocks", params={"id": "doc333333"}).mock(
        return_value=httpx.Response(200, text="## Details\n\nBody")
    )
    respx.get(f"{API_URL}/blocks", params={"id": "doc444444"}).mock(
        return_value=httpx.Response(
            200, text='<page id="doc444444">\n<pageTitle>   </pageTitle>\n<content></content>\n</page>'
        )
    )

    with _SourceHeaderConnector(CraftConnector(base_url=API_URL, location="unsorted")) as connector:
        connector.build_manifest()
        guide = connector.read_file("", "Guide_doc111111.md").decode()
        tagged = connector.read_file("", "Untitled_doc222222.md").decode()
        subheading = connector.read_file("", "Subheading_doc333333.md").decode()
        with pytest.raises(SourceFileUnavailable):
            connector.read_file("", "Empty_doc444444.md")
        with pytest.raises(FileNotFoundError):
            connector.read_file("", "Missing_000.md")

    assert guide.startswith(
        "Source: craftdocs://open?blockId=doc111111\nLast edited: 2026-05-01T10:00:00Z\n\n# Guide\n"
    )
    assert "<pageTitle>Literal</pageTitle>" in guide
    assert "## Section\n\nInline body" in guide
    assert "\n\n# Untitled\n\n<content>literal</content>\n#todo buy milk" in tagged
    assert "\n\n# Subheading\n\n## Details\n\nBody" in subheading


@respx.mock
def test_errors_redact_url_reject_redirects_and_retry_429(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr("oikb.connectors.craft.time.sleep", slept.append)
    mixed_url = "HTTPS://Connect.Craft.Do/links/secret-link-id/api/v1"

    respx.get("https://connect.craft.do/links/secret-link-id/api/v1/documents").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(503, text=f"busy {mixed_url}"),
            httpx.Response(200, json={"items": []}),
        ]
    )
    with CraftConnector(base_url=mixed_url, location="unsorted") as connector:
        assert connector.build_manifest() == []
    assert slept == [1.0, 1.0]

    for response in (
        httpx.Response(302, headers={"Location": "https://other.example/"}, text="<html>redirect</html>"),
        httpx.Response(401, text=f"unauthorized {mixed_url}"),
        httpx.Response(502, text=f"upstream failed for {mixed_url}"),
    ):
        respx.get("https://connect.craft.do/links/secret-link-id/api/v1/documents").mock(return_value=response)
        with (
            CraftConnector(base_url=mixed_url, location="unsorted") as connector,
            pytest.raises(RuntimeError) as exc_info,
        ):
            connector.build_manifest()
        assert str(response.status_code) in str(exc_info.value)
        assert "secret-link-id" not in str(exc_info.value)
        if response.status_code == 401:
            assert "Craft API key" in str(exc_info.value)

    respx.get("https://connect.craft.do/links/secret-link-id/api/v1/documents").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "999"})
    )
    with (
        CraftConnector(base_url=mixed_url, location="unsorted") as connector,
        pytest.raises(RuntimeError, match="after 5 retries"),
    ):
        connector.build_manifest()

    respx.get("https://connect.craft.do/links/secret-link-id/api/v1/documents").mock(
        side_effect=httpx.ConnectError(f"failed connecting to {mixed_url}")
    )
    with CraftConnector(base_url=mixed_url, location="unsorted") as connector, pytest.raises(RuntimeError) as exc_info:
        connector.build_manifest()
    assert "secret-link-id" not in str(exc_info.value)
