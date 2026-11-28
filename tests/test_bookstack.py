from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

import httpx
import pytest
import respx

from oikb.connectors.bookstack import BookStackConnector, parse_bookstack_source

BOOKSTACK_HOST = "wiki.bookstack.example"
BOOKSTACK_URL = f"https://{BOOKSTACK_HOST}"
BOOKSTACK_TOKEN_ID = "token_id"
BOOKSTACK_TOKEN_SECRET = "token_secret"


@pytest.fixture(autouse=True)
def _bookstack_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_URL", BOOKSTACK_URL)
    monkeypatch.setenv("BOOKSTACK_TOKEN_ID", BOOKSTACK_TOKEN_ID)
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET", BOOKSTACK_TOKEN_SECRET)


TS = datetime(2026, 10, 10).strftime("%Y-%m-%dT%H:%M:%S.%fZ")  # DEFAULT TIMESTAMP


def _shelf(
    id: int = 1, name: str = "mock-shelf", books: list[dict] | None = None
) -> dict:
    return {"id": id, "name": name, "books": books}


def _book(
    id: int = 1,
    name: str = "mock-book",
    updated_at: str = TS,
    contents: list[dict] | None = None,
) -> dict:
    return {"id": id, "name": name, "updated_at": updated_at, "contents": contents}


def _chapter(
    id: int = 1,
    name: str = "mock-chapter",
    updated_at: str = TS,
    pages: list[dict] | None = None,
) -> dict:
    return {
        "id": id,
        "name": name,
        "pages": pages,
        "updated_at": updated_at,
        "type": "chapter",
    }


def _pages(start_id: int = 1, count: int = 1, **kw) -> list[dict[str, Any]]:
    return [_page(start_id + i, **kw) for i in range(count)]


def _page(
    id: int = 1,
    chapt_id: int | None = None,
    book_id: int = 1,
    name: str = "mock-page",
    updated_at: str = TS,
) -> dict:
    return {
        "id": id,
        "name": name,
        "chapter_id": chapt_id,
        "book_id": book_id,
        "updated_at": updated_at,
        "type": "page",
    }


def _build_paths_from_shelves(
    shelves: list[dict], output: Literal["books", "chapters", "pages"]
) -> list[str]:
    paths: list[str] = []
    content_p = ""
    for shelf in shelves:
        content_p += shelf["name"]
        for book in shelf["books"]:
            if output == "books":
                content_p += f"/{book['id']}_{book['name']}"
                paths.append(content_p)
                content_p = ""
                continue
            content_p += f"/{book['name']}"

            for content in book["contents"]:
                if content["type"] == "chapter":
                    if output == "chapters":
                        content_p += f"/{content['id']}_{content['name']}"
                        paths.append(content_p)
                        content_p = ""
                        continue
                    content_p += f"/{content['name']}"

                    for page in content["pages"]:
                        content_p += f"/{page['id']}_{page['name']}"
                        paths.append(content_p)
                        content_p = ""
                        continue

                else:
                    content_p += f"/{content['id']}_{content['name']}"
                    paths.append(content_p)
                    content_p = ""
    return paths


def _apply_filters(request, items):
    params = request.url.params
    seen = []
    it = items
    if params.get("filter[book_id]", None):
        book_id = int(params["filter[book_id]"])
        seen.extend([item for item in it if item.get("book_id", None) == book_id])
        it = seen
    if params.get("offset", None) and params.get("count", None):
        offset = int(params["offset"])
        end = offset + int(params["count"])
        it = it[offset:end]
    return it


def _include_ids(items: list[dict[str, Any]], ids: list[int]) -> list[dict[str, Any]]:
    return [item for item in items if item["id"] in ids]


def _exclude_ids(items: list[dict[str, Any]], ids: list[int]) -> list[dict[str, Any]]:
    return [item for item in items if item["id"] not in ids]


def _return_item_list(
    items: list[dict[str, Any]],
) -> Callable[[httpx.Request], httpx.Response]:
    def _handler_item_list(request: httpx.Request):
        filtered = _apply_filters(request, items)
        return httpx.Response(
            status_code=200, json={"data": filtered, "total": len(filtered)}
        )

    return _handler_item_list


def _return_item(
    items: list[dict[str, Any]],
) -> Callable[[httpx.Request], httpx.Response]:
    def __return_item(request: httpx.Request):
        find_id: int = int(request.url.path.split("/")[-1])
        for it in items:
            if it["id"] == find_id:
                return httpx.Response(status_code=200, json=it)

    return __return_item


def _mock_files() -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    page_1 = _page(id=1, book_id=1, chapt_id=1)
    page_2 = _page(id=2, book_id=2)
    pages = [page_1, page_2]

    chapter_1 = _chapter(id=1, pages=[page_1])
    chapters = [chapter_1]

    book_1 = _book(id=1, contents=[chapter_1])
    book_2 = _book(id=2, contents=[page_2])
    books = [book_1, book_2]

    shelf_1 = _shelf(1, books=[book_1])
    shelf_2 = _shelf(2, books=[book_2])
    shelves = [shelf_1, shelf_2]
    return shelves, books, chapters, pages


def _mock_api(shelves, books, chapters, pages, respx_mock: respx.MockRouter) -> None:

    respx_mock.get(host=BOOKSTACK_HOST, path="/api/shelves").mock(
        side_effect=_return_item_list(shelves)
    )

    respx_mock.get(host=BOOKSTACK_HOST, path="/api/books").mock(
        side_effect=_return_item_list(books)
    )

    respx_mock.get(host=BOOKSTACK_HOST, path=r"/api/chapters").mock(
        side_effect=_return_item_list(chapters)
    )

    respx_mock.get(host=BOOKSTACK_HOST, path="/api/pages").mock(
        side_effect=_return_item_list(pages)
    )

    respx_mock.get(host=BOOKSTACK_HOST, path__regex=r"^/api/shelves/\d+$").mock(
        side_effect=_return_item(shelves)
    )

    respx_mock.get(host=BOOKSTACK_HOST, path__regex=r"^/api/books/\d+$").mock(
        side_effect=_return_item(books)
    )

    respx_mock.get(host=BOOKSTACK_HOST, path__regex=r"^/api/chapters/\d+$").mock(
        side_effect=_return_item(chapters)
    )

    respx_mock.get(host=BOOKSTACK_HOST, path__regex=r"^/api/pages/\d+$").mock(
        side_effect=_return_item(pages)
    )


def _run_manifest(parsed_params: dict):
    return BookStackConnector(
        include_ids=parsed_params["include_ids"],
        exclude_ids=parsed_params["exclude_ids"],
        scope=parsed_params["scope"],
        export_output=parsed_params["output"],
        export_format=parsed_params["format"],
        structure=parsed_params["structure"],
    ).build_manifest()


def test_connector_sends_auth(respx_mock: respx.MockRouter) -> None:
    _mock_api(*_mock_files(), respx_mock)

    parsed_params = parse_bookstack_source("bookstack:")
    _run_manifest(parsed_params)

    for call in respx_mock.calls:
        assert (
            call.request.headers["authorization"]
            == f"Token {BOOKSTACK_TOKEN_ID}:{BOOKSTACK_TOKEN_SECRET}"
        )


@pytest.mark.parametrize(
    "source, result",
    [
        (
            "bookstack:pages?include_ids=12",
            {
                "include_ids": ["12"],
                "exclude_ids": [],
                "scope": "pages",
                "output": "pages",
                "format": "md",
                "structure": "flat",
            },
        ),
        (
            "bookstack:pages?exclude_ids=12",
            {
                "include_ids": [],
                "exclude_ids": ["12"],
                "scope": "pages",
                "output": "pages",
                "format": "md",
                "structure": "flat",
            },
        ),
        (
            "bookstack:pages?include_ids=12&exclude_ids=10",
            {
                "include_ids": ["12"],
                "exclude_ids": ["10"],
                "scope": "pages",
                "output": "pages",
                "format": "md",
                "structure": "flat",
            },
        ),
        (
            "bookstack:books?include_ids=12&structure=hierarchical",
            {
                "include_ids": ["12"],
                "exclude_ids": [],
                "scope": "books",
                "output": "pages",
                "format": "md",
                "structure": "hierarchical",
            },
        ),
        (
            "bookstack:shelves?include_ids=12&structure=hierarchical&output=chapters&format=html",
            {
                "include_ids": ["12"],
                "exclude_ids": [],
                "scope": "shelves",
                "output": "chapters",
                "format": "html",
                "structure": "hierarchical",
            },
        ),
    ],
)
def test_connector_source_parser(source, result) -> None:
    if result["include_ids"] and result["exclude_ids"]:
        with pytest.raises(ValueError) as err:
            parsed_params = parse_bookstack_source(source)

        assert "Invalid BookStack source" in str(err)
    else:
        parsed_params = parse_bookstack_source(source)
        assert result == parsed_params


def test_connector_uses_pagination(respx_mock: respx.MockRouter) -> None:
    shelves, books, chapters, pages = _mock_files()
    count = 312
    pages = _pages(100, count)
    _mock_api(shelves, books, chapters, pages, respx_mock)

    parsed_params = parse_bookstack_source("bookstack:pages")
    _run_manifest(parsed_params)

    assert len(respx_mock.calls) > 1
    assert sum(call.response.json()["total"] for call in respx_mock.calls) == count


def test_connector_manifest_no_specific(respx_mock: respx.MockRouter) -> None:
    shelves, books, chapters, pages = _mock_files()

    _mock_api(shelves, books, chapters, pages, respx_mock)

    parsed_params = parse_bookstack_source("bookstack:")
    fmt = parsed_params["format"]
    manifest = _run_manifest(parsed_params)
    manifest_files = [entry.filename for entry in manifest]

    for page in pages:
        page_name = f"{page['id']}_{page['name']}.{fmt}"
        assert page_name in manifest_files


@pytest.mark.parametrize(
    "scope, filter",
    [
        ("pages", "include"),
        ("pages", "exclude"),
        ("books", "include"),
        ("books", "exclude"),
        ("shelves", "include"),
        ("shelves", "exclude"),
    ],
)
def test_connector_manifest_filters(
    scope, filter, respx_mock: respx.MockRouter
) -> None:
    shelves, books, chapters, pages = _mock_files()
    _mock_api(shelves, books, chapters, pages, respx_mock)

    parsed_params = parse_bookstack_source(f"bookstack:{scope}?{filter}_ids=2")
    fmt = parsed_params["format"]
    manifest = _run_manifest(parsed_params)
    manifest_files = [entry.filename for entry in manifest]

    to_filter = []
    if scope == "pages":
        to_filter = pages
    elif scope == "books":
        to_filter = books
    elif scope == "shelves":
        to_filter = shelves

    if filter == "include":
        filtered = _include_ids(to_filter, [2])
    elif filter == "exclude":
        filtered = _exclude_ids(to_filter, [2])
    filtered_pages = []

    if scope == "shelves":
        for shelf in filtered:
            for book in shelf["books"]:
                for content in book["contents"]:
                    if content["type"] == "page":
                        filtered_pages.append(content)
                    else:
                        filtered_pages.extend(content["pages"])
    elif scope == "books":
        for book in filtered:
            for content in book["contents"]:
                if content["type"] == "page":
                    filtered_pages.append(content)
                else:
                    filtered_pages.extend(content["pages"])

    for page in filtered_pages:
        page_name = f"{page['id']}_{page['name']}.{fmt}"
        assert page_name in manifest_files


@pytest.mark.parametrize(
    "structure, output, format, scope",
    [
        ("hierarchical", "pages", "md", "pages"),
        ("hierarchical", "pages", "md", "books"),
        ("hierarchical", "pages", "md", "shelves"),
        ("hierarchical", "chapters", "pdf", "pages"),
        ("hierarchical", "chapters", "pdf", "books"),
        ("hierarchical", "chapters", "pdf", "shelves"),
        ("hierarchical", "books", "html", "pages"),
        ("hierarchical", "books", "html", "books"),
        ("hierarchical", "books", "html", "shelves"),
    ],
)
def test_connector_manifest_structure_and_output_and_format_and_scope(
    structure, output, format, scope, respx_mock: respx.MockRouter
) -> None:
    shelves, books, chapters, pages = _mock_files()
    _mock_api(shelves, books, chapters, pages, respx_mock)

    parsed_params = parse_bookstack_source(
        f"bookstack:{scope}?output={output}&structure={structure}&format={format}"
    )
    fmt = parsed_params["format"]
    manifest = _run_manifest(parsed_params)
    manifest_files = [entry for entry in manifest]

    paths = _build_paths_from_shelves(shelves=shelves, output=parsed_params["output"])
    paths = [f"{path}.{fmt}" for path in paths]

    manifest_paths = [f"{entry.path}/{entry.filename}" for entry in manifest_files]
    for path in paths:
        assert path in manifest_paths
