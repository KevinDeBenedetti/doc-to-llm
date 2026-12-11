# doc-to-llm

[![CI/CD](https://img.shields.io/github/actions/workflow/status/KevinDeBenedetti/doc-to-llm/ci.yaml?style=for-the-badge&label=CI%2FCD)](https://github.com/KevinDeBenedetti/doc-to-llm/actions/workflows/ci.yaml) [![License](https://img.shields.io/github/license/KevinDeBenedetti/doc-to-llm?style=for-the-badge)](LICENSE)

> A FastAPI service that cleans, enhances and translates VitePress Markdown documentation with an OpenAI-compatible LLM.

## Features

- Formats VitePress Markdown: frontmatter defaults, container titles, `.md` internal links, a table of contents
- Rewrites documentation with an LLM, chunk by chunk (cut at headings, never inside a code block), and reports truncated replies as warnings
- Translates Markdown files between languages chunk by chunk, keeping their structure and reporting truncated replies as warnings
- Returns JSON, raw Markdown, or NDJSON progress events (`/stream` routes)
- Runs pipelines as background jobs on a document uploaded once (`/documents`, `/jobs`), which a client polls
- Works with any OpenAI-compatible endpoint (`OPENAI_BASE_URL`)

## Prerequisites

- [Docker](https://docs.docker.com/get-docker/) with Compose, to run the service
- [uv](https://docs.astral.sh/uv/) and Python 3.13, to develop, lint and test locally
- An OpenAI-compatible API key and model

## Installation

```sh
cp .env.example .env
```

Fill in `.env`:

| Variable          | Required | Purpose                                                    |
| ----------------- | -------- | ---------------------------------------------------------- |
| `OPENAI_API_KEY`  | yes      | API key of the endpoint                                    |
| `API_KEYS`        | yes      | Comma-separated keys clients send in `X-API-Key`; without one, every route answers `401` except `/healthz`, `/readyz` and the OpenAPI docs, which `ENV=prod` leaves out |
| `ENV`             | no       | `dev` (default) or `prod`; `prod` refuses to start without `API_KEYS`, and the prod image sets it |
| `OPENAI_BASE_URL` | no       | Endpoint URL; empty means `api.openai.com`                 |
| `OPENAI_MODEL`    | no       | Model for enhancement, and the default for translation; `OPENAI_LLM_MODEL` is read when `OPENAI_MODEL` is unset or empty (`OPENAI_MODEL` wins when both have a value) |
| `LLM_TIMEOUT_SECONDS` | no   | Deadline of each LLM call, in seconds (default 60)         |
| `LLM_MAX_RETRIES` | no       | Retries after a failed LLM call (default 2), with the SDK's exponential backoff |
| `LLM_CONCURRENCY` | no       | LLM calls one request runs at once on the chunks of a document (default 4) |
| `LOG_FILE`        | no       | Also log (JSON lines) to this file, rotated at 10 MB (3 backups); logs always go to stdout. In the image, only `/var/log/doc-to-llm/` is writable |
| `WEB_CONCURRENCY` | no       | Uvicorn workers of the prod image (default 2)              |
| `FORWARDED_ALLOW_IPS` | no   | Proxy addresses or networks (CIDR) the prod image trusts for `X-Forwarded-*` (default `127.0.0.1`; the production stack sets Caddy's network) |
| `CORS_ORIGINS`    | no       | Comma-separated browser origins allowed to call the API; empty (default) turns CORS off, `*` is refused |
| `MAX_UPLOAD_BYTES` | no      | Largest upload, in bytes (default 10 MiB); larger ones get `413` |
| `MAX_CONTENT_CHARS` | no     | Largest document, in characters (default 200,000); a longer upload to `/format` or `/translate-file` gets `413`, a longer JSON `content` gets `422`, and a job on a longer document fails with `document_too_large` |
| `ALLOWED_MODELS`  | no       | Comma-separated models a translation may pick in `model_name`, besides the configured model (`OPENAI_MODEL` or `OPENAI_LLM_MODEL`); any other gets `400`, or `422` in a job's `translate` params |
| `MAX_CHUNKS_PER_REQUEST` | no | Most pieces of 3,000 characters one request sends to the LLM (default 50); more gets `413` before any LLM call |
| `RATE_LIMIT_PER_MINUTE` | no  | Requests per minute and per API key on `/format`, `/translate-file`, `POST /documents` and `POST /jobs` (default 10, `0` turns it off); more gets `429` with `Retry-After`. Counted per server process: limit at the reverse proxy too |
| `EXTRACTION_CACHE_SIZE` | no  | Documents of the last files extracted, kept in memory by the hash of their bytes so the same file is read once (default 32, `0` turns it off) |
| `EXTRACTION_TIMEOUT_SECONDS` | no | Each file is read in a child process, killed after this many seconds (default 30); the job fails with `extraction_failed` |
| `EXTRACTION_MEMORY_MB` | no | Address space of that child process, in MiB (default 1024); enforced on Linux, where the image runs |
| `MAX_PDF_PAGES` | no | Longest PDF, in pages (default 500); a longer one fails its job with `extraction_failed` |
| `MAX_ARCHIVE_ENTRIES` | no | Most entries of a ZIP-based file (DOCX, PPTX, XLSX), default 1000 |
| `MAX_UNCOMPRESSED_BYTES` | no | Most bytes a ZIP-based file holds once inflated (default 100 MiB); an entry over 10 MiB compressed more than 100 to 1, or with an absolute or `..` path, is refused too |
| `MAX_SHEET_CELLS` | no | Cells of a spreadsheet sheet read (default 20000): past them the sheet is cut, with a note |
| `DATA_DIR`        | no       | Directory of the uploaded documents, the job outputs and the job database (SQLite); default `doc-to-llm` in the temp directory; `/var/lib/doc-to-llm` in the `prod` image, where a volume keeps it |
| `JOB_CONCURRENCY` | no       | Jobs one server process runs at once (default 2); the others stay `queued` until a slot frees |
| `JOB_MAX_ATTEMPTS` | no       | Runs a job gets (default 2, at most 10): a job a stopped server left runs again at the next start, and fails with `worker_stopped` past them; an unavailable LLM provider is retried after 5 s, then 10 s, … within them. Any other failure is final |
| `JOB_MAX_TOKENS` | no       | Tokens one attempt of a job's LLM steps may spend (default 500000), estimated after extraction from each chunk's prompt and reply budget, retries excluded: a job over it fails with `token_budget_exceeded` before any LLM call. The default lets two LLM steps run on a document at `MAX_CONTENT_CHARS` |
| `RETENTION_DAYS` | no       | Days uploaded documents, finished jobs and their outputs are kept (default 7): a purge at startup, then every hour, deletes them, rows and files. An unfinished job and its document stay |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | no | OTLP/HTTP collector that receives traces: requests, jobs, pipeline steps and LLM calls (model, prompt id, tokens), never a document's text or an API key; and metrics: request durations, error responses by `code`, job durations by outcome and processors, step durations by processor, LLM tokens by model, prompt id and caller (its key digest). Unset, nothing is traced or measured. Read from the environment only, with the other standard `OTEL_*` variables (`OTEL_SERVICE_NAME`, default `doc-to-llm`) |
| `LLM_PRICES` | no | Per model, as JSON, the price of a million prompt and of a million completion tokens: `{"<model>": {"prompt": 2.5, "completion": 10}}`. A priced model's calls add to the `doc_to_llm.llm.cost` metric, in the prices' currency; without it no cost is reported |

## Usage

```sh
make start
```

The API listens on `http://localhost:8000`, on the loopback interface only; its interactive OpenAPI docs are at `/docs` (left out with `ENV=prod`, along with `/redoc` and `/openapi.json`). Code edits under `apps/server` reload the server.

The `prod` image runs as `app` on a code directory it cannot write, with a `HEALTHCHECK` on `/healthz`; it also runs on a read-only root filesystem, given a writable `/tmp` where uploads over 1 MB are spooled:

```sh
docker build --target prod -t doc-to-llm apps/server
docker run --rm --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges --env-file .env -p 127.0.0.1:8000:8000 doc-to-llm
```

The production stack, `docker-compose.prod.yml`, runs that image behind [Caddy](https://caddyserver.com/), which gets a TLS certificate for `SITE_ADDRESS` and is the only way in: the API publishes no port. Point the domain's DNS at the host, open ports 80 and 443, fill `.env` (`API_KEYS`, `OPENAI_*`, and the optional settings above), then:

```sh
SITE_ADDRESS=api.example.com docker compose -f docker-compose.prod.yml up -d --build
```

| Variable            | Default           | Description |
| ------------------- | ----------------- | ----------- |
| `SITE_ADDRESS`      | none (required)   | Domain Caddy answers on and gets its certificate for, in `.env` or the shell |
| `MAX_REQUEST_BYTES` | `11MB`            | Largest request body Caddy passes on (`413` past it), in decimal units (`11MB` is 11,000,000 bytes): not tied to `MAX_UPLOAD_BYTES`, so raise it with it, keeping a little above for the multipart envelope |
| `EDGE_SUBNET`       | `172.30.80.0/28`  | Network Caddy and the API share, which the API trusts for `X-Forwarded-For`; change it when `up` fails with `Pool overlaps with other one on this address space` |

The API runs read-only, with all capabilities dropped, `no-new-privileges` and a `tmpfs` on `/tmp`; its documents, job outputs and job database live in the `data` volume, Caddy's certificates in `caddy_data`. Caddy (`deploy/Caddyfile`) adds HSTS, `nosniff`, `X-Frame-Options`, `Referrer-Policy` and a Content-Security-Policy, and streams the NDJSON and event routes as they come. Check the stack with `docker compose -f docker-compose.prod.yml ps` (the API `healthy`) and `curl https://api.example.com/healthz` (`{"status":"ok"}`).

Every route that reaches the LLM requires one of `API_KEYS` in the `X-API-Key` header, and answers `401` without it:

```sh
curl -H "X-API-Key: $API_KEY" -F file=@guide.md "http://localhost:8000/format/doc/markdown?enhance=false"
```

| Route                         | Does                                              |
| ----------------------------- | ------------------------------------------------- |
| `POST /format/doc[/text]`     | Format a `.md` upload (or JSON `content`) to JSON; `language` (query, or JSON field) is the document's BCP 47 code, `fr` by default, which the enhanced text and container titles keep |
| `POST /format/doc[/text]/markdown` | Same, returning raw Markdown                 |
| `POST /format/doc[/text]/stream`   | Same, streaming NDJSON progress events       |
| `POST /translate-file`        | Translate an uploaded file; `source_language` and `target_language` are BCP 47 codes (`fr`, `pt-BR`), anything else gets `422` |
| `GET /openai/health`, `/openai/models` | Check the LLM endpoint                   |
| `GET /capabilities`           | List the plugins: extractors and their MIME types, processors and the JSON Schema of their params, exporters and their formats |
| `POST /documents`             | Upload a file once (multipart `file`), typed from its content: `201` with its `document_id`. Markdown, PDF (its text layer: headings, paragraphs, tables, pages; a scan gives no text), DOCX (headings, lists, tables, title and author), PPTX (a heading per slide, its text and tables), XLSX (a table per sheet) and UTF-8 HTML (its main content: scripts and styles left out, and menus, footers and ads when the page has an article; no URL is fetched) are read; another type gets `415` |
| `POST /jobs`                  | Run a pipeline on an uploaded document in the background: `202` with the job, its URL in `Location` |
| `GET /jobs/{id}`              | A job's `status` (`queued`, `running`, `succeeded`, `failed`), `attempts`, `estimated_tokens`, `warnings`, `usage`, `error` and `outputs` |
| `GET /jobs/{id}/outputs/{format}` | Download an export of a finished job; `409` while it is queued or running |
| `GET /jobs/{id}/events`       | Follow a job live (Server-Sent Events): its steps' progress events, one `id:` each, then an `end` event with its `status` and `error`; `Last-Event-ID` resumes after that event. A comment line keeps a quiet stream alive every 15 s; a stream open 30 minutes closes without `end`, to be resumed. A browser `EventSource` reconnects when a stream closes: close it on `end` |
| `GET /healthz`                | Liveness check: no key, no LLM call               |
| `GET /readyz`                 | Readiness check: no key; `503` until the app has started, then `200` with the provider status, checked at most every 30 s |

A job's pipeline names processors and exports as `GET /capabilities` lists them, for example `{"document_id": "...", "pipeline": {"steps": [{"processor": "translate", "params": {"source_language": "fr", "target_language": "en"}}], "exports": ["vitepress"]}}`. An unknown plugin or invalid params get `422` before any job is stored. The `chunk` step calls no LLM: it cuts the document into chunks of at most `max_chars` characters (default 3000, from 100 to 100,000), a heading starting each section's first chunk, each chunk with its heading path and pages; fenced code and tables are never cut, and a warning names a chunk they push over `max_chars`. It leaves the document unchanged; the `jsonl` export writes its chunks. The `summarize` step asks the LLM for a summary in a `style` (`tldr`, `key_points` or `executive`), in `language` (default `en`), in at most `max_words` words (default 60, 200 or 400 by style): one call for a document of at most 3000 characters, else one call per chunk then one that merges them. Each point cites the pages (of a paged source) and sections it comes from, and a citation the source lacks is dropped with a warning. It makes a new document, the summary and its points, and the checked object in the result's `data.summary`; a reply that is not the expected JSON is asked again once, then fails the job. The `rewrite` step rewrites the document chunk by chunk for a `tone` (`formal`, `plain` or `marketing`), an optional `audience` (at most 200 characters, given to the LLM as data) and a `length` (`shorter`, `same` or `longer`), in the document's `language` (required); a chunk whose rewrite changes its code blocks or its headings' number or levels keeps its source text, with a warning. The result's `data.diff` is a unified diff of the Markdown before and after. The `extract` step turns the document into a value matching the JSON Schema in its `schema` param (at most 20 KB and 64 levels deep, checked when the job is submitted: `422` for an invalid one; only local `$ref`s that resolve, none fetched; no `pattern`, `patternProperties` or dynamic references; `format` is checked), guided by optional `instructions` (at most 500 characters, given to the LLM as data): one call for a document of at most 3000 characters, else one call per chunk then one that merges them. A chunk's reply is only read as JSON; the merged or single value must validate: one that does not is sent back once with its errors, then fails the job (`invalid_llm_reply`); the document passes through unchanged and the value is the result's `data.extracted`. The exports are `markdown` (also named `vitepress`), `text` (the blocks without Markdown markup), `json` (the whole result: document, data, warnings and usage) `jsonl` (one chunk a line after a `chunk` step, else one block a line), `html` (a preview page: the Markdown rendered with raw HTML off, sanitized to an allow-list of tags and attributes with only `http`, `https` and `mailto` links, images shown as their text, under a Content-Security-Policy that forbids scripts and loads nothing) and `docx` (an editable Word file: Word's heading, list, quote and table styles, code in a monospace style, images as their text, inline Markdown as plain text, the title and language in its properties). A failed job reports a stable `error.code` (`provider_error`, `provider_unavailable`, `document_too_large`, `extraction_failed`, `export_failed`, `token_budget_exceeded`, `invalid_llm_reply`, `worker_stopped`, `job_failed`). Documents and jobs belong to the API key that created them; another key gets `404`.

Logs are JSON lines on stdout (`ts`, `level`, `logger`, `msg`, `request_id`, plus `route`, `status` and `duration_ms` on the one access line per request, and token counts on LLM usage lines); they hold sizes and counts, never document content or keys. Each response returns its `X-Request-ID`, taken from the request when it is a plain id of up to 64 characters, generated otherwise.

Every error answers `{"code": "...", "detail": "..."}`: match on `code` (for example `invalid_api_key`, `not_markdown`, `model_not_allowed`, `too_many_chunks`, `rate_limited`, `provider_unavailable`), since `detail` is a message in English that may change.

JSON responses name the prompt that produced them in `prompt` (`enhance/v2`, `translate/v1`; `null` without enhancement). Prompts are Jinja templates in `apps/server/src/prompts/<name>/<version>/`: a change of wording is a new version.

JSON responses carry the tokens the request spent in `usage` (`prompt_tokens`, `completion_tokens`, `total_tokens`), also logged once per request.

## Development

```sh
make setup
make lint
make test
```

`make setup` also installs the git hooks of `.pre-commit-config.yaml` (Ruff, file checks, gitleaks) with `uvx pre-commit install`. `make upgrade` runs `uv lock --upgrade`; Renovate does the same every week. `make eval` runs the enhancement prompt on the documents of `apps/server/evals/docs/` with the LLM of `.env` (or of the environment when there is no `.env`) and checks that fences, frontmatter, sections and containers come back unchanged; then summarizes each one (`key_points`) and checks the summary is shorter than its source and that every point cites a section the source has; then rewrites each one (`plain` tone) and checks that fences, frontmatter and sections come back unchanged; then extracts the limits of `en-configuration.md` against a JSON Schema and checks the value validates and names only variables the document has. `evals/chunks.py` checks, without an LLM, that chunking those documents cuts no code fence; `make test` runs it. `make help` lists every target. `make lint` runs Ruff (rules in `apps/server/pyproject.toml`), mypy and import-linter, which keeps `apps/server/src/domain` free of FastAPI, httpx, openai and the rest of `src`. `make test` fails when coverage of `apps/server/src` drops under 85%. Pull requests run lint, type check, tests, a build and Trivy scan of the prod image (failing on fixable `CRITICAL` or `HIGH` findings), a gitleaks secret scan of their commits, and a dependency audit (`pip-audit` on the locked runtime dependencies) in CI; the audit also runs every Monday. CodeQL (default setup) scans Python and the workflows.

On a pull request that changes the prompts (`apps/server/src/prompts/`), the code that loads them or picks their version (`src/services/prompts.py`, `vitepress.py`, `translate.py`, `src/processors/`) or `apps/server/evals/`, the `Prompt evaluation` workflow (`.github/workflows/prompt-eval.yaml`) runs `make eval` with the repository secret `OPENAI_API_KEY` and the repository variables `OPENAI_MODEL` and, optionally, `OPENAI_BASE_URL` (Settings → Secrets and variables → Actions). It runs for this repository's branches only: a fork's pull request gets no secrets, and its prompts are evaluated once a maintainer's branch carries them. It can also be started by hand (`workflow_dispatch`).

## Security and limits

- **Authentication**: every route that reaches the LLM requires one of `API_KEYS` in `X-API-Key`; `ENV=prod` refuses to start without one.
- **Limits**: uploads above `MAX_UPLOAD_BYTES` and documents above `MAX_CONTENT_CHARS` get `413`; so does a document needing more than `MAX_CHUNKS_PER_REQUEST` LLM calls, before any call. A job's document above `MAX_CONTENT_CHARS` fails it with `document_too_large`; `MAX_CHUNKS_PER_REQUEST` does not bound a job. Each key gets `RATE_LIMIT_PER_MINUTE` requests a minute on the LLM routes and on new uploads and jobs, then `429`.
- **Data sent out**: the text of the documents you enhance or translate goes to the endpoint of `OPENAI_BASE_URL`, whose retention policy applies.
- **Data kept**: uploaded documents (`POST /documents`), job outputs and the job database stay under `DATA_DIR` for `RETENTION_DAYS` (7 by default), then the hourly purge deletes them. The other routes keep nothing: documents and results stay in memory for the request. Logs hold sizes, counts and request ids, never content or keys.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## License

MIT — see [LICENSE](LICENSE).
