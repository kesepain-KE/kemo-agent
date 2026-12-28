"""Compatibility facade for conversation callers; rules live in run.tools."""
from __future__ import annotations

from run.tools import (
    batch_admission as batch_admission,
    batch_can_admit_independently as batch_can_admit_independently,
    is_independent_read_only_call as is_independent_read_only_call,
)
