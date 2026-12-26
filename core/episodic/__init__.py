"""Episodic package shim with lazy parent loader to avoid circular imports with core.brain."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any

from . import rem_recall_surface
from .rem_recall_surface import (
    OPEN_LOOP_COOLDOWN_S,
    OPEN_LOOP_MAX_AGE_DAYS,
    OPEN_LOOP_MAX_SURFACES,
    OPEN_LOOP_TRUSTED_SOURCES,
    expire_stale_open_loops,
    format_open_loop_recall_line,
    merge_open_loop_lines,
    resolve_open_loop,
    select_next_open_loop_to_surface,
    surface_open_loop,
)

_PARENT_MODULE_NAME = "core._episodic_parent"


def _load_parent_module() -> Any:
    existing = sys.modules.get(_PARENT_MODULE_NAME)
    if existing is not None:
        return existing
    parent_path = Path(__file__).resolve().parent.parent / "episodic.py"
    spec = importlib.util.spec_from_file_location(_PARENT_MODULE_NAME, parent_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load {parent_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_PARENT_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def __getattr__(name: str) -> Any:
    parent = _load_parent_module()
    if hasattr(parent, name):
        val = getattr(parent, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    parent = _load_parent_module()
    return sorted(set(globals().keys()) | set(dir(parent)))


__all__ = [
    "OPEN_LOOP_COOLDOWN_S",
    "OPEN_LOOP_MAX_AGE_DAYS",
    "OPEN_LOOP_MAX_SURFACES",
    "OPEN_LOOP_TRUSTED_SOURCES",
    "expire_stale_open_loops",
    "format_open_loop_recall_line",
    "merge_open_loop_lines",
    "rem_recall_surface",
    "resolve_open_loop",
    "select_next_open_loop_to_surface",
    "surface_open_loop",
]
