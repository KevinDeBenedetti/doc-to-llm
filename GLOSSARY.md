# Glossary

Terms of doc-to-llm, after the design of [ADR 1](docs/adr/0001-canonical-document-and-plugins.md). The pipeline terms (Document, Block, Extractor, Processor, Exporter, Artifact, Pipeline) are defined in `apps/server/src/domain`; jobs in `apps/server/src/services/jobs.py`.

## Document

The content a caller sends, as one unit: the `/format` and `/translate-file` routes take a UTF-8 Markdown text, and `POST /documents` keeps the file of a document for jobs, which extract it each time they run; `Document` (`src/domain/document.py`) is the canonical form any input is extracted into (a source, metadata and blocks).

_Avoid_: file (the upload is a file; the document is its content), page (a page is part of a document).

## Block

One structural element of a document, in reading order: a heading, paragraph, list, table, code block, image or formula, with where it came from (a page, or a page range).

_Avoid_: chunk (a chunk is cut to a size, a block follows the document's structure), node.

## Chunk

A piece of a document cut to a size, without overlap. `enhance`, `translate`, `rewrite`, `summarize` and `extract` cut chunks that fit one LLM call and join their results back in order. The `chunk` processor cuts the document by its structure into chunks of at most `max_chars` characters, as data for the steps that work on pieces (a summary, retrieval); they describe the document as it was at that step. Neither cuts a fenced code block or a table.

_Avoid_: block, part, section (a section is a heading and its content, which can span several chunks).

## Pipeline

The ordered steps one request or job runs on a document: a list of processors followed by exporters (`PipelineSpec`, `src/domain/pipeline.py`). The `/format` routes run cleaning (`vitepress-format`), then enhancement (`enhance`); `/translate-file` runs `translate`; a job runs the pipeline its caller sends.

_Avoid_: flow, workflow, chain.

## Extractor

What reads an input format into a document, such as Markdown, PDF or DOCX. Not the `extract` processor, which turns a document into a value matching a JSON Schema.

_Avoid_: parser, loader, reader.

## Processor

One step of a pipeline that turns a document into an artifact, such as formatting, enhancement, translation or a summary.

_Avoid_: service (a service is a code module), plugin (any extension point is a plugin: extractors and exporters too).

## Exporter

What writes an artifact out in one format, such as Markdown, JSON or DOCX.

_Avoid_: renderer, writer.

## Artifact

What a processor produces: a new document, or a derived result such as a summary or extracted fields.

_Avoid_: output (an output is an exporter's bytes), result.

## Job

A pipeline run in the background on an uploaded document (`POST /jobs`), with an id the caller polls (`GET /jobs/{id}`) or follows (`GET /jobs/{id}/events`) until it has succeeded or failed, instead of waiting on the request. It belongs to the API key that started it.

_Avoid_: task, request (a request may start a job; it is not one).

## Job event

A progress event a step of a job emitted (`status`, `progress`, `message`), stored with its number in the job so a caller following it resumes after the last one it got. The stream of a job's events ends with its final status.

_Avoid_: log (a job event is meant for the caller, not for operators), message.

## Warning

A problem the pipeline worked around without failing, reported with the result: a chunk whose LLM reply was cut, failed or broke its structure (a rewrite changing its code blocks or headings) and kept its original text, a summary citation the source does not have, or an enhancement skipped because the provider was unavailable.

_Avoid_: error (an error fails the request and answers with a `code`).
