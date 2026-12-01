"""Where the archive lives, and the refusal to run anywhere else.

``/persist`` is a ``nofail`` mount on devbox. If it is not mounted, ``/persist/reading-archive``
does not exist and a naive ``mkdir -p`` would build a phantom archive on the root filesystem
that silently diverges from the real one. So nothing here ever creates the root: it must already
exist *and* contain the sentinel file.
"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_ROOT = "/persist/reading-archive"
SENTINEL_NAME = ".archive-root"


class ArchiveRootMissing(RuntimeError):
    pass


def archive_root() -> Path:
    root = Path(os.environ.get("READING_ARCHIVE_ROOT", DEFAULT_ROOT))
    if not (root / SENTINEL_NAME).is_file():
        raise ArchiveRootMissing(
            f"{root}/{SENTINEL_NAME} sentinel not found; refusing to run "
            "(is /persist mounted? create the sentinel only on the real archive root)"
        )
    return root
