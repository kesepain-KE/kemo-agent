"""Shared discovery, validation and prompt collection for Sense and Expand."""

from .collect import Collected, Piece, Placed, collect
from .errors import ModuleError, ModuleSpecError
from .locate import Located, locate_modules
from .manifest import read_manifest, write_manifest
from .paths import module_path
from .spec import ModuleKind, ModuleSpec

__all__ = [
    "Collected",
    "Located",
    "ModuleError",
    "ModuleKind",
    "ModuleSpec",
    "ModuleSpecError",
    "Piece",
    "Placed",
    "collect",
    "locate_modules",
    "module_path",
    "read_manifest",
    "write_manifest",
]
