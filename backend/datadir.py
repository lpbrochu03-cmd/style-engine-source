"""Where the databases live.

Locally that's next to the code, which is convenient and right. On a host it is
neither: the code directory is inside the container image, the image is replaced
on every deploy, and everything written into it goes with the old one. That
failure is quiet and total — the app comes back up looking healthy with an empty
database, and every license, profile and account is gone.

So the location is a setting, pointed at a mounted disk that outlives deploys:

    set STYLE_ENGINE_DATA_DIR=/data

Unset, nothing changes for a local install.
"""

from __future__ import annotations

import os
from pathlib import Path

HERE = Path(__file__).resolve().parent


def data_dir() -> Path:
    raw = (os.environ.get("STYLE_ENGINE_DATA_DIR") or "").strip()
    if not raw:
        return HERE
    path = Path(raw)
    # Created rather than required: a fresh volume is empty, and failing to boot
    # because a directory doesn't exist yet makes the first deploy a puzzle.
    path.mkdir(parents=True, exist_ok=True)
    return path


def db_path(name: str) -> Path:
    return data_dir() / name
