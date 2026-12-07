# doc-to-llm

[![CI/CD](https://img.shields.io/github/actions/workflow/status/KevinDeBenedetti/doc-to-llm/ci.yaml?style=for-the-badge&label=CI%2FCD)](https://github.com/KevinDeBenedetti/doc-to-llm/actions/workflows/ci.yaml) [![License](https://img.shields.io/github/license/KevinDeBenedetti/doc-to-llm?style=for-the-badge)](LICENSE)

> A FastAPI service that cleans, enhances and translates VitePress Markdown documentation with an OpenAI-compatible LLM.

## Features

- Formats VitePress Markdown: frontmatter defaults, container titles, `.md` internal links, a table of contents
- Rewrites documentation with an LLM, chunk by chunk (cut at headings, never inside a code block), and reports truncated replies as warnings
- Translates Markdown files between languages chunk by chunk, keeping their structure and reporting truncated replies as warnings
- Returns JSON, raw Markdown, or NDJSON progress events (`/stream` routes)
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
| `FORWARDED_ALLOW_IPS` | no   | Proxy addresses the prod image trusts for `X-Forwarded-*` (default `127.0.0.1`) |
| `CORS_ORIGINS`    | no       | Comma-separated browser origins allowed to call the API; empty (default) turns CORS off, `*` is refused |
| `MAX_UPLOAD_BYTES` | no      | Largest upload, in bytes (default 10 MiB); larger ones get `413` |
| `MAX_CONTENT_CHARS` | no     | Largest document, in characters (default 200,000); a longer upload gets `413`, a longer JSON `content` gets `422` |
| `ALLOWED_MODELS`  | no       | Comma-separated models a translation may pick in `model_name`, besides the configured model (`OPENAI_MODEL` or `OPENAI_LLM_MODEL`); any other gets `400` |
| `MAX_CHUNKS_PER_REQUEST` | no | Most pieces of 3,000 characters one request sends to the LLM (default 50); more gets `413` before any LLM call |
| `RATE_LIMIT_PER_MINUTE` | no  | Requests per minute and per API key on `/format` and `/translate-file` (default 10, `0` turns it off); more gets `429` with `Retry-After`. Counted per server process: limit at the reverse proxy too |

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
| `GET /healthz`                | Liveness check: no key, no LLM call               |
| `GET /readyz`                 | Readiness check: no key; `503` until the app has started, then `200` with the provider status, checked at most every 30 s |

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

`make setup` also installs the git hooks of `.pre-commit-config.yaml` (Ruff, file checks, gitleaks) with `uvx pre-commit install`. `make upgrade` runs `uv lock --upgrade`; Renovate does the same every week. `make eval` runs the enhancement prompt on the documents of `apps/server/evals/docs/` with the LLM of `.env` and checks that fences, frontmatter, sections and containers come back unchanged. `make help` lists every target. `make lint` runs Ruff (rules in `apps/server/pyproject.toml`), mypy and import-linter, which keeps `apps/server/src/domain` free of FastAPI, httpx, openai and the rest of `src`. `make test` fails when coverage of `apps/server/src` drops under 85%. Pull requests run lint, type check, tests, a build and Trivy scan of the prod image (failing on fixable `CRITICAL` or `HIGH` findings), a gitleaks secret scan of their commits, and a dependency audit (`pip-audit` on the locked runtime dependencies) in CI; the audit also runs every Monday. CodeQL (default setup) scans Python and the workflows.

## Security and limits

- **Authentication**: every route that reaches the LLM requires one of `API_KEYS` in `X-API-Key`; `ENV=prod` refuses to start without one.
- **Limits**: uploads above `MAX_UPLOAD_BYTES` and documents above `MAX_CONTENT_CHARS` get `413`; so does a document needing more than `MAX_CHUNKS_PER_REQUEST` LLM calls, before any call. Each key gets `RATE_LIMIT_PER_MINUTE` requests a minute on the LLM routes, then `429`.
- **Data sent out**: the text of the documents you enhance or translate goes to the endpoint of `OPENAI_BASE_URL`, whose retention policy applies.
- **Data kept**: none. Documents and results stay in memory for the request; logs hold sizes, counts and request ids, never content or keys.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## License

MIT — see [LICENSE](LICENSE).
