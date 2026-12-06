"""The domain core (ADR 1): documents, pipelines and the plugin ports.

It imports no web framework, HTTP client or LLM SDK, and nothing else from
src: `lint-imports` (pyproject.toml) checks it.
"""
