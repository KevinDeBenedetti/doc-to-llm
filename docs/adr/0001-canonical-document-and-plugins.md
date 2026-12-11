---
title: 1. Every format goes through one canonical Document, with plugins at the edges
---

# 1. Every format goes through one canonical Document, with plugins at the edges

## Context

The service handles UTF-8 Markdown only, and each operation (VitePress formatting, AI enhancement, translation) is a separate flow with its own route, service and response shape. The roadmap ([#91](https://github.com/KevinDeBenedetti/doc-to-llm/issues/91)) adds input formats (PDF, Office, HTML, images), processing steps (summary, rewrite, structured extraction) and output formats (DOCX, PDF, JSON). Wired as they are, each format would multiply the routes, and each new step would have to handle each format.

The alternatives considered:

- **Keep one flow per operation**, adding formats inside each. Cheapest today; every new step costs one change per format, and every format one change per step.
- **Convert everything to Markdown** at the edge and keep Markdown strings inside. Simple, but it loses what Markdown cannot hold (page numbers for citations, table cells, image positions), which the extraction and RAG steps need.
- **One canonical `Document`** (source, metadata, ordered blocks with their provenance) between extractors, processors and exporters.

## Decision

Every input is extracted into one canonical `Document`; processing steps take a `Document` and produce an `Artifact`; exporters write an artifact out in one format. `Extractor`, `Processor` and `Exporter` are ports (`typing.Protocol`), implemented by plugins listed in one registry (see the amendment below). The domain imports no web framework, HTTP client or LLM SDK. A pipeline is a declarative, validated list of steps and exports.

The current behavior becomes plugins without changing the public routes: a `markdown` extractor, `vitepress-format`, `enhance` and `translate` processors, and a `vitepress` exporter ([#84](https://github.com/KevinDeBenedetti/doc-to-llm/issues/84)).

## Consequences

- A new format is one extractor or one exporter, and every processor works on it at once; a new processor works on every format.
- The `Document` model becomes the contract every plugin depends on: changing it is costly, so it starts small (the blocks defined in the repository's `GLOSSARY.md`) and grows by optional fields.
- Markdown-specific steps (VitePress containers, frontmatter) must go through `Document.to_markdown()` or keep raw Markdown blocks, which adds a conversion the current code does not have.
- Long pipelines lead to background jobs ([#86](https://github.com/KevinDeBenedetti/doc-to-llm/issues/86)): the request/response routes stay for short documents.

## Amendment: an in-code registry first

Plugins were to register through `entry_points`, but the server is not an installable package (`apps/server/pyproject.toml` has no build system), and every plugin ships with it. The built-in plugins are therefore listed in code, in `src/core/plugins.py`, which `GET /capabilities` reads ([#111](https://github.com/KevinDeBenedetti/doc-to-llm/issues/111)). Discovery through `entry_points` comes when a plugin ships outside the repository: then the registry also reads them, and the ports do not change.

## Amendment: a step keeps what its input knew

ADR 1 chose a canonical `Document` over Markdown strings because Markdown loses page numbers, table cells and image positions. The first processors still pass through Markdown between steps: `vitepress-format`, `enhance`, `translate`, `rewrite` and `summarize` rebuild their output with `markdown_document`, which sets every block's `page` to none and the metadata to `{}`. A PDF translated, then summarized, can cite no page; a DOCX export after `rewrite` loses its title and language.

A step that turns a document into a document therefore carries over what its input knew:

- **Metadata**: the input's `metadata`, unchanged except for the keys the step's work changes (`translate` sets `language` to the target language).
- **Blocks it leaves alone**: unchanged, `page` and `bbox` included.
- **A block it rewrites into one block**: keeps `page` and drops `bbox`, which outlines the original text.
- **A chunk it rewrites**: when the output has as many blocks as the chunk, of the same kinds, each output block takes the `page` of the matching input block; otherwise every output block takes the chunk's page span, `page` to the optional `page_end`.
- **Identity**: the output is a new `Document`, with a new `id` and the input's `source`.

These rules bind the steps that rewrite their input: `vitepress-format`, `enhance`, `translate` and `rewrite`. `summarize`, whose output has a new structure, carries over the metadata only; its points cite pages and sections through their own fields, which these rules keep available when it runs after another step.
