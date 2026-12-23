"""Shared path-safety primitives for every workspace-adjacent file store.

upload_store.py, workspace_memory_store.py, and artifact_store.py each write
untrusted-name files under a directory they control. Before this module,
upload_store.py and workspace_memory_store.py each defined their own
byte-for-byte identical containment check; a third copy in artifact_store.py
would have made three implementations to keep in sync by hand instead of
one. Extracted here so all three (and any future store) share exactly one
implementation.
"""

from __future__ import annotations

import re
from pathlib import Path

_SAFE_FILENAME_PATTERN = re.compile(r"[^A-Za-z0-9._-]+")


def is_path_inside_directory(path: Path, directory: Path) -> bool:
    """True if `path` resolves to somewhere inside `directory`.

    Both arguments must already be resolved (absolute, symlinks followed)
    by the caller — this function only compares paths, it never touches
    the filesystem itself.
    """
    try:
        path.relative_to(directory)
    except ValueError:
        return False
    return True


def sanitize_filename(filename: str) -> str:
    """Reduce a client- or agent-supplied filename to a safe basename.

    Strips any directory components (including `..` traversal), leading
    dots (no hidden files), and replaces every character outside
    `[A-Za-z0-9._-]` with `_`. May return an empty string for a fully
    unsafe input (e.g. "..", "."); callers must treat that as rejected.
    """
    name = Path(filename).name
    name = name.strip().lstrip(".")
    name = _SAFE_FILENAME_PATTERN.sub("_", name)
    return name
