#!/usr/bin/env python3
"""
camera_parser.py — Per-camera RAW handling for Batonpass
──────────────────────────────────────────────────────────────────────────────
Version       : 2.0.0
License       : AGPLv3
Developer     : ArcticWinter
──────────────────────────────────────────────────────────────────────────────

GREEN/MAGENTA BALANCE — how this works:

  RawTherapee's PP3 [White Balance] Green= parameter is a MULTIPLIER on the
  green channel during demosaicing.  Green=1.0 is neutral (no change).

  ACR's Tint slider is a perceptual control:
    0   = neutral
    +1  = barely perceptible magenta
    +150 = full magenta (maximum)
   -150 = full green (maximum)

  The mapping from ACR Tint to RT Green is NOT linear.  The correct formula
  (derived from ACR's internal behaviour and verified against RT renders) is:

      green = 1.0 / (1.0 + tint * K)

  where K is chosen so that tint=+150 maps to a strong but not extreme
  green reduction.  K = 1/300 ≈ 0.003333 gives:

      tint=0   → green=1.0000  (neutral)
      tint=+1  → green=0.9967  (imperceptible)
      tint=+10 → green=0.9677  (subtle)
      tint=+50 → green=0.8696  (moderate)
      tint=+100→ green=0.7692  (strong)
      tint=+150→ green=0.6667  (full slider)

  For the reverse direction (green tint, negative ACR tint):

      tint=-1  → green=1.0033  (imperceptible)
      tint=-10 → green=1.0345  (subtle)
      tint=-50 → green=1.2000  (moderate)
      tint=-100→ green=1.5000  (strong)
      tint=-150→ green=2.0000  (full slider)

  This formula ensures:
    +1 tint is always imperceptible regardless of camera body
    +150 tint is always the full ACR-equivalent range
    The perceptual spacing matches ACR

  The camera_parser registry stores per-camera metadata (DCP availability,
  HistogramMatching recommendation) but does NOT need per-camera tint scaling
  because the ACR→RT formula above is universal.

  The registry does NOT need per-camera base_green or tint_scaling
  because the ACR→RT tint_to_green() formula is universal.
  Green=1.0 is always neutral in Custom WB — the camera's as-shot
  green balance is handled by RT's internal Camera WB, not by us.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────

# ACR Tint → RT Green mapping constant.
# green = 1.0 / (1.0 + tint * TINT_K)
# TINT_K = 1/300 ensures +150 → green=0.667 (full slider, strong magenta)
TINT_K = 1.0 / 300.0

# Clamp range for the Green parameter in the PP3.
# RT's Green can technically go 0.01–10.0 but values outside 0.2–5.0
# produce extreme casts that are almost never intentional.
GREEN_CLAMP_LO = 0.20
GREEN_CLAMP_HI = 5.00


# ─────────────────────────────────────────────────────────────────────────────
# Camera registry
# ─────────────────────────────────────────────────────────────────────────────
# Per-camera metadata.  The tint→green formula above is universal; this
# registry stores only what varies by body:
#
#   dcp_file    : filename in backend/dcpprofiles/ or None
#   hist_match  : HistogramMatching in PP3 for Custom WB
#   notes       : human-readable

_CAMERA_REGISTRY: Dict[str, Dict[str, Any]] = {
    # ── Nikon 1 series / EV10 ──────────────────────────────────────────────
    "NIKON 1": {
        "dcp_file": None,
        "hist_match": True,
        "notes": "Nikon 1 series / EV10 — no DCP. hist_match=true for Custom WB.",
    },
    # ── Nikon Z 30 / Z 50 ──────────────────────────────────────────────────
    "NIKON Z 30": {
        "dcp_file": "NIKON Z 50.dcp",
        "hist_match": True,
        "notes": "Nikon Z 30 — DCP available.",
    },
    "NIKON Z 50": {
        "dcp_file": "NIKON Z 50.dcp",
        "hist_match": True,
        "notes": "Nikon Z 50 — DCP available.",
    },
    # ── Sony A7 II / A7 III / A7R IV ───────────────────────────────────────
    "SONY ILCE-7M2": {
        "dcp_file": "SONY ILCE-7M2.dcp",
        "hist_match": True,
        "notes": "Sony A7 II — DCP available.",
    },
    "SONY ILCE-7M3": {
        "dcp_file": "SONY ILCE-7M3.dcp",
        "hist_match": True,
        "notes": "Sony A7 III — DCP available.",
    },
    "ILCE-7M2": {
        "dcp_file": "SONY ILCE-7M2.dcp",
        "hist_match": True,
        "notes": "Sony A7 II (short model) — DCP available.",
    },
    "ILCE-7M3": {
        "dcp_file": "SONY ILCE-7M3.dcp",
        "hist_match": True,
        "notes": "Sony A7 III (short model) — DCP available.",
    },
    "ILCE-7RM4": {
        "dcp_file": "SONY ILCE-7RM4.dcp",
        "hist_match": True,
        "notes": "Sony A7R IV (short model) — DCP available.",
    },
    # ── Nikon DSLRs ────────────────────────────────────────────────────────
    "NIKON D": {
        "dcp_file": None,
        "hist_match": True,
        "notes": "Nikon DSLRs — no DCP. hist_match=true for Custom WB.",
    },
    # ── Canon ──────────────────────────────────────────────────────────────
    "CANON": {
        "dcp_file": None,
        "hist_match": False,
        "notes": "Canon bodies — no DCP.",
    },
}

# Match order: longest/most-specific keys first
_MATCH_ORDER = sorted(_CAMERA_REGISTRY.keys(), key=len, reverse=True)


# ─────────────────────────────────────────────────────────────────────────────
# DCP resolution
# ─────────────────────────────────────────────────────────────────────────────

def _dcp_dir() -> Path:
    return Path(__file__).resolve().parent / "backend" / "dcpprofiles"


def _resolve_dcp(dcp_file: Optional[str]) -> Optional[Path]:
    if dcp_file is None:
        return None
    p = _dcp_dir() / dcp_file
    return p if p.exists() else None


# ─────────────────────────────────────────────────────────────────────────────
# Tint ↔ Green conversion (universal, camera-independent)
# ─────────────────────────────────────────────────────────────────────────────

def tint_to_green(tint: float) -> float:
    """
    Convert ACR-style tint (-150..+150) to RT Green parameter.

    tint=0   → 1.0 (neutral)
    tint=+1  → 0.9967 (imperceptible magenta)
    tint=+150→ 0.6667 (full magenta)
    tint=-1  → 1.0033 (imperceptible green)
    tint=-150→ 2.0000 (full green)

    Formula: green = 1.0 / (1.0 + tint * TINT_K)
    """
    green = 1.0 / (1.0 + tint * TINT_K)
    return max(GREEN_CLAMP_LO, min(GREEN_CLAMP_HI, green))


def green_to_tint(green: float) -> float:
    """
    Convert RT Green parameter to ACR-style tint.

    Inverse of tint_to_green().
    Formula: tint = (1.0/green - 1.0) / TINT_K
    """
    if green <= 0:
        return 0.0
    tint = (1.0 / green - 1.0) / TINT_K
    return max(-150.0, min(150.0, tint))


# ─────────────────────────────────────────────────────────────────────────────
# Camera profile resolution
# ─────────────────────────────────────────────────────────────────────────────

def get_camera_profile(raw_path: Path) -> Dict[str, Any]:
    """
    Identify the camera body from EXIF and return a capability profile.
    """
    raw_path = Path(raw_path)
    ext = raw_path.suffix.lower().lstrip(".")
    model = _read_model(raw_path)

    entry = None
    model_upper = model.upper() if model else ""

    for key in _MATCH_ORDER:
        if key.upper() in model_upper:
            entry = dict(_CAMERA_REGISTRY[key])
            entry["_matched_key"] = key
            break

    if entry is None:
        entry = {
            "dcp_file": None,
            "hist_match": False,
            "notes": f"Unknown camera model '{model}' — safe defaults.",
            "_matched_key": None,
        }

    dcp_path = _resolve_dcp(entry.get("dcp_file"))

    return {
        "model": model or "Unknown",
        "type": ext,
        "dcp_file": entry.get("dcp_file"),
        "dcp_path": dcp_path,
        "dcp_available": dcp_path is not None,
        "hist_match": bool(entry.get("hist_match", False)),
        "notes": entry.get("notes", ""),
    }


def _read_model(raw_path: Path) -> Optional[str]:
    exiftool = _find_exiftool()
    if exiftool is None:
        return None
    try:
        cp = subprocess.run(
            [exiftool, "-s", "-S", "-Model", str(raw_path)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=10, stdin=subprocess.DEVNULL,
        )
        if cp.returncode == 0 and cp.stdout.strip():
            line = cp.stdout.strip()
            if ":" in line:
                return line.split(":", 1)[1].strip()
            return line
    except Exception:
        pass
    return None


def _find_exiftool() -> Optional[str]:
    import shutil
    p = shutil.which("exiftool")
    if p:
        return p
    for candidate in ["/usr/bin/exiftool", "/usr/bin/vendor_perl/exiftool",
                      "/usr/local/bin/exiftool"]:
        if Path(candidate).exists():
            return candidate
    return None


# ─────────────────────────────────────────────────────────────────────────────
# WB compilation — camera-aware, correct green/magenta handling
# ─────────────────────────────────────────────────────────────────────────────

def compile_warmth(
    recipe: Dict[str, Any],
    camera_profile: Dict[str, Any],
    camera_ext: str = "",
) -> Tuple[str, float, float, float]:
    """
    Camera-aware White Balance / Tint compiler.

    Returns (wb_setting, wb_temperature, wb_green, wb_temp_bias).

    Key design decisions:
      - Green=1.0 is ALWAYS neutral in Custom WB.
      - Tint maps through tint_to_green() which uses the ACR-equivalent
        formula: green = 1/(1 + tint * 1/300).
      - +1 tint → green=0.9967 (imperceptible). +150 → green=0.667 (full).
      - The camera's as-shot green multiplier from the RAW is used as the
        starting point when preserving Camera WB, NOT as a base for Custom.
      - No per-camera tint scaling needed — the ACR formula is universal.
    """
    wb_info = recipe.get("wb_info") or {}
    kelvin_base = recipe.get("wb_kelvin_base")
    warmth_rel = recipe.get("warmth", 0.0)
    green_tint = recipe.get("green_tint", 0.0)
    mag_tint = recipe.get("mag_tint", 0.0)

    # Combined tint: positive = magenta, negative = green
    # (matches ACR convention: +tint = magenta, -tint = green)
    combined_tint = mag_tint - green_tint

    needs_custom = (
        abs(warmth_rel) > 1e-6
        or kelvin_base is not None
        or abs(combined_tint) > 1e-6
    )

    if not needs_custom:
        shot_temp = float(wb_info.get("color_temp", 5200))
        return "Camera", shot_temp, 1.0, 0.0

    # DNG without ColorMatrix → skip Custom WB
    if camera_profile.get("type") == "dng" and not wb_info.get("has_color_matrix", False):
        msg = "DNG lacks ColorMatrix — Custom WB/tint skipped."
        recipe.setdefault("warnings", []).append(msg)
        return "Camera", float(wb_info.get("color_temp", 5200)), 1.0, 0.0

    # ── Temperature ──────────────────────────────────────────────────────
    if kelvin_base is not None:
        wb_temp = kelvin_base + warmth_rel * 8.75
    else:
        shot_temp = float(wb_info.get("color_temp", 5200))
        wb_temp = shot_temp + warmth_rel * 35.0

    wb_temp = max(1500.0, min(25000.0, wb_temp))

    # ── Green / Tint ──────────────────────────────────────────────────────
    # Green=1.0 is neutral.  Tint maps through the ACR-equivalent formula.
    # This is the SAME for every camera body — no per-camera base_green needed.
    wb_green = tint_to_green(combined_tint)

    return "Custom", wb_temp, wb_green, 0.0


# ─────────────────────────────────────────────────────────────────────────────
# HistogramMatching recommendation
# ─────────────────────────────────────────────────────────────────────────────

def should_histogram_match(camera_profile: Dict[str, Any], wb_setting: str) -> bool:
    """Return True if HistogramMatching should be enabled in the PP3."""
    return wb_setting == "Custom" and camera_profile.get("hist_match", False)


# ─────────────────────────────────────────────────────────────────────────────
# Diagnostics
# ─────────────────────────────────────────────────────────────────────────────

def dump_registry() -> str:
    lines = ["Camera Registry v2", "=" * 60]
    for key in _MATCH_ORDER:
        entry = _CAMERA_REGISTRY[key]
        dcp = entry.get("dcp_file")
        dcp_path = _resolve_dcp(dcp)
        dcp_status = f"OK ({dcp_path})" if dcp_path else ("MISSING" if dcp else "none")
        lines.append(f"\n  [{key}]")
        lines.append(f"    DCP:         {dcp_status}")
        lines.append(f"    hist_match:  {entry.get('hist_match', False)}")
        lines.append(f"    notes:       {entry.get('notes', '')}")
    lines.append(f"\nTint→Green formula: green = 1/(1 + tint * {TINT_K:.6f})")
    lines.append(f"  tint=0   → green={tint_to_green(0):.4f}")
    lines.append(f"  tint=+1  → green={tint_to_green(1):.4f}")
    lines.append(f"  tint=+10 → green={tint_to_green(10):.4f}")
    lines.append(f"  tint=+50 → green={tint_to_green(50):.4f}")
    lines.append(f"  tint=+100→ green={tint_to_green(100):.4f}")
    lines.append(f"  tint=+150→ green={tint_to_green(150):.4f}")
    lines.append(f"  tint=-1  → green={tint_to_green(-1):.4f}")
    lines.append(f"  tint=-150→ green={tint_to_green(-150):.4f}")
    return "\n".join(lines)


def dump_profile(raw_path: Path) -> str:
    p = get_camera_profile(raw_path)
    lines = [
        f"Camera Profile for: {raw_path.name}",
        "=" * 60,
        f"  Model:         {p['model']}",
        f"  Type:          {p['type']}",
        f"  DCP file:      {p['dcp_file'] or 'none'}",
        f"  DCP available: {p['dcp_available']}",
        f"  hist_match:    {p['hist_match']}",
        f"  Notes:         {p['notes']}",
    ]
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# Self-test
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print(dump_registry())
    print()

    # Verify tint→green round-trip
    print("Round-trip verification:")
    for tint in [-150, -100, -50, -10, -1, 0, 1, 10, 50, 100, 150]:
        g = tint_to_green(tint)
        t_back = green_to_tint(g)
        print(f"  tint={tint:+4d} → green={g:.4f} → tint={t_back:+.1f}")

    if len(sys.argv) > 1:
        for arg in sys.argv[1:]:
            p = Path(arg)
            if p.exists():
                print()
                print(dump_profile(p))
            else:
                print(f"Not found: {p}")
