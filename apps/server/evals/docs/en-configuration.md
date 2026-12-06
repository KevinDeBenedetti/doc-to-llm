---
title: Configuration
outline: deep
---

# Configuration

The service read all its settings from environment variables. With Docker Compose they comes from the `.env` file at the root of the repository, so copy the example file and fill it before the first start.

```sh
cp .env.example .env
make start
```

## LLM endpoint

`OPENAI_API_KEY` is the key of the endpoint and it is required. `OPENAI_BASE_URL` point to any OpenAI-compatible endpoint; when it is empty the service use `api.openai.com`. `OPENAI_MODEL` is the model for enhancement, and the default model for translation. When it is unset or empty, the service read `OPENAI_LLM_MODEL` instead.

```sh
OPENAI_API_KEY=your-key
OPENAI_BASE_URL=
OPENAI_MODEL=your-model
```

## Access to the API

Clients send one of the keys of `API_KEYS` in the `X-API-Key` header; the variable list them comma-separated when there is several. Without a valid key, the routes that format or translate a document answers `401`; the two health checks, `/healthz` and `/readyz`, needs no key. With `ENV=prod` the service refuse to start when `API_KEYS` is empty.

::: warning
Never commit the `.env` file: it hold the key of the LLM endpoint and the keys of your clients.
:::

## Limits

Each limit protect the LLM quota of whoever run the service. A request over a limit is refused before any call to the LLM.

| Variable | Default | Over the limit |
| --- | --- | --- |
| `MAX_UPLOAD_BYTES` | 10 MiB | `413` |
| `MAX_CONTENT_CHARS` | 200,000 characters | `413` for an upload, `422` for JSON content |
| `MAX_CHUNKS_PER_REQUEST` | 50 | `413` |
| `RATE_LIMIT_PER_MINUTE` | 10 per key | `429` with `Retry-After`; `0` turn it off |

## Calls to the LLM

`LLM_TIMEOUT_SECONDS` bound each call, 60 seconds by default, and `LLM_MAX_RETRIES` set how many time a failed call is retried, 2 by default. One request send at most `LLM_CONCURRENCY` chunks at once, 4 by default.

```sh
LLM_TIMEOUT_SECONDS=30
LLM_MAX_RETRIES=1
LLM_CONCURRENCY=2
```

## Models for translation

A translation can pick its model in `model_name`. `ALLOWED_MODELS` list the models it may pick, comma-separated, besides the configured model; any other model get a `400`.

## Browser access

`CORS_ORIGINS` list the browser origins allowed to call the API, comma-separated. It is empty by default, which turn CORS off, and `*` is refused.

## Logs

The logs are JSON lines on stdout. Set `LOG_FILE` to also write them in a file, rotated at 10 MiB with 3 backups.

## Production image

The prod image set `ENV=prod`. `WEB_CONCURRENCY` is the number of Uvicorn workers, 2 by default, and `FORWARDED_ALLOW_IPS` the address of the reverse proxy it trust for the `X-Forwarded-For` header, `127.0.0.1` by default. In the image the code is read-only for the service, and a `LOG_FILE` belong in `/var/log/doc-to-llm/`.
