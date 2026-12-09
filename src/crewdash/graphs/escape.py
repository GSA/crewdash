"""The one escaping function every Mermaid label passes through.

Labels come from untrusted ledgers, hook fields, and session data. The rules
follow ``x-crewdash-label-rules`` in contracts/graph.schema.json:

1. control, format, and line characters become spaces (labels are plain text);
2. the plain label is capped at ``MAX_LABEL_CHARS`` characters;
3. every character that has a meaning in Mermaid syntax, in Markdown, or in
   HTML is replaced by a look-alike that has none (``REPLACEMENTS``): quotes
   and backticks become ``'``, angle brackets ``‹ ›``, square and curly
   brackets ``( )``, and ``# % & ; | \\`` their full-width or plain stand-ins.

So no quote, bracket, pipe, semicolon, percent sign, number sign, ampersand,
angle bracket, backtick, or newline from data can reach Mermaid syntax:
``%%{init}%%``, ``click``, ``classDef``, ``style``, HTML, entities, and
Markdown in data all stay inert text. Every other printable character,
including letters of any script and the status glyphs, is kept as it is.

Streamlit's Mermaid shows ``#<codepoint>;`` entities as literal text, so the
look-alikes replace the entity coding the first version used (amended
2026-10-13).
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

REPLACEMENTS: Final[Mapping[str, str]] = MappingProxyType(
    {
        '"': "'",
        "`": "'",
        "<": "‹",  # single left-pointing angle quotation mark
        ">": "›",  # single right-pointing angle quotation mark
        "[": "(",
        "]": ")",
        "{": "(",
        "}": ")",
        "#": "＃",  # full-width number sign
        "%": "％",  # full-width percent sign
        "&": "＆",  # full-width ampersand
        ";": ",",
        "|": "¦",  # broken bar
        "\\": "/",
    }
)
"""Characters with a meaning in Mermaid, Markdown, or HTML, and their stand-ins."""
MAX_LABEL_CHARS: Final[int] = 80


def plain_label(text: object, max_chars: int = MAX_LABEL_CHARS) -> str:
    """Return ``text`` as plain text: one line, ``max_chars`` characters at most.

    Every character that is not printable (control, format, and line and
    paragraph separators) becomes a space.
    """
    return "".join(ch if ch.isprintable() else " " for ch in str(text)[:max_chars])


def escape_label(text: object, max_chars: int = MAX_LABEL_CHARS) -> str:
    """Return a label safe inside Mermaid syntax.

    The label is made plain and capped first, then every character in
    ``REPLACEMENTS`` is replaced, so the result holds none of them.
    """
    return "".join(REPLACEMENTS.get(ch, ch) for ch in plain_label(text, max_chars))
