"""Walk source only; prune private, generated and inaccessible trees before descent."""
from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path


def _fail(error: OSError) -> None:
    raise error


def source_files(root: Path, excluded: set[str], *, at_root: set[str] | None = None) -> Iterator[Path]:
    for directory, dirs, files in os.walk(root, onerror=_fail):
        folder = Path(directory)
        skip = excluded | (at_root or set()) if folder == root else excluded
        dirs[:] = [name for name in dirs if name not in skip]
        if dirs and len(folder.relative_to(root).parts) >= 24:
            raise ValueError(f"Unexpected source depth: {folder}")
        for name in files:
            if name not in skip:
                yield folder / name
