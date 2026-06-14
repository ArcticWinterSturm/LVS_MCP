"""
Colour-module loader for Batonpass.

At runtime, scans the cwd for files named `color_<N>.py` (N a positive
integer) and imports the one with the lowest N. That module must expose:

    write_pp3(recipe: dict, pp3_path: Path, camera_ext: str) -> None
    sigmoid_was_consumed(recipe: dict) -> bool

If no `color_*.py` exists, get_writer() raises RuntimeError. There is no
fallback to a stable in-tree writer; the absence of a colour module is a
configuration error, not a soft-degrade case.

The intended deployment pattern is to keep more than one colour module at
the root and add a lower-numbered one to override the higher-numbered one:

    color_2.py        production renderer
    color_1.py        new build under test     (lowest N wins)

Moving the override into a non-cwd directory (the documented choice is
backend/) removes it from discovery and reverts to the production module.
"""
from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Optional


_FNAME_RE = re.compile(r"^color_(\d+)\.py$")


def _discover(search_dir: Path) -> Optional[str]:
    candidates = []
    try:
        for p in search_dir.iterdir():
            m = _FNAME_RE.match(p.name)
            if m and p.is_file():
                candidates.append((int(m.group(1)), p.stem))
    except OSError:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


def load_module(search_dir: Optional[Path] = None) -> ModuleType:
    """
    Import and return the lowest-numbered color_<N>.py from search_dir
    (default: directory of the calling photoedit.py / cwd fallback).
    """
    if search_dir is None:
        search_dir = Path(__file__).resolve().parent

    name = _discover(search_dir)
    if name is None:
        raise RuntimeError(
            f"No color_<N>.py module found in {search_dir}. "
            f"Drop color_2.py (or any color_<N>.py) into the directory."
        )

    if str(search_dir) not in sys.path:
        sys.path.insert(0, str(search_dir))

    module = importlib.import_module(name)

    for required in ("write_pp3", "sigmoid_was_consumed"):
        if not hasattr(module, required):
            raise RuntimeError(
                f"{name}.py is missing required symbol `{required}`. "
                f"Both write_pp3 and sigmoid_was_consumed must be defined."
            )
    return module


def loaded_module_name(search_dir: Optional[Path] = None) -> Optional[str]:
    """Discovery-only helper. Returns the module name that would be loaded,
    or None if none would. Does not import."""
    if search_dir is None:
        search_dir = Path(__file__).resolve().parent
    return _discover(search_dir)
