"""Split a markdown document into searchable sections.

A section is the text under one h1-h4 heading (a Zvi roundup item is one ``####``). Sections
longer than ``window_words`` are cut into paragraph-aligned windows, because BM25 length
normalisation buries a relevant paragraph inside a 5,000-word headingless essay.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

WINDOW_WORDS = 400
_HEADING = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")


@dataclass(frozen=True)
class Section:
    heading: str
    text: str


def _raw_sections(md: str) -> list[tuple[str, list[str]]]:
    out: list[tuple[str, list[str]]] = [("", [])]
    in_fence = False
    for line in md.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
        m = None if in_fence else _HEADING.match(line)
        if m:
            out.append((m.group(2).strip(), []))
        else:
            out[-1][1].append(line)
    return out


def _windows(text: str, window_words: int) -> list[str]:
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    windows: list[str] = []
    cur: list[str] = []
    cur_n = 0
    for para in paras:
        words = para.split()
        if len(words) > window_words:  # a single giant paragraph: split into even pieces
            if cur:
                windows.append("\n\n".join(cur))
                cur, cur_n = [], 0
            pieces = -(-len(words) // window_words)
            size = -(-len(words) // pieces)
            windows += [" ".join(words[i : i + size]) for i in range(0, len(words), size)]
            continue
        n = len(words)
        if cur and cur_n + n > window_words:
            windows.append("\n\n".join(cur))
            cur, cur_n = [], 0
        if n:
            cur.append(para)
            cur_n += n
    if cur:
        windows.append("\n\n".join(cur))
    return windows


def split_sections(md: str, window_words: int = WINDOW_WORDS) -> list[Section]:
    sections: list[Section] = []
    for heading, lines in _raw_sections(md):
        text = "\n".join(lines).strip()
        if not text:
            continue
        for w in _windows(text, window_words):
            sections.append(Section(heading, w))
    return sections
