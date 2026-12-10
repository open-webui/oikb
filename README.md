# 📚 oikb

Keep your [Open WebUI](https://github.com/open-webui/open-webui) Knowledge Bases in sync. Point it at a local directory, a GitHub or Gitea repo, a Confluence space, an S3 bucket, Zotero, or any of 49 supported sources. Only new and modified files are uploaded via incremental source-checksum diffing.

> [!IMPORTANT]
> Requires **Open WebUI 0.9.6+**

## Quick Start

```bash
pip install oikb

export OPEN_WEBUI_URL=http://localhost:3000
export OPEN_WEBUI_API_KEY=sk-your-api-key

# Sync a directory
oikb sync ./docs --kb-id your-kb-id

# Sync a GitHub repo
oikb sync github:owner/repo --kb-id your-kb-id

# Preview first (no upload)
oikb sync ./docs --kb-id your-kb-id --dry-run
```

For multi-source, scheduled sync, or daemon mode — run `oikb init` to generate a `.oikb.yaml` config file, then `oikb daemon`.

📖 **[Full Guide](docs/guide.md)** — installation, connectors, daemon, enterprise features, deployment, troubleshooting.

## Commands

| Command | Description |
|---|---|
| `oikb init` | Generate `.oikb.yaml` interactively |
| `oikb sync <source>` | Incremental sync to a Knowledge Base |
| `oikb watch <dir>` | Watch for changes and auto-sync |
| `oikb daemon` | Long-lived scheduler with HTTP API |
| `oikb diff <source>` | Preview what a sync would do |
| `oikb validate` | Validate `.oikb.yaml` without running |
| `oikb history` | View sync history |
| `oikb failures` | List files Open WebUI failed to process |
| `oikb ls` | List files in a Knowledge Base |
| `oikb status` | Show KB info and file count |
| `oikb reset` | Delete all files in a Knowledge Base |
| `oikb config` | Manage saved URL and API key |

## Daemon

Run `oikb daemon` for production deployments. Reads `.oikb.yaml` and syncs each source on a schedule.

```bash
oikb daemon --port 8080
```

Features:
- **Scheduled sync** — simple intervals (`30m`, `1h`) or cron expressions (`0 6 * * 1-5`)
- **Webhooks** — sync on source changes via `/webhooks/github`, `/webhooks/gitlab`, `/webhooks/gitea`, `/webhooks/slack`, `/webhooks/confluence`
- **Health checks** — `GET /health` for Docker/K8s readiness probes
- **Source list** — `GET /sources` lists configured source names, KB IDs, and locations
- **Prometheus metrics** — `GET /metrics` exports sync counters, duration histograms, and error rates
- **Sync history** — `GET /history` queryable log of all syncs
- **On-demand sync** — `POST /sync/{identifier}` trigger by `name` or `kb-id`
- **Failure notifications** — webhook POST on sync errors, compatible with Slack, PagerDuty, Opsgenie
- **API key auth** — set `OIKB_API_KEY` to secure endpoints (Docker secrets `_FILE` supported)
- **OpenAPI tool server** — add `http://oikb:8080` as a Tool Server in Open WebUI (Settings → Connections) and let the LLM list sources, trigger syncs, check status, and query history

```yaml
# .oikb.yaml
defaults:
  interval: 1h
  concurrency: 4
  filter:
    max-size: 50mb
  notify:
    url: https://hooks.slack.com/services/T.../B.../xxx
    on: error

sources:
  - name: wiki
    source: github:owner/repo
    kb-id: 8f3a2b1c-...
    webhook: true

  - name: handbook
    source: confluence:ENG
    kb-id: 4e7d9a0f-...
    interval: "0 6 * * 1-5"   # overrides default
```

```bash
oikb sync --name wiki          # CLI: sync a specific entry
curl -X POST /sync/wiki        # API: trigger by name
curl -X POST /sync/8f3a2b1c-.. # API: trigger by kb-id
```

### Docker

```bash
docker run -d \
  -e OPEN_WEBUI_URL=http://open-webui:8080 \
  -e OPEN_WEBUI_API_KEY=sk-... \
  -e OIKB_API_KEY=your-daemon-key \
  -e LOG_FORMAT=json \
  -v ./.oikb.yaml:/app/.oikb.yaml:ro \
  -p 8080:8080 \
  ghcr.io/open-webui/oikb:latest daemon
```

### Docker Compose

```yaml
services:
  open-webui:
    image: ghcr.io/open-webui/open-webui:main
    ports:
      - "3000:8080"

  oikb:
    image: ghcr.io/open-webui/oikb:latest
    environment:
      - OPEN_WEBUI_URL=http://open-webui:8080
      - OPEN_WEBUI_API_KEY=${OPEN_WEBUI_API_KEY}
      - OIKB_API_KEY=${OIKB_API_KEY}
      - LOG_FORMAT=json
    volumes:
      - ./.oikb.yaml:/app/.oikb.yaml:ro
    command: daemon
    ports:
      - "8080:8080"
    depends_on:
      - open-webui
    restart: unless-stopped
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health/ready')"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 15s
```

## 49 Connectors

| Category | Sources |
|---|---|
| **Code Repos** | GitHub, GitLab, Gitea, Bitbucket |
| **Cloud Storage** | S3, GCS, Azure Blob, Dropbox, R2, Google Drive, SharePoint, Nextcloud, Egnyte, Oracle Cloud |
| **Wikis & KBs** | Confluence, Notion, Craft, BookStack, Discourse, GitBook, Guru, Outline, Slab, Document360, DokuWiki, Google Sites |
| **Ticketing** | Jira, Linear, Zendesk, Freshdesk, Zammad, Asana, ClickUp, Airtable, ServiceNow, ProductBoard |
| **Messaging** | Slack, Discord, Microsoft Teams, Gmail, Zulip |
| **Meetings** | Gong, Fireflies |
| **Forums** | XenForo |
| **Sales & CRM** | Salesforce, HubSpot |
| **Web** | Website / Sitemap crawler |
| **Research** | Zotero |

```bash
oikb sync github:owner/repo --kb-id your-kb-id
oikb sync confluence:ENG --kb-id your-kb-id
oikb sync s3://bucket/prefix --kb-id your-kb-id
oikb sync nextcloud:/Documents --kb-id your-kb-id
oikb sync servicenow:incident --kb-id your-kb-id
oikb sync "zotero:Research%%Machine Learning" --kb-id your-kb-id
```

Some connectors need an optional extra: `pip install oikb[gdrive]`, `pip install oikb[s3]`, `pip install oikb[zotero]`, or `pip install oikb[all]` for everything.

### Gitea

Sync repository files or built-in wiki pages from Gitea 1.24.0+ (no extra dependency):

```bash
export GITEA_URL=https://git.example.com   # Instance root; /gitea subpaths work too
export GITEA_TOKEN=your-read-token        # Optional for public repositories

oikb sync gitea:engineering/docs/handbook --kb-id your-kb-id
oikb diff 'gitea:engineering/docs?wiki=true' --kb-id your-wiki-kb-id
```

Use a personal access token with `read:repository`. Per-source `auth.base_url`
and `auth.token` override the environment; `--url` and `--token` always configure
Open WebUI. Repository scans and downloads use the same pinned commit. Wiki
pages are checked and cached before syncing. See the [Gitea guide](docs/guide.md#gitea)
for shared KBs, webhooks, compatibility tests, and wiki limitations.

### Zammad

Sync knowledge base answers from Zammad (no extra dependency):

```bash
export ZAMMAD_URL=https://support.example.com
export ZAMMAD_TOKEN=your-token   # Needs knowledge_base.reader

oikb sync zammad: --kb-id your-kb-id
oikb sync 'zammad:support.example.com?states=published,internal' --kb-id your-agent-kb-id
```

Only published answers sync by default. See the [Zammad guide](docs/guide.md#zammad)
for answer states, paths, and multilingual knowledge bases.

### Craft

Sync documents from a Craft space (no extra dependency):

```bash
export CRAFT_API_URL=https://connect.craft.do/links/your-link/api/v1
export CRAFT_API_KEY=your-key   # Optional for Public connections

oikb sync craft: --kb-id your-kb-id
oikb sync 'craft:?folder=Recipes' --kb-id your-kb-id
```

Create an API connection in Craft with All Documents scope and read-only
permission. Trash and templates are left out. See the [Craft guide](docs/guide.md#craft)
for folders, daily notes and rate limits.

### Zotero

```bash
export ZOTERO_LIBRARY_ID=123456
export ZOTERO_API_KEY=...

oikb sync "zotero:" --kb-id your-kb-id # syncs all top-level collections plus _unfiled
oikb sync "zotero:Research" --kb-id your-kb-id # syncs only the 'Research' collection
oikb sync "zotero:Research%%Machine Learning" --kb-id your-kb-id # syncs only the 'Machine Learning' subcollection
```

Options:

| Variable | Description |
|---|---|
| `ZOTERO_LIBRARY_TYPE` | `user` (default) or `group` |
| `ZOTERO_INCLUDE_NOTES` | Append child notes when set to `1`, `true`, `yes`, or `on` |
| `ZOTERO_INCLUDE_ANNOTATIONS` | Append PDF annotation text/comments |
| `ZOTERO_CHECKSUM` | `version` (default) or `content` |
| `ZOTERO_EXCLUDE` | Comma-separated collection paths to skip |
| `ZOTERO_UNFILED_DIR` | Directory for root library items, default `_unfiled` |
| `ZOTERO_WEBDAV_URL` | WebDAV Zotero storage base; fetches `<attachment-key>.zip` on Zotero file 404 |
| `ZOTERO_WEBDAV_USER` / `ZOTERO_WEBDAV_PASSWORD` | WebDAV credentials |
| `ZOTERO_INCLUDE_HTML` | Also sync HTML snapshots (saved web pages) when true |
| `ZOTERO_DOCLING_URL` | docling-serve URL; converts PDFs and snapshots with Docling instead |
| `ZOTERO_DOCLING_PARAMS` | JSON object of docling-serve conversion options |
| `ZOTERO_DOCLING_TIMEOUT` | Seconds to wait for Docling per file, default `600` |
| `ZOTERO_OUTPUT_FORMAT` | `txt` (default) or `md`; `md` needs Docling |

See the [Zotero guide](docs/guide.md#zotero) for HTML snapshots, Docling and Markdown output.

## Filters

Narrow what gets synced with include/exclude globs and size limits:

```yaml
sources:
  - name: docs
    source: github:owner/repo
    kb-id: 4e7d9a0f-...
    filter:
      include: ["docs/**/*.md", "*.txt"]
      exclude: ["drafts/**"]
      max-size: 50mb
```

To split a single source across multiple Knowledge Bases, use separate entries:

```yaml
sources:
  - name: wiki-docs
    source: github:owner/repo
    kb-id: abc123-...
    filter:
      include: ["docs/**/*.md"]

  - name: wiki-code
    source: github:owner/repo
    kb-id: def456-...
    filter:
      include: ["src/**"]
```

## Configuration

Resolved in order (highest priority wins):

1. **CLI flags** (`--url`, `--token`)
2. **Environment variables** (`OPEN_WEBUI_URL`, `OPEN_WEBUI_API_KEY`)
3. **Config file** (`~/.config/oikb/config.yaml`)

All string values in `.oikb.yaml` support `${VAR}` and `${VAR:-default}` interpolation:

```yaml
sources:
  - name: docs
    source: github:${GITHUB_ORG}/docs
    kb-id: ${KB_DOCS_ID}
    auth:
      token: ${GITHUB_TOKEN}
    notify:
      url: ${SLACK_WEBHOOK:-https://hooks.slack.com/default}
```

## History

```bash
oikb history                    # Table view
oikb history --json             # JSON output
oikb history --errors           # Failed syncs only
oikb history --clear --days 7   # Prune old entries
```

## GitHub Actions

```yaml
- name: Sync docs to Open WebUI
  uses: docker://ghcr.io/open-webui/oikb:latest
  with:
    args: sync /github/workspace/docs --kb-id ${{ secrets.KB_ID }}
  env:
    OPEN_WEBUI_URL: ${{ secrets.OPEN_WEBUI_URL }}
    OPEN_WEBUI_API_KEY: ${{ secrets.OPEN_WEBUI_API_KEY }}
```

## How It Works

1. Scan source, compute checksums
2. Send manifest to Open WebUI `/sync/diff`
3. Delete stale files, create missing directories
4. Upload only new and modified files

## License

MIT. See [LICENSE](LICENSE) for details.
