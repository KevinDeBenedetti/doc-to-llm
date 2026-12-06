# Glossary

Terms of doc-to-llm. Terms marked _(planned)_ belong to the design of [ADR 1](docs/adr/0001-canonical-document-and-plugins.md) and do not exist in the code yet. The pipeline terms (Document, Block, Extractor, Processor, Exporter, Artifact, Pipeline) are defined in `apps/server/src/domain`.

## Document

The content a caller sends, as one unit: today the routes take a UTF-8 Markdown text; `Document` (`src/domain/document.py`) is the canonical form any input is extracted into (a source, metadata and blocks).

_Avoid_: file (the upload is a file; the document is its content), page (a page is part of a document).

## Block

One structural element of a document, in reading order: a heading, paragraph, list, table, code block, image or formula, with where it came from (page).

_Avoid_: chunk (a chunk is cut for the LLM, a block follows the document's structure), node.

## Chunk

A piece of a document, cut to fit one LLM call. Chunks do not overlap; their results are joined back in order.

_Avoid_: block, part, section (a section is a heading and its content, which can span several chunks).

## Pipeline

The ordered steps one request runs on a document: a list of processors followed by exporters (`PipelineSpec`, `src/domain/pipeline.py`). The `/format` routes run cleaning (`vitepress-format`), then enhancement (`enhance`); `/translate-file` runs `translate`.

_Avoid_: flow, workflow, chain.

## Extractor

What reads an input format into a document, such as Markdown, PDF or DOCX.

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

## Job _(planned)_

A pipeline run in the background, with an id the caller polls or follows for progress, instead of waiting on the request.

_Avoid_: task, request (a request may start a job; it is not one).

## Warning

A problem the pipeline worked around without failing, reported with the result: a chunk whose LLM reply was cut or failed and kept its original text, or an enhancement skipped because the provider was unavailable.

_Avoid_: error (an error fails the request and answers with a `code`).
