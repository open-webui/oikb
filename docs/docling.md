# PDF extraction via docling-serve

Opt-in: route oikb's PDF extraction through a running
[docling-serve](https://github.com/docling-project/docling-serve) instead
of the default pymupdf path. Tables keep their structure and figures
can be described by a vision model. Attachment filenames switch from
`.txt` to `.md` so a markdown-aware chunker downstream can take advantage
of the preserved structure.

Only the Zotero connector wires this up today. The settings are
oikb-scoped (`OIKB_DOCLING_*`) so any future connector that sees raw PDF
bytes can reuse the same knob without multiplying prefixes.

## When to turn it on

- The Zotero library holds PDFs where tables or figures carry meaning
  (research papers, legal briefs, product specs).
- An operator already runs a docling-serve somewhere reachable from the
  oikb daemon.
- The cost of (optional) vision calls is acceptable: enabling
  `picture_description_custom_config` sends every figure to the configured
  model.

Leave it off when PDFs are text-only or when Zotero's own indexed text is
good enough — pymupdf stays faster and cheaper.

## Settings

Three env vars, oikb-scoped so a shared env file with Open WebUI
(which also defines `DOCLING_SERVER_URL` and `DOCLING_PARAMS` for its
own ingestion path) never activates this by accident:

| Env var | Required | Default | Purpose |
|---------|----------|---------|---------|
| `OIKB_DOCLING` | yes to enable | `false` | On-switch (`true`/`false`). |
| `OIKB_DOCLING_URL` | yes when on | — | Root URL of docling-serve, e.g. `http://docling:5001`. |
| `OIKB_DOCLING_PARAMS` | no | `{}` | JSON object sent as form fields to `/v1/convert/file`. See the [docling-serve docs](https://github.com/docling-project/docling-serve) for the full shape. |

These are app-scoped — one docling-serve serves every library and every
connector that opts in. Unlike `ZOTERO_*` vars, there is no per-library
suffix override.

Validation runs when the Zotero connector is built: a missing URL,
malformed URL, invalid JSON, non-numeric `document_timeout`, or
unreachable docling-serve raises `DoclingConfigError` naming the
offending env var. In one-shot `oikb sync` mode the command aborts
before any PDF is processed; in `oikb daemon` mode this happens on the
first scheduled sync and the error lands in the sync-error log rather
than at pod boot — the same place every other config error shows up.

## docker-compose example

```yaml
services:
  docling:
    image: quay.io/docling-project/docling-serve:v1.31.0
    environment:
      - DOCLING_SERVE_MAX_SYNC_WAIT=1800
      # For `picture_description_custom_config` with a vision model:
      - DOCLING_SERVE_ENABLE_REMOTE_SERVICES=true
      - DOCLING_SERVE_ALLOW_CUSTOM_PICTURE_DESCRIPTION_CONFIG=true

  oikb:
    image: ghcr.io/open-webui/oikb:latest
    environment:
      ZOTERO_LIBRARY_ID: "123456"
      ZOTERO_API_KEY: ${ZOTERO_API_KEY}
      OIKB_DOCLING: "true"
      OIKB_DOCLING_URL: "http://docling:5001"
      OIKB_DOCLING_PARAMS: >-
        {"do_ocr":true,"ocr_lang":["en"],"do_table_structure":true,
         "table_mode":"accurate","do_picture_description":false}
    depends_on: [docling]
```

## Behaviour

With `OIKB_DOCLING=true`:

- Every PDF attachment in the library is downloaded and POSTed to
  docling-serve's `/v1/convert/file` endpoint with the params above.
- Zotero's own `fulltext_item` call is **skipped** — the extension on
  disk (`.md`) is always a truthful signal that docling produced the
  content.
- Items without a PDF attachment (notes, text snippets) are unchanged.

## What happens during a docling outage

Docling returns non-2xx or the request times out → the file is reported
as a per-run failure (see `oikb failures`), the sync keeps going for
every other item, and the prior KB entry for the affected item **stays in
place**. No deletion, no silent fallback to pymupdf (which would mix two
extraction methods under the same `.md` filename and defeat the point of
the extension-vs-content coupling). The next successful sync replaces
the entry if the file has changed, or clears the failure.

## Checksums and re-ingest

When docling is on, each item's checksum is derived from the **source
PDF bytes plus a fingerprint of the current `OIKB_DOCLING_PARAMS`**.
Two consequences:

1. Transient docling outages produce no bytes to hash, so the item is
   not re-checksummed — the prior KB entry stays indexed.
2. Changing any docling param (vision model, OCR language, picture
   description toggle, ...) shifts the fingerprint and triggers one
   re-ingest, once, next sync. No manual version-tag bump.

If a library was previously synced with docling off (`.txt` files),
turning docling on makes every file's checksum change (because the
fingerprint now contributes). Expect one full re-ingest cycle.

## What was not reused: Open WebUI's env vars

The feature deliberately does not read `DOCLING_SERVER_URL` or
`DOCLING_PARAMS` even though those are the same names Open WebUI uses
for its own ingestion pipeline. A shared env file between Open WebUI
and an oikb daemon would otherwise activate the docling path by accident
and silently rename every PDF attachment. The `OIKB_` prefix on each
env var is the fix.
