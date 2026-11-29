import logging
import re
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from src.core.config import settings
from src.services.concurrency import map_bounded
from src.services.openai import OpenAIService, ProviderUnavailable, is_systemic
from src.services.prompts import fence, load_prompt
from src.services.usage import TokenUsage

logger = logging.getLogger(__name__)

# Size of the pieces sent to the AI, in characters. No overlap: each piece is
# rewritten on its own and the results are joined, so shared text would repeat.
CHUNK_SIZE = 3000
MAX_TOKENS = 4000

ENHANCE_PROMPT = load_prompt("enhance", "v1")


def extract_sections(content: str) -> list[str]:
    """Extract the Markdown headings, without their `#` markers."""
    sections = []
    for line in content.split("\n"):
        if line.startswith("#"):
            section = line.lstrip("#").strip()
            if section:
                sections.append(section)
    return sections


# Default titles of the VitePress containers, by language; English otherwise.
CONTAINER_TITLES = {
    "fr": {
        "tip": "Conseil",
        "warning": "Attention",
        "danger": "Important",
        "info": "Information",
        "details": "Détails",
    },
    "en": {
        "tip": "Tip",
        "warning": "Warning",
        "danger": "Danger",
        "info": "Info",
        "details": "Details",
    },
}
DEFAULT_LANGUAGE = "fr"


def container_titles(language: str) -> dict[str, str]:
    """The container titles of a language code, by its primary subtag."""
    return CONTAINER_TITLES.get(language.split("-")[0], CONTAINER_TITLES["en"])


# Added to every document: to its frontmatter, or in a new one when it has none.
FRONTMATTER_DEFAULTS = {"outline": "deep", "lastUpdated": "true", "editLink": "true"}


def split_frontmatter(lines: list[str]) -> tuple[list[str] | None, list[str]]:
    """Split a leading YAML frontmatter block from the body.

    Only a `---` on the first line opens frontmatter, and the next `---` closes
    it. Returns (frontmatter lines between the delimiters, body lines), or
    (None, lines) when there is no complete frontmatter block.
    """
    if not lines or lines[0].strip() != "---":
        return None, lines
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return lines[1:i], lines[i + 1 :]
    return None, lines


def format_frontmatter(frontmatter: list[str]) -> list[str]:
    """Add the VitePress metadata the frontmatter is missing."""
    keys = {line.split(":", 1)[0].strip() for line in frontmatter if ":" in line}
    added = [
        f"{key}: {value}"
        for key, value in FRONTMATTER_DEFAULTS.items()
        if key not in keys
    ]
    return ["---", *frontmatter, *added, "---"]


def format_container(line: str, language: str = DEFAULT_LANGUAGE) -> str:
    """Give a VitePress container without a custom title a default one."""
    titles = container_titles(language)
    parts = line.strip().split(" ")
    if parts[0] == ":::" and len(parts) == 2 and parts[1] in titles:
        return f"::: {parts[1]} {titles[parts[1]]}"
    return line


# Link text holds no brackets and targets no parentheses: each match attempt
# stops at the next one, which keeps the scan linear on any input.
LINK_PATTERN = re.compile(r"(?<!!)\[([^\[\]]*)\]\(([^()\s]+)\)")


def to_internal_page_link(target: str) -> str:
    """Add `.md` to a link to another page; leave every other target as is."""
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or not parts.path:
        return target
    last_segment = parts.path.rsplit("/", 1)[-1]
    if not last_segment or "." in last_segment:
        return target
    return urlunsplit(parts._replace(path=f"{parts.path}.md"))


def rewrite_internal_links(line: str) -> str:
    """Point internal page links at their `.md` file, skipping image embeds."""
    return LINK_PATTERN.sub(
        lambda m: f"[{m.group(1)}]({to_internal_page_link(m.group(2))})", line
    )


def format_line(line: str, language: str = DEFAULT_LANGUAGE) -> str:
    """Apply the body formatting rules to one line."""
    if line.strip().startswith("::: "):
        line = format_container(line, language)
    return rewrite_internal_links(line)


FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")


def code_lines(lines: list[str]) -> list[bool]:
    """Which lines belong to fenced code, their fence lines included.

    A fence closes only on the character that opened it, at least as many
    times and with nothing else on the line: a ``` example inside a ~~~ or
    ```` block stays code.
    """
    flags = []
    opened: str | None = None
    for line in lines:
        match = FENCE.match(line)
        if opened is None:
            if match:
                opened = match.group(1)
            flags.append(opened is not None)
            continue
        flags.append(True)
        marker = match.group(1) if match else ""
        closes = (
            marker[:1] == opened[0]
            and len(marker) >= len(opened)
            and line.strip() == marker
        )
        if closes:
            opened = None
    return flags


def format_vitepress_markdown(content: str, language: str = DEFAULT_LANGUAGE) -> str:
    """Format VitePress Markdown while preserving its features."""
    frontmatter, body = split_frontmatter(content.split("\n"))
    formatted = format_frontmatter(frontmatter) if frontmatter is not None else []
    # Fenced code is example content: leave it exactly as written.
    for line, is_code in zip(body, code_lines(body), strict=True):
        formatted.append(line if is_code else format_line(line, language))
    return "\n".join(formatted)


def add_vitepress_utilities(content: str) -> str:
    """Add a default frontmatter and a table of contents when they are missing."""
    lines = content.split("\n")
    enhanced_lines = []
    has_frontmatter = False

    if lines and lines[0].strip() == "---":
        has_frontmatter = True

    # Add a minimal frontmatter when there is none
    if not has_frontmatter:
        enhanced_lines.extend([*format_frontmatter([]), ""])

    enhanced_lines.extend(lines)

    # Add a table of contents when there is none
    content_str = "\n".join(enhanced_lines)
    if "[[toc]]" not in content_str.lower():
        # Insert it after the first top-level heading
        for i, line in enumerate(enhanced_lines):
            if line.startswith("# ") and i > 0:
                enhanced_lines.insert(i + 1, "")
                enhanced_lines.insert(i + 2, "[[toc]]")
                enhanced_lines.insert(i + 3, "")
                break

    return "\n".join(enhanced_lines)


@dataclass
class FormatResult:
    formatted_content: str
    summary: str
    word_count: int
    sections: list[str]
    warnings: list[str] = field(default_factory=list)
    # A TokenUsage as a dict, so the result travels in the progress events.
    usage: dict[str, int] = field(default_factory=lambda: asdict(TokenUsage()))
    # The prompt that enhanced the document, `<name>/<version>`; None without AI.
    prompt: str | None = None


HEADING_LINE = re.compile(r"#{1,6} ")


def _blank_line_cuts(lines: list[str]) -> tuple[list[int], set[int]]:
    """Blank lines outside fenced code, and those of them before a heading."""
    cuts, before_heading = [], set()
    for i, (line, is_code) in enumerate(zip(lines, code_lines(lines), strict=True)):
        if not is_code and line == "":
            cuts.append(i)
            if i + 1 < len(lines) and HEADING_LINE.match(lines[i + 1]):
                before_heading.add(i)
    return cuts, before_heading


def _pieces(
    texts_before: list[int], start: int, end: int, cuts: list[int]
) -> list[range]:
    """Cut lines[start:end] at `cuts`, never leaving a piece without text.

    `texts_before[i]` counts the lines with text before line i, so checking a
    cut costs nothing however long the document.
    """
    pieces = []
    for cut in cuts:
        if not start <= cut < end:
            continue
        has_text_before = texts_before[cut] > texts_before[start]
        has_text_after = texts_before[end] > texts_before[cut + 1]
        if has_text_before and has_text_after:
            pieces.append(range(start, cut))
            start = cut + 1
    pieces.append(range(start, end))
    return pieces


def split_into_chunks(content: str) -> list[str]:
    """Split a document into the pieces sent to the AI, without overlap.

    Cuts fall on a blank line outside fenced code only: before a heading
    first, between paragraphs when a section is longer than CHUNK_SIZE. A
    fenced block is never cut, even when longer than CHUNK_SIZE. Each cut uses
    up one blank line, so `"\n\n".join(chunks)` gives back the document.
    """
    if not content.strip():
        return []
    lines = content.split("\n")
    cuts, before_heading = _blank_line_cuts(lines)
    texts_before = [0]
    for line in lines:
        texts_before.append(texts_before[-1] + bool(line.strip()))

    def text(piece: range) -> str:
        return "\n".join(lines[piece.start : piece.stop])

    pieces: list[range] = []
    for section in _pieces(texts_before, 0, len(lines), sorted(before_heading)):
        if len(text(section)) <= CHUNK_SIZE:
            pieces.append(section)
        else:
            pieces.extend(_pieces(texts_before, section.start, section.stop, cuts))

    # Pack consecutive pieces while they fit; each piece ends at a cut line.
    chunks: list[range] = []
    for piece in pieces:
        if chunks and len(text(range(chunks[-1].start, piece.stop))) <= CHUNK_SIZE:
            chunks[-1] = range(chunks[-1].start, piece.stop)
        else:
            chunks.append(piece)
    return [text(chunk) for chunk in chunks]


def clean_document(content: str, language: str = DEFAULT_LANGUAGE) -> str:
    """Apply the formatting rules and the VitePress utilities, without the AI."""
    return add_vitepress_utilities(format_vitepress_markdown(content, language))


def count_llm_chunks(
    content: str, clean: bool, enhance: bool, language: str = DEFAULT_LANGUAGE
) -> int:
    """Count the pieces the pipeline would send to the AI, calling nothing."""
    if not enhance:
        return 0
    return len(
        split_into_chunks(clean_document(content, language) if clean else content)
    )


async def enhance_chunk(
    service: OpenAIService,
    chunk: str,
    usage: TokenUsage,
    language: str = DEFAULT_LANGUAGE,
) -> str | None:
    """Rewrite one piece with the AI; None when the reply hit the token limit.

    The tokens the call spent are added to `usage`, truncated reply or not.
    """
    system, user = ENHANCE_PROMPT.render(language=language, document=fence(chunk))
    response = await service.chat_completion(
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        temperature=0.3,
        max_tokens=MAX_TOKENS,
    )
    spent = response.get("usage") or {}
    usage.add(spent.get("prompt_tokens"), spent.get("completion_tokens"))
    choice = response["choices"][0]
    if choice.get("finish_reason") == "length":
        return None
    return choice["message"]["content"].strip()


def _event(status: str, progress: float, message: str, **extra: Any) -> dict:
    return {"status": status, "progress": progress, "message": message, **extra}


def _preview(content: str) -> str:
    return content[:200] + "..." if len(content) > 200 else content


async def iter_format_document(
    service: OpenAIService,
    content: str,
    clean: bool = True,
    enhance: bool = True,
    language: str = DEFAULT_LANGUAGE,
) -> AsyncGenerator[dict]:
    """Run the format pipeline, yielding a progress event after each step.

    The last event has the status "completed" and carries the result. Every
    endpoint runs this one pipeline: the streaming ones forward the events, the
    others keep the result (see `format_document`).
    """
    model_name = settings.openai_model or "AI"
    warnings: list[str] = []
    usage = TokenUsage()
    yield _event("start", 0, f"Début du traitement du document avec {model_name}...")

    if clean:
        content = format_vitepress_markdown(content, language)
        yield _event(
            "vitepress_done",
            30,
            "Formatage VitePress terminé",
            content_preview=_preview(content),
        )
        content = add_vitepress_utilities(content)
        yield _event("utilities_done", 50, "Utilitaires VitePress ajoutés")

    if enhance:
        async for event in _iter_enhance(
            service, content, model_name, warnings, usage, language
        ):
            if "enhanced_content" in event:
                content = event["enhanced_content"]
            yield event

    yield _event("finalizing", 90, "Finalisation du document...")

    sections = extract_sections(content)
    word_count = len(content.split())
    result = FormatResult(
        formatted_content=content,
        summary=f"Document formaté avec {model_name}: {len(sections)} sections et {word_count} mots",
        word_count=word_count,
        sections=sections,
        warnings=warnings,
        usage=asdict(usage),
        prompt=ENHANCE_PROMPT.id if enhance else None,
    )
    yield _event(
        "completed", 100, "Traitement terminé avec succès", result=asdict(result)
    )


async def _iter_enhance(
    service: OpenAIService,
    content: str,
    model_name: str,
    warnings: list[str],
    usage: TokenUsage,
    language: str,
) -> AsyncGenerator[dict]:
    """Enhance the pieces, LLM_CONCURRENCY at a time; a piece that fails is kept.

    No health check first: an unreachable provider shows on the first call,
    which skips the pieces still pending.
    """
    yield _event("ai_starting", 60, f"Amélioration avec {model_name} en cours...")

    chunks = split_into_chunks(content)
    enhanced_chunks = list(chunks)
    done = 0
    outcomes = map_bounded(
        chunks,
        lambda chunk: enhance_chunk(service, chunk, usage, language),
        settings.llm_concurrency,
    )
    unavailable = 0
    # aclosing: leaving the loop early cancels the pending calls right away.
    async with aclosing(outcomes):
        async for outcome in outcomes:
            label = f"chunk {outcome.index + 1}/{len(chunks)}"
            error = outcome.error
            if error is not None and is_systemic(error):
                # Every other chunk would fail the same way (key, model…).
                logger.error("AI provider refused, enhancement stopped", exc_info=error)
                message = "Erreur du fournisseur AI, amélioration arrêtée"
                warnings.append(message)
                yield _event("ai_skipped", 85, message)
                break
            if isinstance(error, ProviderUnavailable):
                unavailable += 1
                logger.warning("AI service unavailable for %s", label, exc_info=error)
                warnings.append(
                    f"Service AI non disponible sur le {label}, contenu original conservé"
                )
            elif error is not None:
                logger.error("AI enhancement failed for %s", label, exc_info=error)
                warnings.append(f"Erreur AI sur le {label}, contenu original conservé")
            elif outcome.value is None:
                logger.warning("AI reply truncated by the token limit for %s", label)
                warnings.append(
                    f"Réponse AI tronquée (limite de tokens) sur le {label}, contenu original conservé"
                )
            else:
                enhanced_chunks[outcome.index] = outcome.value
            done += 1
            yield _event(
                "ai_processing",
                60 + (done / len(chunks)) * 25,
                f"Traitement {model_name}: {label}",
            )
    if chunks and unavailable == len(chunks):
        # Not one chunk got through: one warning says it all.
        message = "Service AI non disponible, amélioration ignorée"
        warnings[:] = [w for w in warnings if "non disponible sur le" not in w]
        warnings.append(message)
        yield _event("ai_skipped", 85, message)
    usage.log("Formatting", done, ENHANCE_PROMPT.id)

    yield _event(
        "ai_done",
        85,
        f"Amélioration {model_name} terminée",
        enhanced_content="\n\n".join(enhanced_chunks),
    )


async def format_document(
    service: OpenAIService,
    content: str,
    clean: bool = True,
    enhance: bool = True,
    language: str = DEFAULT_LANGUAGE,
) -> FormatResult:
    """Run the format pipeline and return its result."""
    async for event in iter_format_document(service, content, clean, enhance, language):
        if event["status"] == "completed":
            return FormatResult(**event["result"])
    raise RuntimeError("Format pipeline ended without a result")
