# Configuration

ScholarAIO uses two config files:

| File | Tracked | Purpose |
|------|---------|---------|
| `config.yaml` | Yes | Default settings |
| `config.local.yaml` | No (git-ignored) | API keys and local overrides |

## API Keys

LLM API key lookup order:

1. `config.local.yaml` → `llm.api_key`
2. Environment variable `SCHOLARAIO_LLM_API_KEY`
3. Backend-specific environment variables, based on `llm.backend`:
   - `openai-compat`: `DEEPSEEK_API_KEY` → `OPENAI_API_KEY`
   - `anthropic`: `ANTHROPIC_API_KEY`
   - `google`: `GOOGLE_API_KEY` → `GEMINI_API_KEY`

### Example `config.local.yaml`

```yaml
llm:
  api_key: "sk-your-key-here"

ingest:
  mineru_api_key: "your-mineru-token"  # compatibility alias; MINERU_TOKEN is preferred
  s2_api_key: "your-semantic-scholar-key"  # optional

openalex:
  api_key: "your-openalex-key"  # optional, raises OpenAlex rate limits

zotero:
  api_key: "your-zotero-key"  # optional
  library_id: "1234567"  # optional
```

You can also keep the token out of YAML entirely and set `MINERU_TOKEN` in the environment. `MINERU_API_KEY` is still accepted as a compatibility alias. Likewise, `openalex.api_key` falls back to the `OPENALEX_API_KEY` environment variable, and `ingest.s2_api_key` falls back to `S2_API_KEY`.

## Key Settings

### LLM Backend

Default: DeepSeek (`deepseek-chat`) via OpenAI-compatible protocol.

```yaml
llm:
  model: deepseek-chat
  base_url: https://api.deepseek.com
```

### Metadata Extraction

```yaml
ingest:
  extractor: robust  # regex + LLM (default)
  # Other options: auto, regex, llm
```

### DeepSeek Thinking and Usage

For the official DeepSeek endpoint with `llm.backend: openai-compat`, configure
thinking explicitly when a workflow needs predictable reasoning behavior:

```yaml
llm:
  thinking: auto           # auto | enabled | disabled
  reasoning_effort: auto   # auto | low | high | max
```

`auto` omits the parameter and preserves the provider's default. These options
are not sent to other OpenAI-compatible providers. Compare `disabled` with
`enabled` on your extraction corpus before choosing a default. The application
records cache-hit/miss tokens, reasoning tokens when reported, and finish
reason in the existing metrics event `detail`; no database migration is needed.
Truncated, refused or empty answers fail instead of being accepted as complete
text. Usage returned with a truncated answer is still recorded.

### Optional DeepSeek PDF OCR

DeepSeek OCR is an explicitly selected cloud PDF parser. `auto` detection never
enables it. It uses the standalone OCR API, not the remotely stored Files API.
Install `scholaraio[pdf]` for PDF splitting and local figure cropping, then set:

```yaml
ingest:
  pdf_preferred_parser: deepseek-ocr
  pdf_fallback_order: [pymupdf]  # optional; this fallback cannot OCR scanned pages
  deepseek_ocr_purpose: rich_layout_recognition # or text_recognition
  deepseek_ocr_chunk_pages: 50
  deepseek_ocr_timeout: 210
```

Alternatively, keep `pdf_preferred_parser: mineru` and explicitly include
`deepseek-ocr` in `pdf_fallback_order`. Credential lookup is
`ingest.deepseek_ocr_api_key` → `DEEPSEEK_API_KEY` → an explicitly configured
`llm.api_key` or `SCHOLARAIO_LLM_API_KEY` when the LLM endpoint is the official
HTTPS DeepSeek host. Other providers' fallback environment keys are not reused.
Keep secrets in `config.local.yaml` or environment variables.

The existing `pipeline` conversion step (named `mineru` for compatibility),
batch PDF conversion, `attach-pdf` and `attach-asset` honor this selection.
OCR preserves page comments, HTML tables, formula text, locally cropped figures
and a `*_deepseek_ocr.json`
sidecar containing the source hash and unmodified per-chunk responses. Normal
inbox ingest moves that sidecar alongside the paper, including for long or
non-ASCII filenames. `attach-asset` keeps its own OCR sidecar and merges figures
into the paper's images directory. Every page must have a complete result before
Markdown is published. Output files are staged first; a replacement error rolls
back changes to existing Markdown, OCR evidence and figure files. This rollback
handles in-process errors, not recovery after a process kill or power loss.
Figure detection and reading order still require review; this is not a guarantee
of scientific accuracy.

Requests split at the configured page count (at most 1,000) and 100 MiB.
In-process OCR concurrency is capped at 15; other processes share the upstream
account quota. Timeouts are not automatically retried because a disconnected
job can still complete and be billed. Use smaller chunks and retry explicitly.
`setup check` reports OCR credentials and PyMuPDF when OCR is selected. Page
usage is recorded as `api / deepseek.ocr` events separately from LLM tokens.

Service limits and billing: [DeepSeek OCR documentation](https://api-docs.deepseek.com/guides/ocr/).
The parser remains optional and the default remains MinerU until a representative
corpus demonstrates that changing it improves the user's workflow.

### Embedding Source

```yaml
embed:
  source: modelscope  # default (China)
  # source: huggingface  # for international users
```

### Backup Targets

ScholarAIO supports two rsync backup scopes:

- `data` preserves the existing behavior and syncs only `backup.source_dir`.
- `instance` creates a restorable runtime-instance backup containing `config.yaml`,
  `config.local.yaml` when present, the configured data root, `workspace/`,
  `published/`, and `.scholaraio-control/`.

SSH is always non-interactive. Key-authenticated targets use `BatchMode=yes`;
password targets use ScholarAIO's internal `SSH_ASKPASS` helper. Host-key
confirmation is never interactive.

```yaml
backup:
  source_dir: data
  connect_timeout_seconds: 15
  io_timeout_seconds: 300
  process_timeout_seconds: 86400
  targets:
    lab:
      host: backup.example.com
      user: alice
      path: /srv/scholaraio
      port: 22
      identity_file: ~/.ssh/id_ed25519
      scope: instance
      mode: default
      compress: true
      enabled: true
```

- `scope` supports `data` and `instance`; it defaults to `data` for backward compatibility.
- `connect_timeout_seconds` bounds SSH connection setup, `io_timeout_seconds` bounds idle rsync I/O and SSH keepalive detection, and `process_timeout_seconds` bounds each rsync/SSH subprocess.
- `mode` supports `default`, `append`, and `append-verify`.
- Use `default` for the full ScholarAIO `data/` tree, especially when it includes mutable files such as SQLite databases.
- Reserve `append` / `append-verify` for append-only artifacts where the remote copy is expected to be a prefix of the local file.
- `instance` requires `mode: default`, does not accept `exclude`, and should use a dedicated empty remote directory.
- Subsequent `instance` runs mirror deletions inside the backed-up component trees, preventing removed papers or metadata from reappearing after restore.
- Real `instance` runs use SQLite's online backup API plus `quick_check` for recognized `.db`, `.sqlite`, and `.sqlite3` files. WAL/SHM/journal sidecars are not restored; each database snapshot is consistent even if a writer remains active.
- Keep host-specific secrets such as `identity_file` in `config.local.yaml` when possible.
- Prepare SSH key-based authentication and the target host's `known_hosts` entry ahead of time; otherwise `backup run` will fail fast instead of waiting for interactive input.
- `config.local.yaml` is sent through encrypted SSH and keeps owner-only file permissions, but its API keys and passwords remain plaintext at rest on the backup server. Protect the remote account and storage accordingly.
- API keys supplied only through environment variables are not captured. Put a key in `config.local.yaml` if it must be restorable.

Recommended split:

```yaml
# config.yaml
backup:
  source_dir: data
  targets:
    lab:
      host: 192.168.31.229
      user: lzmo
      path: /srv/scholaraio
      port: 1393
      scope: instance
      mode: default
      compress: true
      enabled: true
```

```yaml
# config.local.yaml
backup:
  targets:
    lab:
      identity_file: ~/.ssh/id_ed25519
      # password: your-ssh-password  # Optional fallback when the server does not accept your key
```

Recommended first-run checklist:

1. Add the target host to `known_hosts`:
   `ssh-keyscan -p 1393 192.168.31.229 >> ~/.ssh/known_hosts`
2. If the server accepts your SSH key, verify it first:
   `ssh -i ~/.ssh/id_ed25519 -p 1393 lzmo@192.168.31.229 true`
3. If the server is password-only, place `password` in `config.local.yaml`; ScholarAIO will switch to internal non-interactive askpass mode automatically.
4. Dry-run first:
   `scholaraio backup run lab --dry-run`
5. Run the backup:
   `scholaraio backup run lab`

Restore into a new runtime-instance directory:

```bash
scholaraio backup restore lab --destination /path/to/new/scholaraio --dry-run
scholaraio backup restore lab --destination /path/to/new/scholaraio
```

The destination must be empty unless `--force` is supplied. `--force` merges the
backup into the destination and overwrites matching runtime files; it does not
delete unrelated source-code files. Restore first reads and validates the remote
backup manifest, and data-only targets cannot be restored as full instances.

On a replacement machine, create a minimal local target configuration first so
ScholarAIO knows how to reach the backup server. The restored
`config.local.yaml` then replaces that bootstrap configuration. After moving an
instance to a different root, run `scholaraio setup check` and rebuild
path-sensitive indexes.

ScholarAIO does not configure an external web discovery or extraction service.
Use the active agent's native web search and URL-reading tools instead.

### Publish Site

`published/` is a local, git-ignored archive for final audited deliverables. The `publish-site` command can generate a separate static site from `published/*/metadata.json`.

```yaml
publish:
  site_output_dir: ~/generated-report
  # published_dir: published
```

Run:

```bash
scholaraio publish-site
```

By default, PDFs and generated source ZIPs are copied into the output site so it can be deployed as a standalone GitHub Pages repository. Use `--symlink` only for local preview.
