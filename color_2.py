"""
Adobe-profile colour rendering for Batonpass.

Replaces three things in the PP3 emitted by photoedit.write_pp3:

  [Color Management]  - forces an Adobe DCP for the four supported bodies
                        (Nikon Z 30, Sony A7 II / A7 III / A7R IV) and enables
                        the four DCP flags so RT replicates ACR rendering;
                        unknown cameras fall back to (camera) input plus the
                        bundled ACR base tone curve in [Exposure].Curve=.
  [HLRecovery]        - Method=Blend (less colour cast on recovered highlights).
  [Color Management]  - OutputProfile=RT_sRGB_gBT709 (matches Adobe sRGB gamma).

Also appends [RAW Bayer] with an ISO ladder:
  ISO <= 3200            amaze
  3200 < ISO <= 12800    amazevng4 (DualDemosaicContrast=15, CcSteps=1)
  ISO > 12800            lmmse (LMMSEIterations=4, CcSteps=2)

And nudges [Lab Adjustments].Chromaticity to 8 when ISO > 6400 and the recipe
left it at zero (high-ISO files lose chroma through the smoother demosaic).

The module exposes write_pp3(recipe, pp3_path, camera_ext) with the same
signature as photoedit.write_pp3 so it is a position-compatible substitute.
The recipe dict is read but not redefined; the slider grammar parsed by
photoedit.parse_edit_text is unchanged.

DCP files and the fallback curve live in backend/dcpprofiles/ relative to
this file. Moving this file into backend/ is the documented mechanism for
hot-swapping the renderer (photoedit.py and photo_server.py prefer the
lowest-numbered colour module they can import from cwd).
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import photoedit


_DCP_DIR = Path(__file__).resolve().parent / "backend" / "dcpprofiles"

_CAMERA_DCP: Dict[str, str] = {
    "NIKON Z 30":     "NIKON Z 50.dcp",
    "NIKON Z 50":     "NIKON Z 50.dcp",
    "SONY ILCE-7M2":  "SONY ILCE-7M2.dcp",
    "SONY ILCE-7M3":  "SONY ILCE-7M3.dcp",
    "SONY ILCE-7RM4": "SONY ILCE-7RM4.dcp",
    "ILCE-7M2":       "SONY ILCE-7M2.dcp",
    "ILCE-7M3":       "SONY ILCE-7M3.dcp",
    "ILCE-7RM4":      "SONY ILCE-7RM4.dcp",
}

_FALLBACK_CURVE = _DCP_DIR / "DCP_tone_curve.rtc"


# ---------------------------------------------------------------------------
# DCP / curve resolution
# ---------------------------------------------------------------------------

def _select_dcp(camera_model: str) -> Optional[Path]:
    if not camera_model:
        return None
    key = camera_model.strip().upper()
    fname = _CAMERA_DCP.get(key)
    if fname is None:
        for k, v in _CAMERA_DCP.items():
            if k in key:
                fname = v
                break
    if fname is None:
        return None
    p = _DCP_DIR / fname
    return p if p.exists() else None


def _load_fallback_curve_points() -> List[Tuple[float, float]]:
    if not _FALLBACK_CURVE.exists():
        return [(0.0, 0.0), (1.0, 1.0)]
    pts: List[Tuple[float, float]] = []
    try:
        for line in _FALLBACK_CURVE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or not line[0].isdigit():
                continue
            parts = line.split()
            if len(parts) >= 2:
                pts.append((float(parts[0]), float(parts[1])))
    except Exception:
        return [(0.0, 0.0), (1.0, 1.0)]
    return pts if len(pts) >= 2 else [(0.0, 0.0), (1.0, 1.0)]


# ---------------------------------------------------------------------------
# ISO ladder
# ---------------------------------------------------------------------------

def _iso(recipe: Dict[str, Any]) -> int:
    wb = recipe.get("wb_info") or {}
    val = wb.get("iso", 0)
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str):
        for tok in val.replace(",", " ").split():
            if tok.isdigit():
                return int(tok)
    return 0


def _bayer_block(iso: int) -> str:
    lines = ["[RAW Bayer]"]
    if iso <= 3200 or iso <= 0:
        lines += ["Method=amaze",
                  "DualDemosaicAutoContrast=false",
                  "DualDemosaicContrast=0",
                  "CcSteps=0"]
    elif iso <= 12800:
        lines += ["Method=amazevng4",
                  "DualDemosaicAutoContrast=false",
                  "DualDemosaicContrast=15",
                  "CcSteps=1"]
    else:
        lines += ["Method=lmmse",
                  "LMMSEIterations=4",
                  "DualDemosaicAutoContrast=false",
                  "DualDemosaicContrast=0",
                  "CcSteps=2"]
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Sigmoid synthesis (ImageMagick -sigmoidal-contrast -> RT spline)
# ---------------------------------------------------------------------------

def _sigmoid_points(contrast: float, midpoint: float = 0.5
                    ) -> List[Tuple[float, float]]:
    """
    ImageMagick formula at strength c (verified against IM 7.1 sample output):
        sigma(z) = 1 / (1 + exp(z))
        f(x)     = (sigma(c*m) - sigma(c*(m-x))) / (sigma(c*m) - sigma(c*(m-1)))

    Negative contrast uses the closed-form inverse:
        x = m - ln(1/u - 1) / c        where u = sigma(c*m) - y * denom

    Control-point count scales with strength; uniform sampling cannot
    resolve the near-vertical tails of strong negative contrast and the
    spline interpolation in RT cannot either, so the test harness is
    asymmetric: positive contrast is within 1 LSB for all photographic
    strengths, negative contrast within 1 LSB to c=5 and degrades for
    stronger reductions where IM's own docs recommend against using
    sigmoid anyway.
    """
    if abs(contrast) < 1e-6:
        return [(0.0, 0.0), (1.0, 1.0)]

    beta = abs(contrast)
    sign = 1.0 if contrast > 0 else -1.0

    def sig(z: float) -> float:
        if z > 50:
            return 0.0
        if z < -50:
            return 1.0
        return 1.0 / (1.0 + math.exp(z))

    s_mid = sig(beta * midpoint)
    s_one = sig(beta * (midpoint - 1.0))
    denom = s_mid - s_one
    if abs(denom) < 1e-12:
        return [(0.0, 0.0), (1.0, 1.0)]

    def fwd(x: float) -> float:
        return (s_mid - sig(beta * (midpoint - x))) / denom

    def inv(y: float) -> float:
        u = s_mid - y * denom
        u = max(1e-12, min(1.0 - 1e-12, u))
        x = midpoint - math.log(1.0 / u - 1.0) / beta
        return max(0.0, min(1.0, x))

    n = 9 if beta < 3.0 else (17 if beta < 10.0 else 25)
    pts: List[Tuple[float, float]] = []
    for i in range(n):
        x = i / (n - 1)
        y = fwd(x) if sign > 0 else inv(x)
        pts.append((x, max(0.0, min(1.0, y))))
    return pts


def _curve_string(points: List[Tuple[float, float]]) -> str:
    if len(points) < 2:
        return "0;"
    flat = ";".join(f"{x:.6g};{y:.6g}" for x, y in points)
    return f"1;{flat};"


# ---------------------------------------------------------------------------
# PP3 section surgery
# ---------------------------------------------------------------------------

def _replace_section(body: str, header: str, new_block: str,
                     create_if_missing: bool = True) -> str:
    norm = body.replace("\r\n", "\n").replace("\r", "\n")
    lines = norm.split("\n")

    start = -1
    for i, line in enumerate(lines):
        if line.strip() == header:
            start = i
            break
    if start < 0:
        if not create_if_missing:
            return body
        if not norm.endswith("\n"):
            norm += "\n"
        return norm + "\n" + new_block.rstrip("\n") + "\n"

    end = len(lines)
    for j in range(start + 1, len(lines)):
        s = lines[j].strip()
        if s.startswith("[") and s.endswith("]"):
            end = j
            break

    head = "\n".join(lines[:start])
    tail = "\n".join(lines[end:])
    middle = new_block.rstrip("\n")
    pieces = [p for p in (head, middle, tail) if p]
    return "\n".join(pieces) + ("\n" if not tail.endswith("\n") else "")


def _replace_exposure_curve(body: str, value: str) -> str:
    norm = body.replace("\r\n", "\n").replace("\r", "\n")
    lines = norm.split("\n")
    in_section = False
    for i, line in enumerate(lines):
        s = line.strip()
        if s == "[Exposure]":
            in_section = True
            continue
        if in_section and s.startswith("[") and s.endswith("]"):
            break
        if in_section and line.startswith("Curve="):
            lines[i] = f"Curve={value}"
            return "\n".join(lines)
    return body


def _set_lab_chromaticity(body: str, value: float) -> str:
    norm = body.replace("\r\n", "\n").replace("\r", "\n")
    lines = norm.split("\n")
    in_section = False
    for i, line in enumerate(lines):
        s = line.strip()
        if s == "[Lab Adjustments]":
            in_section = True
            continue
        if in_section and s.startswith("[") and s.endswith("]"):
            break
        if in_section and line.startswith("Chromaticity="):
            lines[i] = f"Chromaticity={value:.0f}"
        if in_section and line.startswith("Enabled="):
            lines[i] = "Enabled=true"
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Block builders
# ---------------------------------------------------------------------------

def _color_management_block(camera_model: str) -> str:
    dcp = _select_dcp(camera_model)
    lines = ["[Color Management]"]
    if dcp is not None:
        lines.append(f"InputProfile=file:{dcp.as_posix()}")
        lines.append("ToneCurve=true")
        lines.append("ApplyLookTable=true")
        lines.append("ApplyBaselineExposureOffset=true")
        lines.append("ApplyHueSatMap=true")
        lines.append("DCPIlluminant=0")
    else:
        lines.append("InputProfile=(camera)")
    lines.append("ApplyGammaBeforeInputProfile=false")
    lines.append("WorkingProfile=ProPhoto")
    lines.append("OutputProfile=RT_sRGB_gBT709")
    lines.append("")
    return "\n".join(lines)


def _hlrecovery_block() -> str:
    return "[HLRecovery]\nEnabled=true\nMethod=Blend\n"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def write_pp3(recipe: Dict[str, Any], pp3_path: Path,
              camera_ext: str = "") -> None:
    """
    Position-compatible substitute for photoedit.write_pp3.

    Calls the stable writer first, then rewrites the four sections this
    module owns. The recipe dict may be mutated to record whether sigmoid
    contrast was baked into the RT tone curve (key `_color_sink`); the
    runner spawn path must call sigmoid_was_consumed() and zero its
    --im-sigmoid-contrast argument if so.
    """
    photoedit._write_pp3_base(recipe, pp3_path, camera_ext=camera_ext)
    body = pp3_path.read_text(encoding="utf-8")

    camera_model = ""
    wb_info = recipe.get("wb_info") or {}
    if isinstance(wb_info, dict):
        camera_model = str(wb_info.get("model") or "")

    has_dcp  = _select_dcp(camera_model) is not None
    iso      = _iso(recipe)
    softglow = float(recipe.get("softglow", 0.0) or 0.0)
    sigmoid  = float(recipe.get("imagemagick_sigmoid_contrast", 0.0) or 0.0)

    # High-ISO Lab chromaticity nudge. Only applied when the recipe carried
    # a zero, so an explicit user request is never overridden.
    if iso > 6400 and abs(float(recipe.get("lab_chromaticity", 0.0) or 0.0)) < 1e-6:
        body = _set_lab_chromaticity(body, 8.0)
        recipe.setdefault("_color_sink", {})["lab_chroma_nudged"] = True

    body = _replace_section(body, "[Color Management]",
                            _color_management_block(camera_model))
    body = _replace_section(body, "[HLRecovery]", _hlrecovery_block())
    body = _replace_section(body, "[RAW Bayer]", _bayer_block(iso))

    # Sigmoid: bake into RT tone curve when Orton is off (so IM only does
    # the Orton composite). With Orton active, leave sigmoid in the IM
    # post-process so the brightened/blurred composite gets the contrast.
    sigmoid_baked = False
    if softglow < 0.5 and abs(sigmoid) > 1e-6:
        body = _replace_exposure_curve(body, _curve_string(_sigmoid_points(sigmoid)))
        sigmoid_baked = True
    elif not has_dcp:
        body = _replace_exposure_curve(body, _curve_string(_load_fallback_curve_points()))

    marker = (
        f"# color_module=color_2 dcp={'yes' if has_dcp else 'no'} "
        f"sigmoid_baked={'yes' if sigmoid_baked else 'no'} "
        f"iso={iso}\n"
    )
    if "# color_module=" not in body:
        body = marker + body

    pp3_path.write_text(body.replace("\n", "\r\n").replace("\r\r\n", "\r\n"),
                        encoding="utf-8")

    if sigmoid_baked:
        recipe.setdefault("_color_sink", {})["sigmoid_baked"] = True


def sigmoid_was_consumed(recipe: Dict[str, Any]) -> bool:
    sink = recipe.get("_color_sink")
    return isinstance(sink, dict) and bool(sink.get("sigmoid_baked"))
