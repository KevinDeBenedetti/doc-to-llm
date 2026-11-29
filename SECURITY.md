# Security policy

## Supported versions

Only the latest commit of `main` is supported: fixes are not backported.

## Reporting a vulnerability

Report it privately, through GitHub's private vulnerability reporting: the **Report a vulnerability** button in the repository's **Security** tab. Do not open a public issue or pull request for it.

Include what is affected (route, file, version or commit), how to reproduce it, and its impact. You get an answer within a week.

## What data leaves the server

- **Document content goes to the LLM endpoint.** Every route under `/format` that enhances, and `/translate-file`, sends the uploaded text, in chunks, to the OpenAI-compatible endpoint set by `OPENAI_BASE_URL` (`api.openai.com` when empty). That provider's own retention policy applies to it.
- **Nothing is stored.** Documents and results live in memory for the duration of the request only; the service has no database and writes no upload to disk.
- **Logs hold no content.** Log lines carry sizes, counts, token usage, routes and request ids, never document text or API keys.

## Built-in protections

The API key, CORS, size, chunk and rate limits are described in the README's "Security and limits" section.
