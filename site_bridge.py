"""
Bridge user-site and system-Python site-packages into sys.path when running
under an isolated interpreter (typically `uvx python ...`).

Some MCP clients - Qwen Studio in particular - launch the server via uvx,
which spawns a cached uv-managed interpreter that does not share the user's
site-packages. Packages installed for the regular `python` interpreter (PIL,
fastmcp, requests, ...) are invisible until we add the matching site-packages
directories.

The mask_server already used a minimal version of this. The Pillow regression
the user hit is the same root cause, extended to Windows system-Python paths
(C:\\PythonXY\\Lib\\site-packages and C:\\Program Files\\PythonXY\\...).

Public API:
    bridge_user_site() -> list[str]    # paths added (for logging)

Call this at module-import time, before any third-party import, in any script
that may be launched via `uvx python <script>`.
"""
from __future__ import annotations

import os
import site
import sys
from pathlib import Path
from typing import List


def _candidate_site_paths() -> List[Path]:
    """Enumerate plausible site-packages directories on the host."""
    out: List[Path] = []
    ver = f"Python{sys.version_info.major}{sys.version_info.minor}"
    vmm = f"{sys.version_info.major}.{sys.version_info.minor}"

    # 1. Standard user-site (works on every OS).
    try:
        out.append(Path(site.getusersitepackages()))
    except Exception:
        pass

    # 2. Windows %APPDATA%\Python\PythonXY\site-packages (per-user pip install).
    appdata = os.environ.get("APPDATA")
    if appdata:
        out.append(Path(appdata) / "Python" / ver / "site-packages")

    # 3. Windows system-Python install paths. Cover the two common roots
    #    (per-user and per-machine) and a couple of common drives.
    if os.name == "nt":
        for drive in ("C:", "D:"):
            for root in (
                f"{drive}\\{ver}\\Lib\\site-packages",
                f"{drive}\\Program Files\\{ver}\\Lib\\site-packages",
                f"{drive}\\Program Files (x86)\\{ver}\\Lib\\site-packages",
            ):
                out.append(Path(root))
        # python.org installer default
        localappdata = os.environ.get("LOCALAPPDATA")
        if localappdata:
            out.append(Path(localappdata) / "Programs" / "Python" / ver / "Lib" / "site-packages")

    # 4. POSIX system Python paths.
    if os.name == "posix":
        for root in (
            f"/usr/lib/python{vmm}/site-packages",
            f"/usr/lib/python{vmm}/dist-packages",
            f"/usr/local/lib/python{vmm}/site-packages",
            f"/usr/local/lib/python{vmm}/dist-packages",
            f"/opt/homebrew/lib/python{vmm}/site-packages",
            f"/Library/Frameworks/Python.framework/Versions/{vmm}/lib/python{vmm}/site-packages",
        ):
            out.append(Path(root))

    return out


def bridge_user_site() -> List[str]:
    """Add every existing candidate site-packages directory to sys.path.

    Returns the list of paths actually added (string form). Safe to call
    repeatedly; each path is added at most once.
    """
    added: List[str] = []
    seen = set(sys.path)
    for candidate in _candidate_site_paths():
        path_str = str(candidate)
        if path_str in seen:
            continue
        if not candidate.exists():
            continue
        try:
            site.addsitedir(path_str)
        except Exception:
            continue
        added.append(path_str)
        seen.add(path_str)
        # pywin32 DLL search path
        pywin32_dlls = candidate / "pywin32_system32"
        if pywin32_dlls.exists() and hasattr(os, "add_dll_directory"):
            try:
                os.add_dll_directory(str(pywin32_dlls))
            except OSError:
                pass
    return added
