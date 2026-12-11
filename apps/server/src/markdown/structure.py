"""The structure of a Markdown text: line endings and fenced code.

Imports nothing from the rest of the server but the domain, so an extractor
reading Markdown loads no LLM SDK, web framework or telemetry.
"""

import re


def normalize_newlines(content: str) -> str:
    """CRLF and CR line endings become LF: blocks and chunks split at blank lines."""
    return content.replace("\r\n", "\n").replace("\r", "\n")


# A fence line, at any indentation.
FENCE = re.compile(r"\s*(`{3,}|~{3,})")


def code_flags(
    lines: list[str], opened: str | None = None
) -> tuple[list[bool], str | None]:
    """Which lines are fenced code, and the fence still open after them.

    A fence counts at any indentation: one under a nested list item sits 4
    spaces or more in. A fence closes only on the character that opened it, at
    least as many times and with nothing else on the line: a ``` example
    inside a ~~~ or ```` block stays code.
    """
    flags = []
    for line in lines:
        match = FENCE.match(line)
        if opened is None:
            if match:
                opened = match.group(1)
            flags.append(opened is not None)
            continue
        flags.append(True)
        marker = match.group(1) if match else ""
        if (
            marker[:1] == opened[0]
            and len(marker) >= len(opened)
            and line.strip() == marker
        ):
            opened = None
    return flags, opened


def code_lines(lines: list[str]) -> list[bool]:
    """Which lines belong to fenced code, their fence lines included."""
    return code_flags(lines)[0]
