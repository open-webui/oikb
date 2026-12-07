from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx

from oikb.cli import _resolve_connector
from oikb.connectors.bookstack import BookStackConnector, parse_bookstack_source

BOOKSTACK_URL = "https://bookstack.example.com"
BOOKSTACK_TOKEN_ID = "token-id"
BOOKSTACK_TOKEN_SECRET = "token-secret"
UPDATED_AT = "2026-10-10T00:00:00Z"


def _connector(**kwargs: Any) -> BookStackConnector:
    return BookStackConnector(
        base_url=BOOKSTACK_URL,
        token_id=BOOKSTACK_TOKEN_ID,
        token_secret=BOOKSTACK_TOKEN_SECRET,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "bookstack:",
            {
                "include_ids": [],
                "exclude_ids": [],
                "scope": "books",
                "output": "pages",
                "format": "md",
                "structure": "flat",
            },
        ),
        (
            "bookstack:pages?include_ids=12,34,12&output=books&format=txt&structure=hierarchical",
            {
                "include_ids": ["12", "34"],
                "exclude_ids": [],
                "scope": "pages",
                "output": "pages",
                "format": "txt",
                "structure": "hierarchical",
            },
        ),
        (
            "bookstack:shelves?exclude_ids=5,6&output=chapters&format=pdf&structure=hierarchical",
            {
                "include_ids": [],
                "exclude_ids": ["5", "6"],
                "scope": "shelves",
                "output": "chapters",
                "format": "pdf",
                "structure": "hierarchical",
            },
        ),
        (
            "bookstack:books?output=books&format=html&structure=flat",
            {
                "include_ids": [],
                "exclude_ids": [],
                "scope": "books",
                "output": "books",
                "format": "html",
                "structure": "flat",
            },
        ),
    ],
)
def test_parse_bookstack_source(source: str, expected: dict[str, Any]) -> None:
    assert parse_bookstack_source(source) == expected


@pytest.mark.parametrize(
    ("source", "match"),
    [
        ("bookstack:pages?include_ids=1&exclude_ids=2", "cannot be used together"),
        ("bookstack:pages?format=md&format=pdf", "Duplicate parameter"),
        ("bookstack:pages?unknown=1", "Unknown parameter"),
        ("bookstack:invalid", "Expected bookstack:"),
        ("bookstack:books?output=shelves", "Expected output="),
        ("bookstack:books?format=docx", "Expected format="),
        ("bookstack:books?structure=nested", "Expected structure="),
        ("bookstack:books?include_ids=0", "positive numeric IDs"),
        ("bookstack:books?include_ids=-1", "positive numeric IDs"),
        ("bookstack:books?include_ids=abc", "positive numeric IDs"),
        ("bookstack:books?include_ids=", "positive numeric IDs"),
        ("bookstack:books?exclude_ids=1,", "positive numeric IDs"),
    ],
)
def test_parse_bookstack_source_rejects_invalid(source: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        parse_bookstack_source(source)


@pytest.mark.parametrize("missing", ["BOOKSTACK_URL", "BOOKSTACK_TOKEN_ID", "BOOKSTACK_TOKEN_SECRET"])
def test_missing_credentials_raises(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    monkeypatch.setenv("BOOKSTACK_URL", BOOKSTACK_URL)
    monkeypatch.setenv("BOOKSTACK_TOKEN_ID", BOOKSTACK_TOKEN_ID)
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET", BOOKSTACK_TOKEN_SECRET)
    monkeypatch.delenv(missing)
    with pytest.raises(ValueError, match="BookStack credentials required"):
        BookStackConnector()


@pytest.mark.parametrize(
    ("env_value", "expected_verify"),
    [(None, True), ("true", True), ("false", False), ("0", False), ("no", False), ("FALSE", False)],
)
def test_verify_ssl_env_var(monkeypatch: pytest.MonkeyPatch, env_value: str | None, expected_verify: bool) -> None:
    seen: list[object] = []
    real_client = httpx.Client

    def _capture_client(*args: Any, **kwargs: Any) -> httpx.Client:
        seen.append(kwargs["verify"])
        return real_client(*args, **kwargs)

    if env_value is None:
        monkeypatch.delenv("BOOKSTACK_VERIFY_SSL", raising=False)
    else:
        monkeypatch.setenv("BOOKSTACK_VERIFY_SSL", env_value)
    monkeypatch.setattr(httpx, "Client", _capture_client)
    with _connector():
        pass
    assert len(seen) == 1 and seen[0] is expected_verify


@respx.mock
def test_cli_resolution_auth_header_and_export(respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_URL", f"{BOOKSTACK_URL}/")
    monkeypatch.setenv("BOOKSTACK_TOKEN_ID", BOOKSTACK_TOKEN_ID)
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET", BOOKSTACK_TOKEN_SECRET)
    shelf_route = respx_mock.get(f"{BOOKSTACK_URL}/api/shelves/1").respond(
        200, json={"id": 1, "name": "Shelf A", "books": [{"id": 10, "name": "Book One"}]}
    )
    respx_mock.get(f"{BOOKSTACK_URL}/api/books/10").respond(
        200,
        json={
            "id": 10,
            "name": "Book One",
            "updated_at": UPDATED_AT,
            "contents": [
                {
                    "id": 20,
                    "type": "chapter",
                    "name": "Chapter One",
                    "updated_at": UPDATED_AT,
                    "pages": [{"id": 101, "name": "Intro", "updated_at": UPDATED_AT}],
                }
            ],
        },
    )
    respx_mock.get(f"{BOOKSTACK_URL}/api/chapters/20/export/plaintext").respond(200, content=b"plain chapter")

    with _resolve_connector(
        "bookstack:shelves?include_ids=1&output=chapters&format=txt&structure=hierarchical"
    ) as connector:
        manifest = connector.build_manifest()
        assert [(entry.path, entry.filename) for entry in manifest] == [("Shelf A/Book One", "20_Chapter One.txt")]
        assert connector.read_file("Shelf A/Book One", "20_Chapter One.txt") == b"plain chapter"

    assert (
        shelf_route.calls[0].request.headers["Authorization"] == f"Token {BOOKSTACK_TOKEN_ID}:{BOOKSTACK_TOKEN_SECRET}"
    )


@respx.mock
def test_pagination_handles_exact_page_boundary(respx_mock: respx.MockRouter) -> None:
    all_pages = [{"id": index, "name": f"Page {index:03d}", "updated_at": UPDATED_AT} for index in range(1, 201)]

    def _handle_pages(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        count = int(request.url.params["count"])
        return httpx.Response(200, json={"data": all_pages[offset : offset + count]})

    route = respx_mock.get(f"{BOOKSTACK_URL}/api/pages").mock(side_effect=_handle_pages)

    with _connector(scope="pages") as connector:
        manifest = connector.build_manifest()

    assert [(call.request.url.params["offset"], call.request.url.params["count"]) for call in route.calls] == [
        ("0", "100"),
        ("100", "100"),
        ("200", "100"),
    ]
    assert [entry.display_path for entry in manifest] == sorted(
        f"{index}_Page {index:03d}.md" for index in range(1, 201)
    )


@respx.mock
def test_page_include_filter(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(f"{BOOKSTACK_URL}/api/pages/10").respond(
        200, json={"id": 10, "name": "Only Page", "updated_at": UPDATED_AT}
    )
    with _connector(scope="pages", include_ids=["10"]) as connector:
        assert [(entry.path, entry.filename) for entry in connector.build_manifest()] == [("", "10_Only Page.md")]


@respx.mock
def test_page_exclude_filter(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(f"{BOOKSTACK_URL}/api/pages").respond(
        200,
        json={
            "data": [
                {"id": 10, "name": "Keep Page", "updated_at": UPDATED_AT},
                {"id": 11, "name": "Drop Page", "updated_at": UPDATED_AT},
            ]
        },
    )
    with _connector(scope="pages", exclude_ids=["11"]) as connector:
        assert [(entry.path, entry.filename) for entry in connector.build_manifest()] == [("", "10_Keep Page.md")]


@respx.mock
def test_book_exclude_filter(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(f"{BOOKSTACK_URL}/api/books").respond(
        200,
        json={
            "data": [
                {"id": 1, "name": "Keep Book", "updated_at": UPDATED_AT},
                {"id": 2, "name": "Drop Book", "updated_at": UPDATED_AT},
            ]
        },
    )
    pages_route = respx_mock.get(f"{BOOKSTACK_URL}/api/pages").respond(
        200,
        json={"data": [{"id": 11, "name": "Guide", "book_id": 1, "updated_at": UPDATED_AT}]},
    )

    with _connector(scope="books", exclude_ids=["2"]) as connector:
        manifest = connector.build_manifest()

    assert [call.request.url.params.get("filter[book_id]") for call in pages_route.calls] == ["1"]
    assert [(entry.path, entry.filename) for entry in manifest] == [("", "11_Guide.md")]


@respx.mock(assert_all_called=False)
def test_shelf_exclude_filter_and_cross_shelf_deduplication(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(f"{BOOKSTACK_URL}/api/shelves").respond(
        200,
        json={
            "data": [
                {"id": 1, "name": "Shelf: A/1"},
                {"id": 2, "name": "Shelf B"},
                {"id": 3, "name": "Skipped Shelf"},
            ]
        },
    )
    respx_mock.get(f"{BOOKSTACK_URL}/api/shelves/1").respond(
        200, json={"id": 1, "name": "Shelf: A/1", "books": [{"id": 10, "name": "Book Alpha"}]}
    )
    respx_mock.get(f"{BOOKSTACK_URL}/api/shelves/2").respond(
        200,
        json={"id": 2, "name": "Shelf B", "books": [{"id": 10, "name": "Book Alpha"}, {"id": 20, "name": "Book Beta"}]},
    )
    respx_mock.get(f"{BOOKSTACK_URL}/api/shelves/3").respond(
        200, json={"id": 3, "name": "Skipped Shelf", "books": [{"id": 30, "name": "Book Gamma"}]}
    )
    book_10_route = respx_mock.get(f"{BOOKSTACK_URL}/api/books/10").respond(
        200,
        json={
            "id": 10,
            "name": "Book Alpha",
            "updated_at": UPDATED_AT,
            "contents": [
                {"id": 101, "type": "page", "name": "Loose Page", "book_id": 10, "updated_at": UPDATED_AT},
                {
                    "id": 201,
                    "type": "chapter",
                    "name": "Chapter One",
                    "updated_at": UPDATED_AT,
                    "pages": [{"id": 102, "name": "Nested", "updated_at": UPDATED_AT}],
                },
                {"id": 202, "type": "chapter", "name": "Empty Chapter", "updated_at": UPDATED_AT, "pages": []},
            ],
        },
    )
    respx_mock.get(f"{BOOKSTACK_URL}/api/books/20").respond(
        200,
        json={
            "id": 20,
            "name": "Book Beta",
            "updated_at": UPDATED_AT,
            "contents": [{"id": 103, "type": "page", "name": "Beta Page", "book_id": 20, "updated_at": UPDATED_AT}],
        },
    )
    respx_mock.get(f"{BOOKSTACK_URL}/api/pages/101/export/html").respond(200, content=b"<p>loose</p>")
    respx_mock.get(f"{BOOKSTACK_URL}/api/chapters/201/export/html").respond(200, content=b"<h1>ch</h1>")

    with _connector(
        scope="shelves",
        exclude_ids=["3"],
        export_output="chapters",
        export_format="html",
        structure="hierarchical",
    ) as connector:
        manifest = connector.build_manifest()
        assert [(entry.path, entry.filename) for entry in manifest] == [
            ("Shelf B/Book Beta", "103_Beta Page.html"),
            ("Shelf_ A_1/Book Alpha", "101_Loose Page.html"),
            ("Shelf_ A_1/Book Alpha", "201_Chapter One.html"),
        ]
        assert connector.read_file("Shelf_ A_1/Book Alpha", "101_Loose Page.html") == b"<p>loose</p>"
        assert connector.read_file("Shelf_ A_1/Book Alpha", "201_Chapter One.html") == b"<h1>ch</h1>"

    assert book_10_route.call_count == 1


@respx.mock
def test_hierarchical_pages_caching_sanitization_and_truncation(respx_mock: respx.MockRouter) -> None:
    long_name = "A" * 100
    respx_mock.get(f"{BOOKSTACK_URL}/api/pages").respond(
        200,
        json={
            "data": [
                {"id": 1, "name": "Note: A/B", "book_id": 10, "chapter_id": 20, "updated_at": UPDATED_AT},
                {"id": 2, "name": None, "book_id": 10, "chapter_id": 20, "updated_at": UPDATED_AT},
                {"id": 3, "name": long_name, "book_id": 10, "updated_at": UPDATED_AT},
                {"id": 4, "name": "   ", "book_id": 10, "updated_at": UPDATED_AT},
            ]
        },
    )
    book_route = respx_mock.get(f"{BOOKSTACK_URL}/api/books/10").respond(200, json={"id": 10, "name": "Book/One"})
    chapter_route = respx_mock.get(f"{BOOKSTACK_URL}/api/chapters/20").respond(200, json={"id": 20, "name": "Chap:1"})
    respx_mock.get(f"{BOOKSTACK_URL}/api/pages/1/export/markdown").respond(200, content=b"# Note")

    with _connector(scope="pages", structure="hierarchical", export_format="md") as connector:
        manifest = connector.build_manifest()
        assert [(entry.path, entry.filename) for entry in manifest] == [
            ("Book_One", f"3_{'A' * 80}.md"),
            ("Book_One", "4_Untitled.md"),
            ("Book_One/Chap_1", "1_Note_ A_B.md"),
            ("Book_One/Chap_1", "2_Untitled.md"),
        ]
        assert connector.read_file("Book_One/Chap_1", "1_Note_ A_B.md") == b"# Note"

    assert book_route.call_count == 1
    assert chapter_route.call_count == 1


@respx.mock
def test_shelf_and_book_hierarchical_layouts(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(f"{BOOKSTACK_URL}/api/shelves/1").respond(
        200, json={"id": 1, "name": "Shelf A", "books": [{"id": 10, "name": "Book One"}]}
    )
    respx_mock.get(f"{BOOKSTACK_URL}/api/pages").respond(
        200,
        json={"data": [{"id": 101, "name": "Deep", "book_id": 10, "chapter_id": 20, "updated_at": UPDATED_AT}]},
    )
    respx_mock.get(f"{BOOKSTACK_URL}/api/chapters/20").respond(200, json={"id": 20, "name": "Chapter One"})
    with _connector(scope="shelves", include_ids=["1"], export_output="pages", structure="hierarchical") as connector:
        assert [(entry.path, entry.filename) for entry in connector.build_manifest()] == [
            ("Shelf A/Book One/Chapter One", "101_Deep.md")
        ]

    respx_mock.get(f"{BOOKSTACK_URL}/api/books/10").respond(
        200,
        json={
            "id": 10,
            "name": "Book One",
            "updated_at": UPDATED_AT,
            "contents": [
                {
                    "id": 20,
                    "type": "chapter",
                    "name": "Chapter One",
                    "updated_at": UPDATED_AT,
                    "pages": [{"id": 101, "name": "Deep", "updated_at": UPDATED_AT}],
                }
            ],
        },
    )
    with _connector(scope="shelves", include_ids=["1"], export_output="books", structure="hierarchical") as connector:
        assert [(entry.path, entry.filename) for entry in connector.build_manifest()] == [("Shelf A", "10_Book One.md")]
    with _connector(scope="books", include_ids=["10"], export_output="chapters", structure="hierarchical") as connector:
        assert [(entry.path, entry.filename) for entry in connector.build_manifest()] == [
            ("Book One", "20_Chapter One.md")
        ]


@respx.mock
def test_checksums_are_stable_and_track_updates_and_options(respx_mock: respx.MockRouter) -> None:
    def _book_payload(page_updated: str) -> dict[str, Any]:
        return {
            "id": 1,
            "name": "Handbook",
            "updated_at": UPDATED_AT,
            "contents": [
                {
                    "id": 20,
                    "type": "chapter",
                    "name": "Ops",
                    "updated_at": UPDATED_AT,
                    "pages": [{"id": 101, "name": "Runbook", "updated_at": page_updated}],
                }
            ],
        }

    respx_mock.get(f"{BOOKSTACK_URL}/api/books/1").mock(
        side_effect=[
            httpx.Response(200, json=_book_payload(UPDATED_AT)),
            httpx.Response(200, json=_book_payload(UPDATED_AT)),
            httpx.Response(200, json=_book_payload("2026-10-11T00:00:00Z")),
            httpx.Response(200, json=_book_payload(UPDATED_AT)),
            httpx.Response(200, json=_book_payload("2026-10-11T00:00:00Z")),
        ]
    )
    respx_mock.get(f"{BOOKSTACK_URL}/api/books/1/export/pdf").respond(200, content=b"%PDF-1.4")

    with _connector(scope="books", include_ids=["1"], export_output="books", export_format="pdf") as first:
        first_manifest = first.build_manifest()
        assert [(entry.path, entry.filename) for entry in first_manifest] == [("", "1_Handbook.pdf")]
        assert first.read_file("", "1_Handbook.pdf") == b"%PDF-1.4"
    with _connector(scope="books", include_ids=["1"], export_output="books", export_format="pdf") as repeat:
        assert repeat.build_manifest()[0].checksum == first_manifest[0].checksum
    with _connector(scope="books", include_ids=["1"], export_output="books", export_format="pdf") as updated:
        assert updated.build_manifest()[0].checksum != first_manifest[0].checksum

    with _connector(scope="books", include_ids=["1"], export_output="chapters") as chapter_first:
        chapter_manifest = chapter_first.build_manifest()
        assert [(entry.path, entry.filename) for entry in chapter_manifest] == [("", "20_Ops.md")]
    with _connector(scope="books", include_ids=["1"], export_output="chapters") as chapter_updated:
        assert chapter_updated.build_manifest()[0].checksum != chapter_manifest[0].checksum

    respx_mock.get(f"{BOOKSTACK_URL}/api/pages/101").mock(
        side_effect=[
            httpx.Response(200, json={"id": 101, "name": "Runbook", "updated_at": UPDATED_AT}),
            httpx.Response(200, json={"id": 101, "name": "Runbook", "updated_at": "2026-10-11T00:00:00Z"}),
            httpx.Response(200, json={"id": 101, "name": "Runbook", "updated_at": UPDATED_AT}),
        ]
    )
    with _connector(scope="pages", include_ids=["101"], export_format="md") as page_md:
        page_md_checksum = page_md.build_manifest()[0].checksum
    with _connector(scope="pages", include_ids=["101"], export_format="md") as page_updated:
        assert page_updated.build_manifest()[0].checksum != page_md_checksum
    with _connector(scope="pages", include_ids=["101"], export_format="txt") as page_txt:
        assert page_txt.build_manifest()[0].checksum != page_md_checksum


@respx.mock
def test_errors_on_http_failure_and_missing_entry(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(f"{BOOKSTACK_URL}/api/pages").respond(401, json={"error": "unauthorized"})
    with _connector(scope="pages") as connector, pytest.raises(httpx.HTTPStatusError):
        connector.build_manifest()

    respx_mock.get(f"{BOOKSTACK_URL}/api/pages/101").respond(
        200, json={"id": 101, "name": "Broken", "updated_at": UPDATED_AT}
    )
    respx_mock.get(f"{BOOKSTACK_URL}/api/pages/101/export/markdown").respond(500)
    with _connector(scope="pages", include_ids=["101"]) as connector:
        connector.build_manifest()
        with pytest.raises(httpx.HTTPStatusError):
            connector.read_file("", "101_Broken.md")
        with pytest.raises(FileNotFoundError, match="BookStack entry not found"):
            connector.read_file("", "999_Missing.md")
