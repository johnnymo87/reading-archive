from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

# Front-matter field order. ``content_sha256`` is derived, never stored-then-trusted.
FIELDS = ("key", "source", "url", "title", "author", "published", "audience", "origin", "fetched_at")


@dataclass(frozen=True)
class Document:
    """One archived piece of writing.

    ``key`` is the stable identity (``substack:<publication_id>:<post_id>``, or a canonical URL
    for non-Substack sources); ``url`` is an attribute and may change. ``published`` is an ISO
    date (``YYYY-MM-DD``) or ``""`` if unknown. ``audience`` is ``everyone``, ``only_subscribers``,
    ``only_paid``, ``founding`` or ``unknown``. ``body`` is markdown; empty for a document we know
    exists but could not read (paywalled).
    """

    key: str
    source: str
    url: str
    title: str
    author: str
    published: str
    audience: str
    origin: str
    fetched_at: str
    body: str = field(repr=False)

    @property
    def content_sha256(self) -> str:
        h = hashlib.sha256()
        for name in ("url", "title", "author", "published", "audience", "body"):
            h.update(getattr(self, name).encode())
            h.update(b"\0")
        return h.hexdigest()
