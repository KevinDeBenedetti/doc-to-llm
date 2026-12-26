# Security policy

## Supported versions

Only the latest commit of `main` is supported: fixes are not backported.

## Reporting a vulnerability

Report it privately, through GitHub's private vulnerability reporting: the **Report a vulnerability** button in the repository's **Security** tab. Do not open a public issue or pull request for it.

Include what is affected (route, file, version or commit), how to reproduce it, and its impact. You get an answer within a week.

## What data leaves the server

- **Document content goes to the LLM endpoint.** Every route under `/format` that enhances, `/translate-file`, and every job whose pipeline has an LLM step (`enhance`, `translate`, `summarize`, `rewrite`, `extract`) send the document's text, in chunks, to the OpenAI-compatible endpoint set by `OPENAI_BASE_URL` (`api.openai.com` when empty). That provider's own retention policy applies to it.
- **Files are read in a child process.** Each extraction runs in a process started for that file, with a memory and CPU limit, Python's sockets refused (defence in depth: C code and name lookups are not stopped, the deployment isolates the network), and a kill at `EXTRACTION_TIMEOUT_SECONDS`: a parser that crashes, hangs or eats memory fails that file's job (`extraction_failed`), not the API. Markdown of at most `MAX_CONTENT_CHARS` is the exception: the server's own parser, plain Python, reads it in the API process. The memory limit (`RLIMIT_AS`) holds on Linux; macOS does not enforce it.
- **ZIP-based files are checked before parsing.** A DOCX, PPTX or XLSX passes `check_zip` first (entry count, inflated size, a 100-to-1 compression ratio past 10 MiB, no absolute or `..` path), and its XML is parsed without resolving entities (no XXE: lxml with entity resolution off, and openpyxl streams sheets through defusedxml).
- **Uploads for jobs are stored on disk.** `POST /documents` writes the uploaded file, and each job its exports, under `DATA_DIR`, with a SQLite database of the documents and jobs, the API key that owns each as a SHA-256 digest. They are deleted `RETENTION_DAYS` (7 by default) after they were made or finished, by a purge at startup and every hour. The other routes keep documents and results in memory for the duration of the request only.
- **In production, only Caddy is reachable.** `docker-compose.prod.yml` publishes Caddy's ports alone: it terminates TLS for `SITE_ADDRESS`, refuses bodies over `MAX_REQUEST_BYTES` and adds the security headers; the API runs read-only, without capabilities, on a network it shares with Caddy only.
- **Logs hold no content.** Log lines carry sizes, counts, token usage, routes and request ids, never document text or API keys.

## Built-in protections

The API key, CORS, size, chunk and rate limits are described in the README's "Security and limits" section.
