"""Tests for the Zotero → docling-serve route.

Covers the five rework items that closed PR #158:
1. .md extension only on the docling path (never on Zotero full text).
2. Env var names are OIKB_DOCLING_* — DOCLING_* (Open WebUI's names)
   are never read.
3. Transient docling outages preserve the prior KB entry (no churn).
4. Config errors surface at startup, not on the first file.
5. This file itself; and docs/docling.md.
"""

from __future__ import annotations

import hashlib
import json

import httpx
import pytest
import respx

from oikb.connectors import SourceFileUnavailable
from oikb.connectors import _docling as docling


# ── load_settings ────────────────────────────────────────────────────────────


def _env(mapping: dict[str, str]):
    """Match the per-library env lookup signature used in zotero.py."""
    return lambda key: mapping.get(key, "")


def test_load_settings_off_by_default():
    assert docling.load_settings(_env({})) is None


@pytest.mark.parametrize("value", ["false", "0", "no", "off", ""])
def test_load_settings_off_on_falsey_values(value):
    assert docling.load_settings(_env({"OIKB_DOCLING": value})) is None


def test_load_settings_requires_url_when_on():
    with pytest.raises(docling.DoclingConfigError, match="OIKB_DOCLING_URL"):
        docling.load_settings(_env({"OIKB_DOCLING": "true"}))


def test_load_settings_rejects_malformed_url():
    with pytest.raises(docling.DoclingConfigError, match="not a valid http"):
        docling.load_settings(
            _env({"OIKB_DOCLING": "true", "OIKB_DOCLING_URL": "docling:5001"})
        )


def test_load_settings_rejects_invalid_params_json():
    with pytest.raises(docling.DoclingConfigError, match="not valid JSON"):
        docling.load_settings(
            _env(
                {
                    "OIKB_DOCLING": "true",
                    "OIKB_DOCLING_URL": "http://docling:5001",
                    "OIKB_DOCLING_PARAMS": "{not-json}",
                }
            )
        )


def test_load_settings_rejects_non_object_params():
    with pytest.raises(docling.DoclingConfigError, match="JSON object"):
        docling.load_settings(
            _env(
                {
                    "OIKB_DOCLING": "true",
                    "OIKB_DOCLING_URL": "http://docling:5001",
                    "OIKB_DOCLING_PARAMS": "[1,2,3]",
                }
            )
        )


def test_load_settings_rejects_non_numeric_document_timeout():
    """document_timeout feeds the HTTP budget — strings leak as ValueError
    at first-PDF time without this check."""
    with pytest.raises(docling.DoclingConfigError, match="document_timeout"):
        docling.load_settings(
            _env(
                {
                    "OIKB_DOCLING": "true",
                    "OIKB_DOCLING_URL": "http://docling:5001",
                    "OIKB_DOCLING_PARAMS": '{"document_timeout":"soon"}',
                }
            )
        )


def test_load_settings_accepts_numeric_document_timeout():
    s = docling.load_settings(
        _env(
            {
                "OIKB_DOCLING": "true",
                "OIKB_DOCLING_URL": "http://docling:5001",
                "OIKB_DOCLING_PARAMS": '{"document_timeout":900}',
            }
        )
    )
    assert s is not None
    assert s.params["document_timeout"] == 900


def test_load_settings_defaults_empty_params_to_empty_dict():
    s = docling.load_settings(
        _env({"OIKB_DOCLING": "true", "OIKB_DOCLING_URL": "http://docling:5001"})
    )
    assert s is not None
    assert s.params == {}


def test_load_settings_ignores_openwebui_names():
    """Settings sharing a shell env with Open WebUI don't flip the switch."""
    # Reviewer's finding #2: DOCLING_SERVER_URL and DOCLING_PARAMS are
    # Open WebUI's variables. oikb must not read them.
    env = {"DOCLING_SERVER_URL": "http://docling:5001", "DOCLING_PARAMS": "{}"}
    assert docling.load_settings(_env(env)) is None


def test_load_settings_params_fingerprint_is_canonical():
    """Cosmetic edits to the JSON don't shift the fingerprint."""
    a = docling.load_settings(
        _env(
            {
                "OIKB_DOCLING": "true",
                "OIKB_DOCLING_URL": "http://docling:5001",
                "OIKB_DOCLING_PARAMS": '{"do_ocr":true,"ocr_lang":["en","de"]}',
            }
        )
    )
    b = docling.load_settings(
        _env(
            {
                "OIKB_DOCLING": "true",
                "OIKB_DOCLING_URL": "http://docling:5001",
                "OIKB_DOCLING_PARAMS": '  { "ocr_lang" : ["en","de"] , "do_ocr" : true }  ',
            }
        )
    )
    assert a.params_fingerprint == b.params_fingerprint


def test_load_settings_params_fingerprint_shifts_on_real_change():
    a = docling.load_settings(
        _env(
            {
                "OIKB_DOCLING": "true",
                "OIKB_DOCLING_URL": "http://docling:5001",
                "OIKB_DOCLING_PARAMS": '{"do_ocr":true}',
            }
        )
    )
    b = docling.load_settings(
        _env(
            {
                "OIKB_DOCLING": "true",
                "OIKB_DOCLING_URL": "http://docling:5001",
                "OIKB_DOCLING_PARAMS": '{"do_ocr":false}',
            }
        )
    )
    assert a.params_fingerprint != b.params_fingerprint


def test_load_settings_params_fingerprint_ignores_headers():
    """Rotating the vision bearer must not re-ingest every file — also when
    the config arrives JSON-encoded as a string (Open WebUI's form-field form)."""

    def settings(bearer, model="gpt-6-luna"):
        engine = {
            "engine_type": "api_openai",
            "headers": {"Authorization": f"Bearer {bearer}"},
            "params": {"model": model},
        }
        params = {
            "do_ocr": True,
            "picture_description_custom_config": json.dumps({"engine_options": engine}),
            "picture_description_api": {"headers": {"Authorization": f"Bearer {bearer}"}},
        }
        return docling.load_settings(
            _env(
                {
                    "OIKB_DOCLING": "true",
                    "OIKB_DOCLING_URL": "http://docling:5001",
                    "OIKB_DOCLING_PARAMS": json.dumps(params),
                }
            )
        )

    old, rotated, other_model = settings("sk-old"), settings("sk-new"), settings("sk-old", "gpt-x")
    assert old.params_fingerprint == rotated.params_fingerprint
    assert old.params_fingerprint != other_model.params_fingerprint
    # The bearer still reaches docling; only the fingerprint drops it.
    assert "sk-new" in rotated.params["picture_description_custom_config"]


# ── probe ────────────────────────────────────────────────────────────────────


def _settings(params: dict | None = None) -> docling.DoclingSettings:
    return docling.load_settings(
        _env(
            {
                "OIKB_DOCLING": "true",
                "OIKB_DOCLING_URL": "http://docling:5001",
                "OIKB_DOCLING_PARAMS": json.dumps(params or {}),
            }
        )
    )


@respx.mock
def test_probe_passes_on_200():
    respx.get("http://docling:5001/health").mock(return_value=httpx.Response(200))
    docling.probe(_settings())  # no raise


@respx.mock
def test_probe_fails_fast_on_5xx():
    respx.get("http://docling:5001/health").mock(return_value=httpx.Response(500))
    with pytest.raises(docling.DoclingConfigError, match="not reachable"):
        docling.probe(_settings())


@respx.mock
def test_probe_fails_fast_on_connection_error():
    respx.get("http://docling:5001/health").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(docling.DoclingConfigError, match="not reachable"):
        docling.probe(_settings())


# ── extract ──────────────────────────────────────────────────────────────────


@respx.mock
def test_extract_returns_markdown_from_json_envelope():
    settings = _settings({"do_ocr": True})
    respx.post("http://docling:5001/v1/convert/file").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"document": {"md_content": "# Hello\n\n|a|b|\n|-|-|\n|1|2|"}},
        )
    )
    md = docling.extract(settings, "paper.pdf", b"%PDF-1.4\n...")
    assert md.startswith("# Hello")


@respx.mock
def test_extract_returns_markdown_from_plain_text_response():
    """Some deployments stream the markdown directly, no JSON envelope."""
    settings = _settings()
    respx.post("http://docling:5001/v1/convert/file").mock(
        return_value=httpx.Response(
            200, headers={"content-type": "text/markdown"}, content="# Hello"
        )
    )
    assert docling.extract(settings, "paper.pdf", b"%PDF") == "# Hello"


@respx.mock
def test_extract_raises_source_unavailable_on_5xx():
    """Reviewer's finding #3: a docling outage must not delete KB entries.

    The daemon treats SourceFileUnavailable as a per-file skip — the
    prior KB entry survives this sync and the file is reported via v0.6.1's
    failures-tracking.
    """
    settings = _settings()
    respx.post("http://docling:5001/v1/convert/file").mock(
        return_value=httpx.Response(500, text="boom")
    )
    with pytest.raises(SourceFileUnavailable, match="500"):
        docling.extract(settings, "paper.pdf", b"%PDF")


@respx.mock
def test_extract_raises_source_unavailable_on_connection_error():
    settings = _settings()
    respx.post("http://docling:5001/v1/convert/file").mock(
        side_effect=httpx.ReadTimeout("slow")
    )
    with pytest.raises(SourceFileUnavailable, match="request failed"):
        docling.extract(settings, "paper.pdf", b"%PDF")


@respx.mock
def test_extract_posts_params_as_form_data_with_nested_json():
    """picture_description_custom_config is a nested object — docling-serve's
    multipart form accepts the nested objects JSON-encoded inline."""
    settings = _settings(
        {
            "do_ocr": True,
            "picture_description_custom_config": {
                "engine_options": {"url": "http://gw/v1/chat/completions"}
            },
        }
    )
    route = respx.post("http://docling:5001/v1/convert/file").mock(
        return_value=httpx.Response(200, text="# md")
    )
    docling.extract(settings, "paper.pdf", b"%PDF")

    # One call, body carried the nested object JSON-encoded in the form.
    assert route.called
    body = route.calls[0].request.content.decode(errors="ignore")
    assert '"engine_options"' in body
    assert "do_ocr" in body


# ── item_checksum ────────────────────────────────────────────────────────────


def test_item_checksum_stable_under_same_bytes_and_params():
    settings = _settings({"do_ocr": True})
    a = docling.item_checksum(settings, b"PDFbytes")
    b = docling.item_checksum(settings, b"PDFbytes")
    assert a == b


def test_item_checksum_changes_when_bytes_change():
    settings = _settings()
    assert docling.item_checksum(settings, b"one") != docling.item_checksum(settings, b"two")


def test_item_checksum_changes_when_params_change():
    """Reviewer's finding #3 + the clean fix: a params tweak re-ingests
    exactly once, then stays stable. No manual version tag."""
    a = docling.item_checksum(_settings({"do_ocr": False}), b"PDF")
    b = docling.item_checksum(_settings({"do_ocr": True}), b"PDF")
    assert a != b


def test_item_checksum_folds_params_fingerprint():
    """The checksum must depend on BOTH the bytes and the params fingerprint,
    not just one of them (otherwise param-only or bytes-only changes slip)."""
    settings = _settings({"a": 1})
    expected = hashlib.sha256(
        b"PDF" + b"\0" + settings.params_fingerprint.encode()
    ).hexdigest()
    assert docling.item_checksum(settings, b"PDF") == expected


# ── ZoteroConnector integration (extension coupling) ─────────────────────────


def test_zotero_filename_dot_txt_when_docling_off():
    """Reviewer's finding #1: `.md` must only ever appear when docling
    produced the bytes. The off path keeps the historical `.txt`."""
    from oikb.connectors.zotero import ZoteroConnector

    assert ZoteroConnector._filename("Important Paper", 0).endswith(".txt")
    assert ZoteroConnector._filename(
        "Important Paper", 0, use_docling=False
    ).endswith(".txt")


def test_zotero_filename_dot_md_only_when_docling_on():
    from oikb.connectors.zotero import ZoteroConnector

    name = ZoteroConnector._filename("Important Paper", 0, use_docling=True)
    assert name.endswith(".md")
    assert "Important Paper" in name


@respx.mock
def test_zotero_connector_startup_validates_docling_config(monkeypatch):
    """Reviewer's finding #4: misconfiguration surfaces at daemon startup.

    Build a ZoteroConnector with OIKB_DOCLING=true pointing at an
    unreachable URL — construction must abort.
    """
    from oikb.connectors.zotero import ZoteroConnector

    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "1")
    monkeypatch.setenv("ZOTERO_API_KEY", "fake")
    monkeypatch.setenv("OIKB_DOCLING", "true")
    monkeypatch.setenv("OIKB_DOCLING_URL", "http://docling:5001")
    respx.get("http://docling:5001/health").mock(
        side_effect=httpx.ConnectError("refused")
    )
    with pytest.raises(docling.DoclingConfigError, match="not reachable"):
        ZoteroConnector()


@respx.mock
def test_zotero_connector_init_succeeds_when_docling_healthy(monkeypatch):
    from oikb.connectors.zotero import ZoteroConnector

    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "1")
    monkeypatch.setenv("ZOTERO_API_KEY", "fake")
    monkeypatch.setenv("OIKB_DOCLING", "true")
    monkeypatch.setenv("OIKB_DOCLING_URL", "http://docling:5001")
    respx.get("http://docling:5001/health").mock(return_value=httpx.Response(200))

    connector = ZoteroConnector()
    assert connector._docling is not None
    assert connector._docling.url == "http://docling:5001"


def test_zotero_connector_init_leaves_docling_off_by_default(monkeypatch):
    """Without OIKB_DOCLING set, the connector is unchanged from v0.6.1."""
    from oikb.connectors.zotero import ZoteroConnector

    # Clear in case the test shell already had the feature enabled.
    monkeypatch.delenv("OIKB_DOCLING", raising=False)
    monkeypatch.delenv("OIKB_DOCLING_URL", raising=False)
    monkeypatch.delenv("OIKB_DOCLING_PARAMS", raising=False)
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "1")
    monkeypatch.setenv("ZOTERO_API_KEY", "fake")
    # Simulate a shared env with Open WebUI — these must NOT activate docling.
    monkeypatch.setenv("DOCLING_SERVER_URL", "http://docling:5001")
    monkeypatch.setenv("DOCLING_PARAMS", "{}")

    connector = ZoteroConnector()
    assert connector._docling is None
