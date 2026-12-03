"""docling-serve PDF extractor (used today by the Zotero connector).

Opt-in replacement for the pymupdf path. When enabled, every PDF attachment
is POSTed to a running docling-serve, and the markdown it returns replaces
pymupdf's plain text on the Open WebUI side. Tables keep their structure
and (if `picture_description_custom_config` is set in the params) figures
get described by a vision model.

Settings — oikb-scoped so a shared env file with Open WebUI never turns
this on by accident:

    OIKB_DOCLING=true                # the only on-switch; default false
    OIKB_DOCLING_URL=http://docling:5001
    OIKB_DOCLING_PARAMS={...}        # JSON, optional (defaults to {})

The connector validates these when it is built — at daemon-sync time in
`oikb daemon` mode, at CLI startup in `oikb sync` mode — and raises a
DoclingConfigError that names the offending env var instead of surfacing
on the first file. The old DOCLING_SERVER_URL / DOCLING_PARAMS names
(which belong to Open WebUI) are deliberately not read; shared env files
won't flip the switch.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from oikb.connectors import SourceFileUnavailable

log = logging.getLogger(__name__)

# Cap at 30 min: docling-serve's own sync endpoint tops out around there with
# vision on, and leaving the HTTP side open longer just stacks pod minutes.
# Overridable per request if document_timeout is set in the params.
_DEFAULT_HTTP_TIMEOUT = 1800.0


@dataclass(frozen=True, slots=True)
class DoclingSettings:
    url: str
    params: dict[str, Any]
    # sha256 of the canonical-JSON params; folded into every per-item
    # checksum so params changes trigger one re-ingest and no more.
    params_fingerprint: str


class DoclingConfigError(ValueError):
    """Misconfiguration surfaced at config load, not on the first file.

    In `oikb daemon` mode this fires when the connector is built for the
    first scheduled sync — not at pod boot — so the error appears in the
    sync-error log rather than aborting the process. In one-shot `oikb
    sync` mode it aborts the command before any file is processed.
    """


def load_settings(env_get) -> DoclingSettings | None:
    """Parse + validate the OIKB_DOCLING_* env vars.

    `env_get(key)` returns the env value (or empty string). Accepting a
    callable rather than reading os.environ directly lets the Zotero
    connector reuse its per-library override helper.

    Returns None when the feature is off. Raises DoclingConfigError with a
    message that names the offending env var otherwise.
    """
    enabled = env_get("OIKB_DOCLING").strip().lower() in {"1", "true", "yes", "on"}
    if not enabled:
        return None

    url = env_get("OIKB_DOCLING_URL").strip()
    if not url:
        raise DoclingConfigError(
            "OIKB_DOCLING=true but OIKB_DOCLING_URL is empty. "
            "Point it at a running docling-serve, e.g. http://docling:5001."
        )
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise DoclingConfigError(
            f"OIKB_DOCLING_URL is not a valid http(s) URL: {url!r}."
        )

    raw_params = env_get("OIKB_DOCLING_PARAMS").strip() or "{}"
    try:
        params = json.loads(raw_params)
    except json.JSONDecodeError as exc:
        raise DoclingConfigError(
            f"OIKB_DOCLING_PARAMS is not valid JSON ({exc.msg} at char {exc.pos})."
        ) from exc
    if not isinstance(params, dict):
        raise DoclingConfigError(
            f"OIKB_DOCLING_PARAMS must be a JSON object, got {type(params).__name__}."
        )

    # document_timeout seeds the HTTP budget in extract(); check now so a
    # non-numeric value fails config load, not the first PDF.
    doc_timeout = params.get("document_timeout")
    if doc_timeout is not None:
        try:
            float(doc_timeout)
        except (TypeError, ValueError) as exc:
            raise DoclingConfigError(
                "OIKB_DOCLING_PARAMS.document_timeout must be numeric, "
                f"got {doc_timeout!r}."
            ) from exc

    # Canonical JSON so cosmetic edits don't shift the fingerprint.
    canonical = json.dumps(_without_headers(params), sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256(canonical.encode()).hexdigest()

    return DoclingSettings(url=url.rstrip("/"), params=params, params_fingerprint=fingerprint)


def _without_headers(value: Any) -> Any:
    """`value` minus every "headers" key, at any depth, for the fingerprint.

    Headers carry credentials (the vision endpoint's Authorization bearer)
    and never change what docling extracts, so a key rotation must not
    re-ingest the whole library. Nested configs may arrive JSON-encoded as
    strings (picture_description_custom_config is sent as a form field), so
    strings that parse to an object are cleaned too.
    """
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return _without_headers(json.loads(value))
        except json.JSONDecodeError:
            return value
    if isinstance(value, dict):
        return {k: _without_headers(v) for k, v in value.items() if k != "headers"}
    if isinstance(value, list):
        return [_without_headers(v) for v in value]
    return value


def probe(settings: DoclingSettings, timeout: float = 5.0) -> None:
    """Hit docling-serve's /health. Raises DoclingConfigError on failure.

    Separate from load_settings so tests can mock it independently and so
    the Zotero connector can delay the network call to the latest possible
    moment (after config parsing has passed).
    """
    url = f"{settings.url}/health"
    try:
        response = httpx.get(url, timeout=timeout)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise DoclingConfigError(
            f"docling-serve at {settings.url} is not reachable: {exc}. "
            "Check OIKB_DOCLING_URL and that the service is running."
        ) from exc


def extract(settings: DoclingSettings, filename: str, pdf_bytes: bytes) -> str:
    """POST the PDF to docling-serve and return the markdown body.

    Raises SourceFileUnavailable on any docling error so the daemon's
    existing per-file skip logic kicks in (v0.6.1's failures tracking
    surfaces the file; the previous KB entry is left in place).
    """
    url = f"{settings.url}/v1/convert/file"
    # docling-serve accepts the tuning as repeated form fields next to the
    # file; nested objects (e.g. picture_description_custom_config) get
    # JSON-encoded inline.
    data = {
        key: json.dumps(value) if isinstance(value, (dict, list)) else str(value)
        for key, value in settings.params.items()
    }
    # Format needs to be explicit — docling defaults to json metadata output,
    # which isn't what we want to feed OWUI's chunker.
    data.setdefault("to_formats", "md")

    # HTTP budget = docling's own timeout + 60s so docling hits its ceiling
    # first and we get a 4xx/5xx with a reason rather than a client timeout.
    doc_timeout = settings.params.get("document_timeout")
    http_timeout = float(doc_timeout) + 60.0 if doc_timeout else _DEFAULT_HTTP_TIMEOUT

    files = {"files": (filename, pdf_bytes, "application/pdf")}
    try:
        response = httpx.post(url, data=data, files=files, timeout=http_timeout)
    except httpx.HTTPError as exc:
        raise SourceFileUnavailable(
            f"docling-serve request failed for {filename!r}: {exc}"
        ) from exc

    if response.status_code >= 400:
        raise SourceFileUnavailable(
            f"docling-serve returned {response.status_code} for {filename!r}: "
            f"{response.text[:200]}"
        )

    # docling-serve returns a JSON envelope with document.md_content; some
    # deployments stream the markdown directly. Handle both.
    content_type = response.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            payload = response.json()
        except ValueError as exc:
            raise SourceFileUnavailable(
                f"docling-serve returned malformed JSON for {filename!r}: {exc}"
            ) from exc
        md = payload.get("document", {}).get("md_content")
        if not md:
            raise SourceFileUnavailable(
                f"docling-serve returned no markdown for {filename!r}."
            )
        return md
    return response.text


def item_checksum(settings: DoclingSettings, pdf_bytes: bytes) -> str:
    """Stable checksum over the PDF bytes + the params fingerprint.

    Transient docling outages produce no bytes, but this function isn't
    called in that case — the connector reuses the prior KB entry. When
    the operator changes vision model, OCR language or any other param,
    the fingerprint changes and every item re-ingests exactly once.
    """
    h = hashlib.sha256()
    h.update(pdf_bytes)
    h.update(b"\0")
    h.update(settings.params_fingerprint.encode())
    return h.hexdigest()
