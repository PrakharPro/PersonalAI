from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any

from .audit_ledger import (
    MAX_AUDIT_ENTRIES,
    MAX_OVERSIGHT_REPORTS,
    ShadeAuditLedger,
)
from .blackboard import (
    MAX_BLACKBOARD_ITEMS,
    VALID_BB_KINDS,
    VALID_BB_PRIORITIES,
    CelestiaBlackboard,
    _PRIO_RANK,
    _SOFT_CAP_ADVISORY_PREFIX,
    _emit_bus,
    _now_iso,
    _resolve_shade_token,
    _write_json_atomic,
)


def _load_parent_module() -> Any:
    mod_name = "core._celestia_autonomy_parent"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    parent_path = Path(__file__).resolve().parent.parent / "celestia_autonomy.py"
    spec = importlib.util.spec_from_file_location(mod_name, parent_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load {parent_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


_parent = _load_parent_module()
_pkg_globals = globals()
for _name, _val in vars(_parent).items():
    if _name.startswith("__") or _name in _pkg_globals:
        continue
    _pkg_globals[_name] = _val

__all__ = [
    "CelestiaBlackboard",
    "MAX_AUDIT_ENTRIES",
    "MAX_BLACKBOARD_ITEMS",
    "MAX_OVERSIGHT_REPORTS",
    "ShadeAuditLedger",
    "VALID_BB_KINDS",
    "VALID_BB_PRIORITIES",
]
