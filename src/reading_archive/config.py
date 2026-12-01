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


R2_SECRET_FILES = {
    "account_id": ("RA_R2_ACCOUNT_ID", "/run/secrets/r2_account_id"),
    # sops-nix secrets (workstation hosts/devbox/configuration.nix), owner dev.
    "access_key_id": ("RA_R2_ACCESS_KEY_ID",
                      "/run/secrets/reading_archive_r2ro_access_key_id"),
    "secret_access_key": ("RA_R2_SECRET_ACCESS_KEY",
                          "/run/secrets/reading_archive_r2ro_secret_access_key"),
}


def r2_credentials(root: Path) -> dict[str, str] | None:
    """Read-only R2 credentials: env var, else file. ``None`` if any is unavailable."""
    out: dict[str, str] = {}
    for name, (env, path) in R2_SECRET_FILES.items():
        value = os.environ.get(env)
        if not value:
            f = Path(path.format(root=root))
            try:
                value = f.read_text().strip()
            except OSError:
                return None
        out[name] = value
    return out
