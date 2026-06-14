#!/usr/bin/env python3
"""
photoedit.py  —  Batonpass MCP tool
──────────────────────────────────────────────────────────────────────────────
Internal name : Batonpass
Version       : 1.0.2
License       : AGPLv3
Developer     : ArcticWinter
──────────────────────────────────────────────────────────────────────────────

One file.  One job at a time.  Drag a RAW file, receive an edit.

Mental model:
    photoedit "DSC_1100 exposure lift warm +30 vibrance +20 shadows up"

Flow:
    1. Resolve RAW file from target token
    2. Confirm select/ JPEG matches the RAW (same stem, not black/corrupt)
    3. Verify preview ↔ RAW are the same frame (identity check before edit)
    4. Parse natural-language edit into canonical recipe
    5. Compile recipe → RawTherapee PP3 profile
    6. Dry-run mode: write PP3 only, return compiled params for model review
    7. Full render: fire rawtherapee-cli → 16-bit TIFF, then ImageMagick → PNG64
    8. Post-render: verify intermediate TIFF is sane (not black/blown)
    9. Return tight JSON: paths + verification + compiled colour summary

No database.  No batch.  No grain/vignette/lens/denoise correction.
No generative edits.  No LUTs.  No masks.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────

RAW_EXTS     = {".nef", ".nrw", ".arw", ".dng", ".raf", ".cr2", ".cr3",
                ".orf", ".rw2", ".pef", ".srw", ".raw"}
PREVIEW_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}

SCRIPT_DIR          = Path(__file__).resolve().parent
DEFAULT_RAW_DIR     = Path(os.environ.get("PHOTOEDIT_RAW_DIR",     str(SCRIPT_DIR / "raws")))
DEFAULT_PREVIEW_DIR = Path(os.environ.get("PHOTOEDIT_PREVIEW_DIR", str(SCRIPT_DIR / "select")))
DEFAULT_OUT_DIR     = Path(os.environ.get("PHOTOEDIT_OUT_DIR",     str(SCRIPT_DIR / "edits")))
DEFAULT_XMP_DIR     = Path(os.environ.get("PHOTOEDIT_XMP_DIR",     str(SCRIPT_DIR / "raws")))

# Gross-failure threshold: if intermediate mean is outside this band the
# render is considered broken (black frame or blown).
VERIFY_MIN_MEAN_NORM = 0.04   # 4 %  — below this is effectively black
VERIFY_MAX_MEAN_NORM = 0.97   # 97% — above this is blown

# ─────────────────────────────────────────────────────────────────────────────
# PP3 template
# ─────────────────────────────────────────────────────────────────────────────

RT_BASE_PP3 = """\
[Version]
AppVersion=photoedit-generated
Version=374

[Exposure]
Auto=false
HistogramMatching={histogram_matching}
Clip=0.001
Compensation={exposure_ev:.4f}
Brightness={brightness:.0f}
Contrast={contrast:.0f}
Saturation={saturation:.0f}
Black={black:.0f}
HighlightCompr={highlight_compr:.0f}
HighlightComprThreshold=0
ShadowCompr={shadow_compr:.0f}
Curve={tone_curve}

[Shadows & Highlights]
Enabled={sh_enabled}
HighQuality=true
Highlights={sh_highlights:.0f}
HighlightTonalWidth=80
Shadows={sh_shadows:.0f}
ShadowTonalWidth=80
LocalContrast={local_contrast:.0f}
Radius=30

[Vibrance]
Enabled={vibrance_enabled}
Pastels={vibrance_pastels:.0f}
Saturated={vibrance_saturated:.0f}
PSThreshold=75
ProtectSkins=true
AvoidColorShift=true
PastSatTog=true
SkinTonesCurve=0;

[White Balance]
Setting={wb_setting}
Temperature={wb_temperature:.0f}
Green={wb_green:.6f}
TemperatureBias={wb_temp_bias:.0f}

[Local Contrast]
Enabled={lc_enabled}
Radius=80
Amount={clarity:.0f}
Darkness=0
Lightness=0

[Haze Removal]
Enabled={dehaze_enabled}
Strength={dehaze:.0f}
Depth=25

[Sharpening]
Enabled={sharpen_enabled}
Method=usm
Radius={sharpen_radius:.4f}
Amount={sharpen_amount:.0f}
Threshold=512
OnlyEdges=false
EdgedetectionRadius=1.900000
EdgeTolerance=1800
HalocontrolEnabled=true
HalocontrolAmount=50

[Directional Pyramid Denoising]
Enabled=false
Luma=0
Chroma=0
Gamma=2
LumCurve=0;
ChromCurve=0;

[HSV Equalizer]
HCurve={h_curve}
SCurve={s_curve}
VCurve={v_curve}

[Contrast by Detail Levels]
Enabled={cbdl_enabled}
Level0={cbdl_0:.4f}
Level1={cbdl_1:.4f}
Level2={cbdl_2:.4f}
Level3={cbdl_3:.4f}
Level4={cbdl_4:.4f}
Level5={cbdl_5:.4f}
SkinTarget=0

[Lab Adjustments]
Enabled={lab_enabled}
Brightness=0
Contrast=0
Chromaticity={lab_chromaticity:.0f}

[Color Management]
InputProfile=(camera)
ApplyGammaBeforeInputProfile=false
WorkingProfile=ProPhoto
OutputProfile=(Default) sRGB Color Space Profile

[ColorToning]
Enabled={split_enabled}
Method=Splitlr
SatProtectionThreshold=80
SaturatedOpacity=50
Strength={split_strength:.0f}
Balance={split_balance:.0f}
hlcolor={split_hl_hue:.0f};{split_hl_sat:.0f}
shcolor={split_sh_hue:.0f};{split_sh_sat:.0f}
autoset=false

[HLRecovery]
Enabled=true
Method=Luminance

[Distortion]
Amount=0
UseLensFun=false

[CACorrection]
Red=0
Blue=0

[Vignetting Correction]
Amount=0
Radius=50
Strength=0
CenterX=0
CenterY=0

[Resize]
Enabled=false
"""

# ─────────────────────────────────────────────────────────────────────────────
# Control surface catalogue
# ─────────────────────────────────────────────────────────────────────────────

# CONTROL_DOC entries:
#   range     : clamp window applied AFTER parsing (parser may also reject
#               based on sign rules below).
#   aliases   : list of accepted spellings. Kept deliberately small.
#   sign      : "required"  - parser rejects bare-number values, must have
#                             explicit + or - prefix (e.g. ev +0.5 / ev -0.5).
#               "positive"  - bare number is parsed as positive; - sign rejected.
#               "negative"  - bare number is parsed as negative (crush only);
#                             explicit + sign rejected.
#               "signed"    - bare number is positive, both signs accepted.
#               (default if missing: "signed")
#   pair      : name of another control this one is mutually exclusive with.
#               If both appear in the prompt both are silently dropped.
CONTROL_DOC: Dict[str, Dict[str, Any]] = {
    "ev":            {"kind": "rt",      "range": [-5.0, 5.0],  "aliases": ["ev"],         "sign": "required"},
    "brightness":    {"kind": "rt",      "range": [-100, 100],  "aliases": ["brightness"], "sign": "signed"},
    "contrast":      {"kind": "rt",      "range": [-100, 100],  "aliases": ["contrast"],   "sign": "signed"},
    "highlights":    {"kind": "rt",      "range": [-100, 100],  "aliases": ["highlights"], "sign": "signed"},
    "shadows":       {"kind": "rt",      "range": [-100, 100],  "aliases": ["shadows"],    "sign": "signed"},
    "whites":        {"kind": "rt",      "range": [-100, 100],  "aliases": ["whites"],     "sign": "signed"},
    "blacks":        {"kind": "rt",      "range": [-60, 0],     "aliases": ["blacks"],     "sign": "negative",
                       "notes": "Crush only. Always negative. blacks 50 and blacks +50 are ignored."},
    "saturation":    {"kind": "rt",      "range": [-100, 100],  "aliases": ["saturation"], "sign": "signed"},
    "vibrance":      {"kind": "rt",      "range": [-100, 100],  "aliases": ["vibrance"],   "sign": "signed"},
    "warm":          {"kind": "rt",      "range": [0, 100],     "aliases": ["warm"],       "sign": "positive",
                       "pair": "cool",  "warmth_sign": +1,
                       "notes": "Pair with cool: emitting both warm and cool drops both."},
    "cool":          {"kind": "rt",      "range": [0, 100],     "aliases": ["cool"],       "sign": "positive",
                       "pair": "warm",  "warmth_sign": -1},
    "gtint":         {"kind": "rt",      "range": [0, 100],     "aliases": ["gtint"],      "sign": "positive",
                       "pair": "mtint", "notes": "Pair with mtint: emitting both drops both."},
    "mtint":         {"kind": "rt",      "range": [0, 100],     "aliases": ["mtint"],      "sign": "positive",
                       "pair": "gtint"},
    "tint":          {"kind": "rt",      "range": [-100, 100],  "aliases": ["tint"],       "sign": "signed",
                       "pair": "mtint",   "notes": "Signed alias: +N→mag_tint, -N→green_tint. Resolved after mtint/gtint mutual exclusion."},
    "clarity":       {"kind": "rt",      "range": [-100, 100],  "aliases": ["clarity"],    "sign": "signed"},
    "dehaze":        {"kind": "rt",      "range": [0, 100],     "aliases": ["dehaze"],     "sign": "positive"},
    "sharpen":       {"kind": "rt",      "range": [0, 300],     "aliases": ["sharpen"],    "sign": "positive"},
    "sharpen_radius":{"kind": "rt",      "range": [0.3, 5.0],   "aliases": ["sharpen_radius","sharpen radius"], "sign": "positive"},
    "imagemagick_sigmoid_contrast": {"kind": "im", "range": [-20, 20], "aliases": ["sigmoid"],       "sign": "signed"},
    "imagemagick_gamma":            {"kind": "im", "range": [0.1, 5],  "aliases": ["gamma"],         "sign": "positive"},
    "wavelet_fine":   {"kind": "rt_cbdl","range": [-100, 100],  "aliases": ["wavelet_fine","wavelet fine"],     "sign": "signed"},
    "wavelet_medium": {"kind": "rt_cbdl","range": [-100, 100],  "aliases": ["wavelet_medium","wavelet medium"], "sign": "signed"},
    "wavelet_coarse": {"kind": "rt_cbdl","range": [-100, 100],  "aliases": ["wavelet_coarse","wavelet coarse"], "sign": "signed"},
    "softglow":       {"kind": "im_orton","range": [0, 100],    "aliases": ["softglow","orton"], "sign": "positive"},
    "softglow_radius":{"kind": "im_orton","range": [1, 50],     "aliases": ["softglow_radius"],  "sign": "positive"},
    "softglow_bright":{"kind": "im_orton","range": [50, 300],   "aliases": ["softglow_bright"],  "sign": "positive"},
    "split_highlight_hue": {"kind": "rt_split","range": [0, 360],"aliases": ["split_highlight_hue"], "sign": "positive"},
    "split_highlight_sat": {"kind": "rt_split","range": [0, 100],"aliases": ["split_highlight_sat"], "sign": "positive"},
    "split_shadow_hue":    {"kind": "rt_split","range": [0, 360],"aliases": ["split_shadow_hue"],    "sign": "positive"},
    "split_shadow_sat":    {"kind": "rt_split","range": [0, 100],"aliases": ["split_shadow_sat"],    "sign": "positive"},
    "split_balance":       {"kind": "rt_split","range": [-100, 100],"aliases": ["split_balance"],    "sign": "signed"},
    "lab_chromaticity":    {"kind": "rt_lab",  "range": [-100, 100],"aliases": ["lab_chromaticity"], "sign": "signed"},
    # 8-bit output controls
    "output_8bit":        {"kind": "flag",     "range": [0, 1],      "aliases": ["8bit", "8-bit", "eightbit", "eight-bit", "8b", "eight bit"],
                           "sign": "positive", "notes": "8-bit output pipeline: TIFF intermediate + PNG output."},
    "output_8full":       {"kind": "flag",     "range": [0, 1],      "aliases": ["8full", "8-full", "eightfull", "eight-full", "8bit-full", "8bitfull"],
                           "sign": "positive", "notes": "8-bit output at full resolution (no resize)."},
    "output_8inter":      {"kind": "flag",     "range": [0, 1],      "aliases": ["8inter", "8-inter", "eightinter", "eight-inter", "8bit-inter", "8bitinter"],
                           "sign": "positive", "notes": "8-bit intermediate TIFF, keep intermediate file."},
}

# HSL per-colour channels. Grammar: "<color> <channel> <signed_value>",
# e.g. "blue sat -20" or "orange lum +15". Aliasing kept to "sky"/"skin" only.
for _colour in ["red","orange","yellow","green","aqua","blue","purple","magenta"]:
    CONTROL_DOC[f"hsl.{_colour}.sat"] = {"kind": "rt_hsv","range": [-100,100],
                                          "aliases": [f"{_colour} sat"], "sign": "signed"}
    CONTROL_DOC[f"hsl.{_colour}.hue"] = {"kind": "rt_hsv","range": [-100,100],
                                          "aliases": [f"{_colour} hue"], "sign": "signed"}
    CONTROL_DOC[f"hsl.{_colour}.lum"] = {"kind": "rt_hsv","range": [-100,100],
                                          "aliases": [f"{_colour} lum"], "sign": "signed"}

CONTROL_DOC["hsl.orange.sat"]["aliases"].append("skin sat")
CONTROL_DOC["hsl.orange.lum"]["aliases"].append("skin lum")
CONTROL_DOC["hsl.blue.sat"]["aliases"].append("sky sat")
CONTROL_DOC["hsl.blue.lum"]["aliases"].append("sky lum")

# Grammar is intentionally narrow. Style phrases, fuzzy resolution, and
# direction-flip alias tables were removed in the strict-parser rework.
# HSL is parsed by an explicit "<color> <channel> <value>" rule below.

_HSL_COLOR_ALIASES = {
    "red": "red", "orange": "orange", "skin": "orange",
    "yellow": "yellow", "green": "green",
    "aqua": "aqua", "cyan": "aqua",
    "blue": "blue", "sky": "blue",
    "purple": "purple", "magenta": "magenta", "pink": "magenta",
}
_HSL_CHANNEL_ALIASES = {
    "sat": "sat", "hue": "hue", "lum": "lum",
}

# ─────────────────────────────────────────────────────────────────────────────
# Utility helpers
# ─────────────────────────────────────────────────────────────────────────────

def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))

def clean_path(value: Any) -> Path:
    """Normalize client-supplied Windows paths before validation."""
    return Path(os.path.normpath(str(value))).expanduser()

def now_iso() -> str:
    return _dt.datetime.now().isoformat(timespec="seconds")

def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(chunk)
            if not b: break
            h.update(b)
    return h.hexdigest()

def which_any(names: Sequence[str]) -> Optional[str]:
    def _valid_exiftool(path: str) -> bool:
        try:
            r = subprocess.run([path, "-ver"], capture_output=True,
                               text=True, timeout=8.0, stdin=subprocess.DEVNULL)
            if r.returncode != 0:
                print(f"[photoedit] exiftool validation failed for {path}: rc={r.returncode} stderr={r.stderr.strip()!r}", file=sys.stderr)
            return r.returncode == 0
        except subprocess.TimeoutExpired:
            print(f"[photoedit] exiftool validation TIMED OUT (8s) for {path}", file=sys.stderr)
            return False
        except Exception as e:
            print(f"[photoedit] exiftool validation exception for {path}: {e}", file=sys.stderr)
            return False

    # Prioritize specific exiftool(-k).exe and exiftool*.exe patterns on Windows
    if os.name == "nt" and any("exiftool" in n.lower() for n in names):
        primary_dirs = [
            Path("C:/editing"),
            Path("C:/editing/tools"),
            Path(os.path.expanduser("~")) / "bin",
            Path("C:/Users/User/bin"),
            Path("C:/Windows")
        ]

        # 1. Fast O(1) existence checks in primary dirs
        for directory in primary_dirs:
            try:
                if not directory.is_dir():
                    continue
            except Exception:
                continue

            for fname in ["exiftool.exe", "exiftool(-k).exe", "exiftool.EXE", "exiftool(-k).EXE"]:
                match = directory / fname
                try:
                    if match.is_file():
                        p = str(match.resolve())
                        if "exiftool(-k)" in match.name.lower():
                            target_path = match.parent / "exiftool.exe"
                            if not target_path.exists():
                                try:
                                    shutil.copy(match, target_path)
                                except Exception:
                                    pass
                            if target_path.exists():
                                p = str(target_path.resolve())
                        if _valid_exiftool(p):
                            return p
                except Exception:
                    pass

        # 2. Fast O(1) existence checks in PATH directories (never glob directories)
        for path_dir in os.environ.get("PATH", "").split(os.pathsep):
            if not path_dir:
                continue
            try:
                directory = Path(path_dir)
                if not directory.is_dir():
                    continue
            except Exception:
                continue

            for fname in ["exiftool.exe", "exiftool(-k).exe", "exiftool.EXE", "exiftool(-k).EXE"]:
                match = directory / fname
                try:
                    if match.is_file():
                        p = str(match.resolve())
                        if "exiftool(-k)" in match.name.lower():
                            target_path = match.parent / "exiftool.exe"
                            if not target_path.exists():
                                try:
                                    shutil.copy(match, target_path)
                                except Exception:
                                    pass
                            if target_path.exists():
                                p = str(target_path.resolve())
                        if _valid_exiftool(p):
                            return p
                except Exception:
                    pass

        # 3. Only glob in primary dirs (not PATH) as a last resort
        for directory in primary_dirs:
            try:
                if not directory.is_dir():
                    continue
            except Exception:
                continue
            for pattern in ["exiftool*.exe", "exiftool*.EXE"]:
                try:
                    for match in directory.glob(pattern):
                        if match.is_file():
                            p = str(match.resolve())
                            if _valid_exiftool(p):
                                return p
                except Exception:
                    continue

    for n in names:
        p = shutil.which(n)
        if p:
            if "exiftool" in n.lower():
                if _valid_exiftool(p):
                    return p
                continue
            return p
    # Windows dynamic discovery
    if os.name == "nt":
        rt_root = Path("C:/Program Files/RawTherapee")
        if rt_root.exists():
            for folder in rt_root.iterdir():
                cli = folder / "rawtherapee-cli.exe"
                if cli.exists() and "rawtherapee-cli" in names:
                    return str(cli)
        for folder in Path("C:/Program Files").glob("ImageMagick*"):
            for n in names:
                exe = folder / f"{n}.exe"
                if exe.exists():
                    return str(exe)
        _win_static = {
            "exiftool":       ["C:/editing/exiftool.exe","C:/editing/tools/exiftool.exe","C:/Users/User/bin/exiftool.exe"],
            "rawtherapee-cli":["C:/Program Files/RawTherapee/5.10/rawtherapee-cli.exe"],
            "magick":         ["C:/Program Files/ImageMagick-7.1.1-Q16-HDRI/magick.exe"],
        }
        for n in names:
            for path in _win_static.get(n, []):
                if not os.path.exists(path):
                    continue
                if "exiftool" in n.lower() and not _valid_exiftool(path):
                    continue
                return path
    # Linux fallback
    _linux = {
        "rawtherapee-cli": ["/usr/bin/rawtherapee-cli","/usr/local/bin/rawtherapee-cli"],
        "magick":          ["/usr/bin/magick","/usr/local/bin/magick"],
        "exiftool":        ["/usr/bin/exiftool","/usr/bin/vendor_perl/exiftool","/usr/local/bin/exiftool"],
        "convert":         ["/usr/bin/convert","/usr/local/bin/convert"],
        "identify":        ["/usr/bin/identify","/usr/local/bin/identify"],
    }
    for n in names:
        for path in _linux.get(n, []):
            if os.path.exists(path): return path
    return None

def run(cmd: Sequence[str], check: bool = True) -> subprocess.CompletedProcess:
    print("+", " ".join(shlex.quote(str(c)) for c in cmd), file=sys.stderr)
    cp = subprocess.run(list(map(str, cmd)), text=True, encoding="utf-8",
                        errors="replace", stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, check=False, stdin=subprocess.DEVNULL)
    if check and cp.returncode != 0:
        print(f"STDOUT: {cp.stdout}", file=sys.stderr)
        print(f"STDERR: {cp.stderr}", file=sys.stderr)
        cp.check_returncode()
    return cp

# ─────────────────────────────────────────────────────────────────────────────
# File discovery & resolution
# ─────────────────────────────────────────────────────────────────────────────

def discover_raws(root: Path) -> List[Path]:
    root = clean_path(root)
    if not root.exists(): return []
    return sorted(
        (p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in RAW_EXTS),
        key=lambda x: str(x).lower()
    )

def normalize_stem(s: str) -> str:
    stem = Path(s).stem if any(s.lower().endswith(e) for e in RAW_EXTS | PREVIEW_EXTS) else s
    return stem.strip().replace(" ", "").upper()

def extract_number(s: str) -> Optional[str]:
    m = re.search(r"(?<!\d)(\d{1,6})(?!\d)", s)
    return m.group(1) if m else None

def prefer_nef_then_shortest(paths: List[Path]) -> Path:
    priority = {".nef": 0, ".nrw": 1, ".arw": 2, ".dng": 3}
    return sorted(paths, key=lambda p: (priority.get(p.suffix.lower(), 9), len(p.name), str(p)))[0]

def resolve_raw(target: str, raw_dir: Path) -> Path:
    candidate = clean_path(target)
    raw_dir = clean_path(raw_dir)
    if candidate.exists() and candidate.suffix.lower() in RAW_EXTS:
        return candidate.resolve()
    files = discover_raws(raw_dir)
    if not files:
        raise FileNotFoundError(f"No RAW files found under {raw_dir}")
    wanted_stem = normalize_stem(target)
    wanted_num  = extract_number(target)
    exact = [p for p in files if normalize_stem(p.name) == wanted_stem]
    if len(exact) == 1: return exact[0]
    if len(exact) > 1:  return prefer_nef_then_shortest(exact)
    if wanted_num:
        num_matches = [p for p in files if extract_number(p.name) == wanted_num or wanted_num in p.stem]
        if num_matches: return prefer_nef_then_shortest(num_matches)
    contains = [p for p in files if wanted_stem in normalize_stem(p.name)]
    if contains: return prefer_nef_then_shortest(contains)
    raise FileNotFoundError(f"Could not resolve {target!r} to RAW under {raw_dir}")

def resolve_preview(raw_path: Path, preview_dir: Path) -> Optional[Path]:
    raw_path = clean_path(raw_path)
    preview_dir = clean_path(preview_dir)
    files = sorted(
        (p for p in preview_dir.rglob("*") if p.is_file() and p.suffix.lower() in PREVIEW_EXTS),
        key=lambda x: str(x).lower()
    ) if preview_dir.exists() else []
    if not files: return None
    num  = extract_number(raw_path.name)
    stem = normalize_stem(raw_path.stem)
    exact = [p for p in files if normalize_stem(p.stem) == stem]
    if exact: return exact[0]
    if num:
        matches = [p for p in files if num in p.stem]
        if matches: return sorted(matches, key=lambda p: (len(p.name), str(p)))[0]
    return None

# ─────────────────────────────────────────────────────────────────────────────
# EXIF helpers
# ─────────────────────────────────────────────────────────────────────────────

def extract_preview_from_raw(raw_path: Path, out_path: Path) -> Optional[Path]:
    """Pull embedded JPEG from RAW using exiftool."""
    exiftool = which_any(["exiftool"])
    if not exiftool: return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for tag in ["-PreviewImage", "-JpgFromRaw", "-OtherImage"]:
        cmd = [exiftool, "-b", tag, str(raw_path)]
        try:
            timeout = float(os.environ.get("BATONPASS_EXIF_TIMEOUT", "8") or 8)
            cp = subprocess.run(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, check=False,
                                timeout=timeout, stdin=subprocess.DEVNULL)
            if cp.returncode == 0 and len(cp.stdout) > 1024:
                out_path.write_bytes(cp.stdout)
                return out_path
        except Exception:
            pass
    return None

def extract_shot_temperature(raw_path: Path) -> Optional[float]:
    exiftool = which_any(["exiftool"])
    if not exiftool: return None
    cmd = [exiftool, "-s", "-S", "-ColorTemperatureAuto",
           "-ColorTemperature", "-WBTemperature", str(raw_path)]
    try:
        timeout = float(os.environ.get("BATONPASS_EXIF_TIMEOUT", "8") or 8)
        cp = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            check=False, text=True, encoding="utf-8",
                            errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
        if cp.returncode == 0:
            for line in cp.stdout.splitlines():
                # ExifTool with -S returns lines like "ColorTemperature: 5200".
                m = re.search(r"(?<!\d)([12]?[0-9]{4})(?!\d)", line)
                if m:
                    t = float(m.group(1))
                    if 2000 <= t <= 20000:
                        return t
    except Exception:
        pass
    return None

def estimate_cct_from_rb(r_mult: float, b_mult: float) -> int:
    """
    Approximate CCT from R/B multiplier ratio.
    Uses McCamy's approximation on the R/B ratio mapped to chromaticity.
    """
    if b_mult == 0:
        return 5200
    ratio = r_mult / b_mult
    mired = -120.0 * ratio + 400.0
    mired = max(50.0, min(667.0, mired))
    return int(1000000.0 / mired)

def detect_file_type_and_extract_wb(filepath: Path) -> Dict[str, Any]:
    """
    Returns a unified WB dict regardless of camera/format.
    """
    filepath = Path(filepath)
    ext = filepath.suffix.lower()
    exiftool = which_any(['exiftool'])
    
    fallback = {
        'type': ext.lstrip('.'),
        'model': 'Unknown',
        'wb_mode': 'Auto',
        'color_temp': 5200,
        'r_mult': 1.0,
        'g_mult': 1.0,
        'b_mult': 1.0,
        'green': 1.0,
        'iso': 'unknown',
        'can_use_camera_setting': True,
        'has_color_matrix': True
    }
    
    if not exiftool or not filepath.exists():
        return fallback

    try:
        if ext == '.arw':
            cmd = [exiftool, '-j', '-s', '-Model', '-WB_RGGBLevels', '-ColorTemperature', '-WhiteBalance', '-RedBalance', '-BlueBalance', '-ISO', str(filepath)]
            cp = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', stdin=subprocess.DEVNULL)
            if cp.returncode == 0 and cp.stdout.strip():
                data = json.loads(cp.stdout)[0]
                rggb_str = data.get('WB_RGGBLevels', '1024 1024 1024 1024')
                rggb = [int(x) for x in rggb_str.split()]
                if len(rggb) >= 4:
                    g_norm = (rggb[1] + rggb[2]) / 2.0
                    g_norm = g_norm if g_norm > 0 else 1024.0
                    r_mult = rggb[0] / g_norm
                    b_mult = rggb[3] / g_norm
                else:
                    r_mult = float(data.get('RedBalance', 1.0))
                    b_mult = float(data.get('BlueBalance', 1.0))
                
                temp_str = str(data.get('ColorTemperature', '5200')).strip()
                temp_m = re.search(r'(\d+)', temp_str)
                color_temp = int(temp_m.group(1)) if temp_m else 5200
                if color_temp == 0 or color_temp == 32767:
                    color_temp = estimate_cct_from_rb(r_mult, b_mult)
                
                return {
                    'type': 'arw',
                    'model': data.get('Model', 'Unknown Sony'),
                    'wb_mode': data.get('WhiteBalance', 'Auto'),
                    'color_temp': color_temp,
                    'r_mult': r_mult,
                    'g_mult': 1.0,
                    'b_mult': b_mult,
                    'green': 1.0,
                    'iso': data.get('ISO', 'unknown'),
                    'can_use_camera_setting': True,
                    'has_color_matrix': True
                }
        elif ext in ('.nef', '.nrw'):
            cmd = [exiftool, '-j', '-s', '-Model', '-WB_RBLevels', '-ColorTemperature', '-WhiteBalance', '-WhiteBalanceFineTune', '-RedBalance', '-BlueBalance', '-ISO', str(filepath)]
            cp = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', stdin=subprocess.DEVNULL)
            if cp.returncode == 0 and cp.stdout.strip():
                data = json.loads(cp.stdout)[0]
                rb_str = data.get('WB_RBLevels', '1 1 1 1')
                rb = rb_str.split()
                if len(rb) >= 2:
                    r_mult = float(rb[0])
                    b_mult = float(rb[1])
                else:
                    r_mult = float(data.get('RedBalance', 1.0))
                    b_mult = float(data.get('BlueBalance', 1.0))
                
                temp_str = str(data.get('ColorTemperature', '5200')).strip()
                temp_m = re.search(r'(\d+)', temp_str)
                color_temp = int(temp_m.group(1)) if temp_m else 5200
                if color_temp == 0:
                    color_temp = estimate_cct_from_rb(r_mult, b_mult)
                
                return {
                    'type': 'nef' if ext == '.nef' else 'nrw',
                    'model': data.get('Model', 'Unknown Nikon'),
                    'wb_mode': data.get('WhiteBalance', 'Auto'),
                    'color_temp': color_temp,
                    'r_mult': r_mult,
                    'g_mult': 1.0,
                    'b_mult': b_mult,
                    'green': 1.0,
                    'iso': data.get('ISO', 'unknown'),
                    'wb_fine_tune': data.get('WhiteBalanceFineTune', '0 0'),
                    'can_use_camera_setting': True,
                    'has_color_matrix': True
                }
        elif ext == '.dng':
            cmd = [exiftool, '-j', '-s', '-Model', '-UniqueCameraModel', '-AsShotNeutral', '-AsShotWhiteXY', '-ColorMatrix1', '-ColorMatrix2', '-ColorTemperature', '-WhiteBalance', '-CalibrationIlluminant1', '-CalibrationIlluminant2', '-BaselineExposure', '-ISO', str(filepath)]
            cp = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', stdin=subprocess.DEVNULL)
            if cp.returncode == 0 and cp.stdout.strip():
                data = json.loads(cp.stdout)[0]
                asn_str = data.get('AsShotNeutral', '')
                has_asn = bool(asn_str)
                has_cm = bool(data.get('ColorMatrix1') or data.get('ColorMatrix2'))
                
                if has_asn:
                    asn = [float(x) for x in asn_str.split()]
                    if len(asn) >= 3 and asn[0] > 0 and asn[1] > 0 and asn[2] > 0:
                        r_mult = 1.0 / asn[0]
                        g_mult = 1.0 / asn[1]
                        b_mult = 1.0 / asn[2]
                        # Normalize so green = 1.0
                        r_mult /= g_mult
                        b_mult /= g_mult
                    else:
                        r_mult = g_mult = b_mult = 1.0
                else:
                    r_mult = g_mult = b_mult = 1.0
                
                temp_str = str(data.get('ColorTemperature', '0')).strip()
                temp_m = re.search(r'(\d+)', temp_str)
                color_temp = int(temp_m.group(1)) if temp_m else 0
                if color_temp == 0:
                    # If AsShotNeutral is present, estimate from its R/B ratio.
                    # If it is absent/invalid, use a sane daylight-ish default;
                    # estimating from neutral 1:1 multipliers gives ~3570K, which
                    # is usually worse than doing nothing.
                    color_temp = estimate_cct_from_rb(r_mult, b_mult) if has_asn else 5200
                
                return {
                    'type': 'dng',
                    'model': data.get('UniqueCameraModel', data.get('Model', 'Unknown')),
                    'wb_mode': data.get('WhiteBalance', 'Unknown'),
                    'color_temp': color_temp,
                    'r_mult': round(r_mult, 6),
                    'g_mult': 1.0,
                    'b_mult': round(b_mult, 6),
                    'green': 1.0,
                    'iso': data.get('ISO', 'unknown'),
                    'has_as_shot_neutral': has_asn,
                    'has_color_matrix': has_cm,
                    'can_use_camera_setting': has_asn,
                    'can_apply_tint_via_custom': has_cm,
                    'baseline_exposure': data.get('BaselineExposure', 0)
                }
    except Exception:
        pass
            
    return fallback

# ─────────────────────────────────────────────────────────────────────────────
# ImageMagick stats
# ─────────────────────────────────────────────────────────────────────────────

def identify_stats(path: Path) -> Dict[str, Any]:
    magick   = which_any(["magick"])
    identify = which_any(["identify"])
    if not magick and not identify:
        return {"error": "ImageMagick not found"}
    base = [magick, "identify"] if magick else [identify]
    cmd  = base + ["-format",
                   "%w %h %[channels] %[colorspace] %[depth] %[mean] "
                   "%[standard-deviation] %[min] %[max]",
                   str(path)]
    try:
        cp = run(cmd, check=True)
        toks = cp.stdout.strip().split()
        if len(toks) < 5:
            raise ValueError(f"Too few tokens: {cp.stdout.strip()!r}")
        return {
            "width":          int(toks[0]),
            "height":         int(toks[1]),
            "mean_quantum":   float(toks[-4]),
            "stddev_quantum": float(toks[-3]),
            "min_quantum":    float(toks[-2]),
            "max_quantum":    float(toks[-1]),
            "depth":          toks[-5],
            "colorspace":     toks[-6] if len(toks) >= 8 else toks[3],
        }
    except Exception as e:
        return {"error": str(e)}

def norm_mean(stats: dict) -> float:
    """Q16 mean → 0.0–1.0"""
    return float(stats.get("mean_quantum", 0.0)) / 65535.0

# ─────────────────────────────────────────────────────────────────────────────
# Baseline verification  (select/ JPEG sanity check — file the model was shown)
# ─────────────────────────────────────────────────────────────────────────────

def _per_channel_means(path: Path) -> Dict[str, float]:
    """Per-channel R/G/B means 0-255 via ImageMagick fx. Returns {} on failure."""
    magick  = which_any(["magick"])
    convert = which_any(["convert"])
    if not magick and not convert:
        return {}
    base = [magick] if magick else [convert]
    cmd  = base + [str(path), "-colorspace", "sRGB",
                   "-format", "%[fx:mean.r*255] %[fx:mean.g*255] %[fx:mean.b*255]",
                   "info:"]
    try:
        cp = subprocess.run(list(map(str, cmd)), capture_output=True,
                            text=True, encoding="utf-8", timeout=10, stdin=subprocess.DEVNULL)
        if cp.returncode != 0:
            return {}
        parts = cp.stdout.strip().split()
        if len(parts) < 3:
            return {}
        return {"r": round(float(parts[0]), 1),
                "g": round(float(parts[1]), 1),
                "b": round(float(parts[2]), 1)}
    except Exception:
        return {}


def verify_baseline(select_jpeg: Path) -> Dict[str, Any]:
    """
    Verify the select/ JPEG the model was shown is present and usable.
    Does NOT extract from the RAW — denoisers warp the embedded preview.
    The select/ JPEG is the baseline truth: what the model based edits on.
    Returns: ok, luma (0-100%), luma_class, r/g/b (0-255), cast
    """
    if not select_jpeg.exists():
        return {"ok": False, "luma": None,
                "note": f"select JPEG not found: {select_jpeg.name}"}

    stats = identify_stats(select_jpeg)
    if "error" in stats:
        return {"ok": False, "luma": None,
                "note": f"identify failed: {stats['error']}"}

    mean = norm_mean(stats)
    luma = round(mean * 100, 1)

    if mean < VERIFY_MIN_MEAN_NORM:
        return {"ok": False, "luma": luma,
                "note": f"select JPEG effectively black"}
    if mean > VERIFY_MAX_MEAN_NORM:
        return {"ok": False, "luma": luma,
                "note": f"select JPEG blown"}

    # Luma classification — mirrors compile_exposure logic so model can
    # understand how aggressively exposure was compiled
    if   mean < 0.18: luma_class = "dark"
    elif mean < 0.32: luma_class = "dim"
    elif mean > 0.62: luma_class = "bright"
    else:             luma_class = "normal"

    # Per-channel means — let model see colour cast of the scene
    rgb = _per_channel_means(select_jpeg)
    result: Dict[str, Any] = {
        "ok":         True,
        "luma":       luma,
        "luma_class": luma_class,
    }
    if rgb:
        result["r"] = rgb["r"]
        result["g"] = rgb["g"]
        result["b"] = rgb["b"]
        # Characterise the dominant cast
        r, g, b = rgb["r"], rgb["g"], rgb["b"]
        mx = max(r, g, b)
        mn = min(r, g, b)
        spread = mx - mn
        if spread < 6:
            cast = "neutral"
        elif r == mx and r - b > 8:
            cast = "+R (warm)"
        elif b == mx and b - r > 8:
            cast = "+B (cool)"
        elif g == mx and g - r > 6:
            cast = "+G (green cast)"
        elif r == mx and g > b and (r - g) < 15:
            cast = "+R+G (yellow-warm)"
        else:
            cast = f"mixed (r={r:.0f} g={g:.0f} b={b:.0f})"
        result["cast"] = cast

    # Also expose stats dict for server to build pre_stats from
    result["_stats"] = stats
    return result

# ─────────────────────────────────────────────────────────────────────────────
# Post-render sanity check  (intermediate TIFF not black/blown)
# ─────────────────────────────────────────────────────────────────────────────

def verify_intermediate(intermediate: Path) -> Dict[str, Any]:
    """Check the TIFF RT produced is usable before passing to IM."""
    stats = identify_stats(intermediate)
    if "error" in stats:
        return {"ok": False, "note": stats["error"], "stats": stats}
    mean = norm_mean(stats)
    if mean < VERIFY_MIN_MEAN_NORM:
        return {"ok": False,
                "note": f"intermediate is effectively black (mean={mean*100:.1f}%)",
                "stats": stats}
    if mean > VERIFY_MAX_MEAN_NORM:
        return {"ok": False,
                "note": f"intermediate is blown (mean={mean*100:.1f}%)",
                "stats": stats}
    return {"ok": True,
            "note": f"intermediate ok — mean={mean*100:.1f}%",
            "stats": stats}

# ─────────────────────────────────────────────────────────────────────────────
# Parse text → params
# ─────────────────────────────────────────────────────────────────────────────

# ---------------------------------------------------------------------------
# Strict grammar
# ---------------------------------------------------------------------------
#
# Tokens after the first (the stem / SEQ) are position-invariant.
#
# Recognised forms:
#
#   <stem>
#       Required first token. Either a RAW stem, a number identifying one,
#       or the literal "SEQ" (handled by the caller, not this parser).
#
#   warm <N>           N in 0..100, no sign      maps to warmth = +N
#   cool <N>           N in 0..100, no sign      maps to warmth = -N
#       Mutually exclusive. If both appear, both drop.
#       "warming N" and "warmer N" regex-normalise to "warm N".
#       "cooler N", "colder N" normalise to "cool N".
#
#   <K>K               K in 2000..12000           absolute white-balance Kelvin
#       e.g. "5500K", "5500k". Anywhere in the text. Does not require a
#       preceding "warmth" / "wb" / etc. (those words are gone).
#
#   ev <signed>        sign required, e.g. ev +0.5 / ev -0.75
#       Bare "ev 0.7" is ignored.
#
#   blacks <-N>        explicit negative, e.g. blacks -30
#       Crush only. "blacks 50" and "blacks +50" are ignored.
#
#   mtint <N>          N in 0..100, no sign      magenta tint
#   gtint <N>          N in 0..100, no sign      green tint
#       Mutually exclusive. If both appear, both drop. No "-" allowed.
#
#   <color> <channel> <signed>      HSL per-band, e.g. "blue sat -20"
#       color   : red orange yellow green aqua blue purple magenta
#                 (skin -> orange, sky -> blue, cyan -> aqua, pink -> magenta)
#       channel : sat hue lum
#       Bare number is treated as positive.
#
#   <control> <value>  for everything else in CONTROL_DOC.
#       Bare number is positive unless CONTROL_DOC entry's sign is "signed",
#       in which case bare is positive but explicit - is also accepted.
#       Sign rules ("required" / "positive" / "negative" / "signed") are
#       declared on each control.
#
# Invalid tokens (sign-rule violation, mutually-exclusive pair, unknown
# control, missing value) are silently dropped. Valid tokens still render.
# XMP backup remains written.


def _strip_value_sign(text: str) -> Tuple[Optional[float], Optional[str]]:
    """Return (value, sign) where sign is '+', '-', or None for bare."""
    m = re.fullmatch(r"\s*([+-]?)(\d+(?:\.\d+)?)\s*%?\s*", text)
    if not m:
        return None, None
    sign = m.group(1) or None
    try:
        v = float(m.group(2))
    except ValueError:
        return None, None
    return (v if sign != "-" else -v), sign


def _apply_sign_rule(canon: str, value: float, sign: Optional[str]
                     ) -> Optional[float]:
    """Apply the per-control sign rule. Returns None if the token is invalid
    under the rule (caller drops it)."""
    rule = CONTROL_DOC.get(canon, {}).get("sign", "signed")

    if rule == "required":
        # Sign must be explicit; bare number is invalid.
        if sign is None:
            return None
        return value

    if rule == "positive":
        # Bare or + accepted; - rejected.
        if sign == "-":
            return None
        return abs(value)

    if rule == "negative":
        # Must be explicit -; bare or + rejected.
        if sign != "-":
            return None
        return -abs(value)

    # rule == "signed": bare is positive, both signs accepted.
    return value


@dataclasses.dataclass
class ParsedEdit:
    target:            str
    params:            Dict[str, float]
    raw_params:        Dict[str, float]
    notes:             List[str]
    raw_text:          str
    keep_intermediate: bool = False


# Tokens that introduce the warmth axis. The model emits "warm" or "cool"
# only; the others regex-normalise to those.
_WARM_VARIANTS = {"warm", "warmer", "warming"}
_COOL_VARIANTS = {"cool", "cooler", "colder"}


def parse_edit_text(argv_text: str) -> ParsedEdit:
    raw_text = argv_text.strip()
    if not raw_text:
        raise ValueError("No edit text supplied")
    parts = shlex.split(raw_text)
    target = parts[0]
    edit_text = " ".join(parts[1:]) if len(parts) > 1 else ""

    params: Dict[str, float] = {}
    notes: List[str] = []

    # 1. Absolute Kelvin. Standalone <N>K anywhere. No preceding warmth word.
    #    Range 2000..12000. Pulled out first so the K-suffixed number doesn't
    #    confuse the value parser for some other control.
    kelvin_re = re.compile(r"(?<!\w)(\d{3,5})\s*[kK](?!\w)")
    edit_for_scan = edit_text
    last_kelvin: Optional[float] = None
    for km in kelvin_re.finditer(edit_for_scan):
        kv = float(km.group(1))
        if 2000 <= kv <= 12000:
            last_kelvin = kv
    if last_kelvin is not None:
        params["wb_kelvin_base"] = last_kelvin
        notes.append(f"kelvin:{last_kelvin:.0f}K")
    edit_text = kelvin_re.sub(" ", edit_text)

    # 2. HSL: "<color> <channel> [+-]<n>" or "hsl_<color>_<channel> [+-]<n>".
    # Both orderings accepted.
    color_re = "|".join(_HSL_COLOR_ALIASES.keys())
    chan_re = "|".join(_HSL_CHANNEL_ALIASES.keys())
    hsl_patterns = [
        # Space-separated: "red sat +10"
        re.compile(rf"\b(?P<c>{color_re})\s+(?P<ch>{chan_re})\s+(?P<v>[+-]?\d+(?:\.\d+)?)\b", re.I),
        # Space-separated reverse: "sat red +10"
        re.compile(rf"\b(?P<ch>{chan_re})\s+(?P<c>{color_re})\s+(?P<v>[+-]?\d+(?:\.\d+)?)\b", re.I),
        # Underscore-separated: "hsl_red_sat +10" or "red_sat +10"
        re.compile(rf"\b(?:hsl_)?(?P<c>{color_re})_(?P<ch>{chan_re})\s+(?P<v>[+-]?\d+(?:\.\d+)?)\b", re.I),
    ]
    consumed_spans: List[Tuple[int, int]] = []
    for pat in hsl_patterns:
        for m in pat.finditer(edit_text):
            color = _HSL_COLOR_ALIASES[m.group("c").lower()]
            chan = _HSL_CHANNEL_ALIASES[m.group("ch").lower()]
            canon = f"hsl.{color}.{chan}"
            v_text = m.group("v")
            sign = "+" if v_text.startswith("+") else ("-" if v_text.startswith("-") else None)
            try:
                v = float(v_text)
            except ValueError:
                continue
            applied = _apply_sign_rule(canon, v, sign)
            if applied is None:
                continue
            params[canon] = params.get(canon, 0.0) + applied
            notes.append(f"hsl:{canon}{applied:+g}")
            consumed_spans.append((m.start(), m.end()))

    # Blank out consumed HSL spans so the per-control loop below does not
    # re-match the same tokens (e.g. "blue" or "sat" alone).
    if consumed_spans:
        chars = list(edit_text)
        for s, e in consumed_spans:
            for i in range(s, e):
                chars[i] = " "
        edit_text = "".join(chars)

    # 3. warm / cool. Normalise variants first, then enforce mutual exclusion.
    warm_re = re.compile(r"\b(warming|warmer|warm)\b", re.I)
    cool_re = re.compile(r"\b(colder|cooler|cool)\b", re.I)
    edit_text = warm_re.sub("warm", edit_text)
    edit_text = cool_re.sub("cool", edit_text)

    # 4. Token sweep. Each control consumes one or two tokens (name + value).
    #    Position-invariant: we scan left to right but the order of controls
    #    does not affect the result.
    cleaned = re.sub(r"[,;=:/(){}\[\]]", " ", edit_text)

    # Build a name -> canon table from CONTROL_DOC, with HSL keys excluded
    # (handled above). Multi-word aliases get a second pass.
    alias_to_canon: Dict[str, str] = {}
    _multi_word_aliases: Dict[str, str] = {}
    for canon, meta in CONTROL_DOC.items():
        if canon.startswith("hsl."):
            continue
        alias_to_canon[canon.lower()] = canon
        for alias in meta.get("aliases", []):
            a = alias.lower().strip()
            if " " in a:
                _multi_word_aliases[a] = canon
            else:
                alias_to_canon[a] = canon

    # Second pass: multi-word aliases (e.g. "eight bit", "eight full").
    # These are matched against the original edit_text before tokenization.
    for _mw_alias, _mw_canon in _multi_word_aliases.items():
        if _mw_alias in cleaned.lower():
            # Replace with the canon name so the token sweep picks it up
            cleaned = re.sub(re.escape(_mw_alias), _mw_canon, cleaned, flags=re.I)
    words = cleaned.split()
    # "8bit" alone → output_8bit=1, "8full" alone → output_8full=1, etc.
    _flag_controls = {"output_8bit", "output_8full", "output_8inter"}

    i = 0
    while i < len(words):
        w = words[i].lower()
        canon = alias_to_canon.get(w)
        if canon is None:
            i += 1
            continue
        # Flag controls: if no value follows, treat as enabled (1.0)
        if canon in _flag_controls:
            if i + 1 >= len(words):
                params[canon] = 1.0
                notes.append(f"flag:{canon}")
                i += 1
                continue
            v, sign = _strip_value_sign(words[i + 1])
            if v is None:
                # Next word is not a number → treat as flag
                params[canon] = 1.0
                notes.append(f"flag:{canon}")
                i += 1
                continue
            applied = _apply_sign_rule(canon, v, sign)
            if applied is None:
                notes.append(f"drop:{w} {words[i+1]} (sign rule violated)")
                i += 2
                continue
            params[canon] = params.get(canon, 0.0) + applied
            notes.append(f"token:{canon}{applied:+g}")
            i += 2
            continue
        if i + 1 >= len(words):
            notes.append(f"drop:{w} (no value)")
            i += 1
            continue
        v, sign = _strip_value_sign(words[i + 1])
        if v is None:
            notes.append(f"drop:{w} (value '{words[i+1]}' not numeric)")
            i += 1
            continue
        applied = _apply_sign_rule(canon, v, sign)
        if applied is None:
            notes.append(f"drop:{w} {words[i+1]} (sign rule violated)")
            i += 2
            continue
        params[canon] = params.get(canon, 0.0) + applied
        notes.append(f"token:{canon}{applied:+g}")
        i += 2

    # 5. warm/cool fold into warmth. Mutual exclusion: both drop.
    if "warm" in params and "cool" in params:
        params.pop("warm", None)
        params.pop("cool", None)
        notes.append("drop:warm+cool (mutually exclusive)")
    else:
        warmth = 0.0
        if "warm" in params:
            warmth += params.pop("warm")
        if "cool" in params:
            warmth -= params.pop("cool")
        if warmth != 0.0:
            params["warmth"] = warmth

    # 6. mtint/gtint mutual exclusion: both drop.
    if "mtint" in params and "gtint" in params:
        params.pop("mtint", None)
        params.pop("gtint", None)
        notes.append("drop:mtint+gtint (mutually exclusive)")

    # 6b. "tint" natural-language alias (signed, ACR convention).
    #     "tint +5" → mag_tint=5, "tint -3" → green_tint=3.
    #     Only applies if neither mtint nor gtint was explicitly set.
    if "tint" in params and "mtint" not in params and "gtint" not in params:
        tv = params.pop("tint")
        if tv > 0:
            params["mag_tint"] = tv
            notes.append(f"tint→mag_tint:{tv:+g}")
        elif tv < 0:
            params["green_tint"] = abs(tv)
            notes.append(f"tint→green_tint:{abs(tv):+g}")
        else:
            notes.append("drop:tint 0 (no-op)")

    # 7. Snapshot pre-clamp values for the XMP backup, then clamp to ranges.
    #    For the warmth axis we synthesised in step 5, the raw value is what
    #    we already stored (no separate user-facing pre-clamp value to keep).
    raw_params = dict(params)
    for canon, val in list(params.items()):
        meta = CONTROL_DOC.get(canon)
        if meta and "range" in meta:
            lo, hi = meta["range"]
            params[canon] = clamp(val, lo, hi)
    # warmth was synthesised; clamp to a sensible -100..+100.
    if "warmth" in params:
        params["warmth"] = clamp(params["warmth"], -100.0, 100.0)
        raw_params.setdefault("warmth", params["warmth"])

    # 8. keep_intermediate flag (positional-invariant).
    keep_intermediate = bool(re.search(
        r"\b(?:keep[_\s-]*intermid|keep[_\s-]*tiff|retain[_\s-]*tiff|"
        r"save[_\s-]*tiff|keep[_\s-]*intermediate|retain[_\s-]*intermediate|"
        r"save[_\s-]*intermediate)\b",
        edit_text.lower()))
    if keep_intermediate:
        notes.append("keep_intermediate")

    return ParsedEdit(target=target, params=params, raw_params=raw_params,
                      notes=notes, raw_text=raw_text,
                      keep_intermediate=keep_intermediate)

# ─────────────────────────────────────────────────────────────────────────────
# Compile params → recipe
# ─────────────────────────────────────────────────────────────────────────────

def classify_luma(stats: dict) -> str:
    mean = norm_mean(stats)
    if mean < 0.18: return "dark"
    if mean < 0.32: return "dim"
    if mean > 0.62: return "bright"
    return "normal"

def compile_exposure(agent_ev: float, pre_stats: dict, command_text: str) -> float:
    """
    Compile requested exposure with a small, one-way luma safety lift.

    Earlier Batonpass builds multiplied positive EV requests by luma class
    (dim → x3, dark → x4) and could silently add close to a stop or more.
    That made exposure unpredictable and forced the model/user to fight the
    compiler.  The compiler now only adds a bounded upward assist based on
    how far the select JPEG is below the normal/dim boundary.

    Hidden luma/style lift is capped at +0.60 EV total.  If the model asks
    for negative exposure, the hidden luma lift is disabled so explicit
    darkening is respected.  Highlight/white protection remains the preferred
    way for the model to scale bright areas down.
    """
    mean = norm_mean(pre_stats)
    text = command_text.lower()

    high_key = any(w in text for w in [
        "bright editorial", "high key", "high-key", "luminous",
        "clean bright", "pastel", "airy"
    ])
    low_key = any(w in text for w in [
        "low key", "low-key", "moody", "gothic", "dark editorial"
    ])

    # Luma assist: +0.60 EV at/below dark boundary (18%), fading linearly
    # to 0 EV at the dim/normal boundary (32%). Never negative.
    luma_boost = 0.0
    if mean < 0.32 and not low_key and agent_ev >= 0:
        luma_boost = clamp((0.32 - mean) / (0.32 - 0.18) * 0.60, 0.0, 0.60)

    # Style lift is also positive-only and part of the same +0.60 hidden cap.
    style_boost = 0.25 if high_key and agent_ev >= 0 else 0.0

    hidden_boost = clamp(luma_boost + style_boost, 0.0, 0.60)
    return clamp(agent_ev + hidden_boost, -1.25, 2.40)

def compile_highlights(agent_h: float, agent_w: float,
                       exp: float, command_text: str) -> Tuple[float, float]:
    text    = command_text.lower()
    fragile = any(w in text for w in [
        "white dress","white fabric","white jeans","white top","sequins",
        "chrome","reflective","gold panel","specular","polka dots","pearls",
        "blown","clip","protect highlights","protect white","highlight protection"])
    h, w = agent_h, agent_w
    if any(w2 in text for w2 in ["protect","recover highlights","pull highlights"]):
        h = min(h, -35)
    if fragile:      h = min(h, -55); w = min(w, -45)
    if exp >= 1.25:  h = min(h, -55); w = min(w, -55)
    if exp >= 1.75:  h = min(h, -70); w = min(w, -70)
    return clamp(h, -100, 100), clamp(w, -100, 100)

def compile_shadows(agent_s: float, exp: float, command_text: str) -> float:
    text = command_text.lower()
    s = agent_s
    if any(w in text for w in ["open shadows","shadow lift","recover shadows","keep detail","resolve texture"]):
        s = max(s, 30)
    if any(w in text for w in ["black dress","gothic","dark fabric","lace","ruffles","pleats","hair detail"]):
        s = max(s, 35)
    if exp > 1.5: s = max(s, 25)
    return clamp(s, -100, 100)

def compile_blacks(agent_b: float, command_text: str) -> float:
    text = command_text.lower()
    b = min(0.0, agent_b)
    if any(w in text for w in ["deep blacks","deep black","black point","graphic","pop art","gothic","cinematic","silhouette"]):
        b = min(b, -18)
    if any(w in text for w in ["soft blacks","matte","pastel","airy","bridal"]):
        b = max(b, -5)
    return clamp(b, -60, 0)

def compile_warmth(recipe: dict, camera_ext: str = "") -> Tuple[str, float, float, float]:
    """
    Returns (wb_setting, wb_temperature, wb_green, wb_temp_bias).

    Green/magenta balance — the correct approach:
      - Green=1.0 in RT's Custom WB is ALWAYS neutral. No per-camera base offset.
      - Tint (positive=magenta, negative=green) maps through ACR-equivalent formula:
            green = 1 / (1 + tint * 1/300)
        So: tint=0 → 1.000, tint=+1 → 0.997, tint=+150 → 0.667, tint=-150 → 2.000.
      - +1 tint is imperceptible on EVERY camera body.
      - +150 tint is the full ACR slider range.
      - No per-camera tint scaling needed — the formula is universal.

    This replaces the old approach that used per-camera base_green multipliers
    which caused the green/magenta cast bug when ANY Kelvin or tint was set.
    """
    wb_info = recipe.get("wb_info")

    if not wb_info:
        ext = camera_ext.lower()
        wb_info = {
            'type': ext.lstrip('.'),
            'model': 'Unknown',
            'wb_mode': 'Auto',
            'color_temp': recipe.get("wb_shot_temperature") or 5200.0,
            'r_mult': 1.0, 'g_mult': 1.0, 'b_mult': 1.0,
            'green': 1.0, 'iso': 'unknown',
            'can_use_camera_setting': True, 'has_color_matrix': True,
        }

    kelvin_base  = recipe.get("wb_kelvin_base")
    warmth_rel   = recipe.get("warmth", 0.0)
    green_tint   = recipe.get("green_tint", 0.0)
    mag_tint     = recipe.get("mag_tint", 0.0)
    # Combined tint: positive = magenta, negative = green (ACR convention)
    combined_tint = mag_tint - green_tint

    needs_custom = (
        abs(warmth_rel) > 1e-6
        or kelvin_base is not None
        or abs(combined_tint) > 1e-6
    )

    if not needs_custom:
        return "Camera", float(wb_info.get("color_temp", 5200)), 1.0, 0.0

    # Identify camera for hist_match and DNG checks
    _model = wb_info.get("model", "")
    _type  = wb_info.get("type", camera_ext.lstrip(".").lower())

    # DNG without ColorMatrix → never use Custom WB
    if _type == "dng" and not wb_info.get("has_color_matrix", False):
        msg = "DNG lacks ColorMatrix — Custom WB/tint skipped."
        recipe.setdefault("warnings", []).append(msg)
        return "Camera", float(wb_info.get("color_temp", 5200)), 1.0, 0.0

    # ── Temperature ──────────────────────────────────────────────────────
    if kelvin_base is not None:
        wb_temp = kelvin_base + warmth_rel * 8.75
    else:
        wb_temp = float(wb_info.get("color_temp", 5200)) + warmth_rel * 35.0
    wb_temp = max(1500.0, min(25000.0, wb_temp))

    # ── Green / Tint ──────────────────────────────────────────────────────
    # Use camera_parser's ACR-equivalent formula.
    # Green=1.0 is neutral. No per-camera base_green multiplier.
    # +1 tint → green=0.9967 (imperceptible). +150 → 0.667 (full slider).
    try:
        import camera_parser
        wb_green = camera_parser.tint_to_green(combined_tint)
    except ImportError:
        # Fallback: same formula, no import needed
        _K = 1.0 / 300.0
        wb_green = 1.0 / (1.0 + combined_tint * _K)
        wb_green = max(0.20, min(5.00, wb_green))

    return "Custom", wb_temp, wb_green, 0.0

def empty_recipe() -> Dict[str, Any]:
    hsl = {c: {"hue": 0.0, "sat": 0.0, "lum": 0.0}
           for c in ["red","orange","yellow","green","aqua","blue","purple","magenta"]}
    return {
        "ev": 0.0, "brightness": 0.0, "contrast": 0.0,
        "highlights": 0.0, "shadows": 0.0, "whites": 0.0, "blacks": 0.0,
        "saturation": 0.0, "vibrance": 0.0, "warmth": 0.0, "tint": 0.0,
        "green_tint": 0.0, "mag_tint": 0.0,
        "clarity": 0.0, "dehaze": 0.0, "sharpen": 0.0, "sharpen_radius": 0.8,
        "imagemagick_sigmoid_contrast": 0.0, "imagemagick_gamma": 1.0,
        "wavelet_fine": 0.0, "wavelet_medium": 0.0, "wavelet_coarse": 0.0,
        "softglow": 0.0, "softglow_radius": 10.0, "softglow_bright": 150.0,
        "split_highlight_hue": 0.0, "split_highlight_sat": 0.0,
        "split_shadow_hue":    0.0, "split_shadow_sat":    0.0,
        "split_balance": 0.0, "lab_chromaticity": 0.0,
        "wb_kelvin_base": None, "wb_shot_temperature": None,
        "hsl": hsl,
    }

def compile_params_to_recipe(params: Dict[str, float],
                              pre_stats: dict,
                              raw_path: Path,
                              command_text: str) -> Dict[str, Any]:
    r = empty_recipe()

    wb_info = detect_file_type_and_extract_wb(raw_path) if raw_path and raw_path.exists() else None
    r["wb_info"] = wb_info
    r["wb_shot_temperature"] = wb_info["color_temp"] if wb_info else 5200.0

    r["warnings"] = []
    if wb_info and wb_info['type'] == 'dng' and not wb_info.get('has_color_matrix', False):
        gtint = float(params.get("gtint", params.get("green_tint", 0.0)))
        mtint = float(params.get("mtint", params.get("mag_tint",   0.0)))
        warmth = float(params.get("warmth", 0.0))
        kelvin_base = params.get("wb_kelvin_base")
        if gtint > 0 or mtint > 0 or warmth != 0 or kelvin_base is not None:
            r["warnings"].append(
                "DNG lacks ColorMatrix - Custom WB/tint will be skipped to avoid a colour cast."
            )

    exp = compile_exposure(params.get("ev", 0.0), pre_stats, command_text)
    r["ev"] = exp

    h, w = compile_highlights(params.get("highlights", 0.0),
                               params.get("whites",    0.0), exp, command_text)
    r["highlights"] = h
    r["whites"]     = w
    r["shadows"]    = compile_shadows(params.get("shadows", 0.0), exp, command_text)
    r["blacks"]     = compile_blacks(params.get("blacks",   0.0), command_text)

    # Saturation routing
    if any(w2 in command_text.lower() for w2 in ["global saturation","base saturation"]):
        r["saturation"] = params.get("saturation", 0.0)
        r["vibrance"]   = params.get("vibrance",   0.0)
    else:
        sat = params.get("saturation", 0.0)
        r["vibrance"]   = params.get("vibrance", 0.0) + sat * 0.70
        r["saturation"] = sat * 0.30

    r["wb_kelvin_base"] = params.get("wb_kelvin_base")
    r["warmth"] = params.get("warmth", 0.0)
    # The parser uses short names mtint/gtint; the rest of the pipeline
    # (compile_warmth, PP3 emitter, XMP) uses mag_tint/green_tint.
    green_tint = float(params.get("gtint", params.get("green_tint", 0.0)))
    mag_tint   = float(params.get("mtint", params.get("mag_tint",   0.0)))
    r["green_tint"] = green_tint
    r["mag_tint"]   = mag_tint
    r["tint"]       = mag_tint - green_tint

    for k, v in params.items():
        if k.startswith("hsl."):
            _, color, channel = k.split(".")
            r["hsl"][color][channel] = v

    for k in ["wavelet_fine","wavelet_medium","wavelet_coarse",
               "softglow","softglow_radius","softglow_bright",
               "split_highlight_hue","split_highlight_sat",
               "split_shadow_hue","split_shadow_sat","split_balance",
               "lab_chromaticity","sharpen_radius",
               "clarity","dehaze","sharpen","brightness","contrast",
               "imagemagick_sigmoid_contrast","imagemagick_gamma"]:
        if k in params:
            r[k] = params[k]

    return r

# ─────────────────────────────────────────────────────────────────────────────
# PP3 generation
# ─────────────────────────────────────────────────────────────────────────────

def rt_bool(b: bool) -> str:
    return "true" if b else "false"

def rt_curve_from_recipe(recipe: Dict[str, Any]) -> str:
    whites   = float(recipe.get("whites",   0.0)) / 100.0
    blacks   = float(recipe.get("blacks",   0.0)) / 100.0
    contrast = float(recipe.get("contrast", 0.0)) / 100.0
    p0 = [0.0,  clamp(0.0  - blacks   * 0.03, 0.0, 0.08)]
    p1 = [0.25, clamp(0.25 - contrast * 0.04, 0.08, 0.42)]
    p2 = [0.50, 0.50]
    p3 = [0.75, clamp(0.75 + contrast * 0.04 + whites * 0.02, 0.58, 0.92)]
    p4 = [1.0,  clamp(1.0  + whites   * 0.02, 0.92, 1.0)]
    flat = ";".join(f"{x:.6g};{y:.6g}" for x, y in [p0,p1,p2,p3,p4])
    return f"3;{flat};"

def hsv_curve_for_channel(recipe: dict, channel: str) -> str:
    colors    = ["red","orange","yellow","green","aqua","blue","purple","magenta","red"]
    hue_x     = [0.00, 0.08, 0.16, 0.33, 0.50, 0.66, 0.78, 0.88, 1.00]
    unique    = colors[:-1]
    if all(abs(float(recipe["hsl"][c][channel])) < 1e-6 for c in unique):
        return "0;"
    points = []
    for x, c in zip(hue_x, colors):
        raw = float(recipe["hsl"][c][channel])
        if   channel == "sat": y = clamp(0.5 + raw / 100.0 * 0.35, 0.0, 1.0)
        elif channel == "lum": y = clamp(0.5 + raw / 100.0 * 0.35, 0.0, 1.0)
        elif channel == "hue": y = clamp(0.5 + raw / 100.0 * 0.20, 0.0, 1.0)
        else:                  y = 0.5
        points.append((x, y))
    flat = ";".join(f"{x:.6g};{y:.6g}" for x, y in points)
    return f"3;{flat};"

def _write_pp3_base(recipe: Dict[str, Any], pp3_path: Path,
                    camera_ext: str = "") -> None:
    """Lay down the stable PP3 without any colour-module rewrites."""
    pp3_path.parent.mkdir(parents=True, exist_ok=True)
    _ext = camera_ext.lower()

    # HistogramMatching: enable for Custom WB on bodies that need it.
    # Call compile_warmth first to determine if Custom WB will be used,
    # then check the camera profile for hist_match recommendation.
    _ext = camera_ext.lower()
    try:
        _wb_setting_for_hm, _wb_temp_for_hm, _wb_green_for_hm, _wb_bias_for_hm = compile_warmth(
            recipe, camera_ext)
        try:
            import camera_parser
            _model = str(recipe.get("wb_info", {}).get("model", "") or "")
            _profile_hm = {"model": _model, "hist_match": False}
            for _key in camera_parser._MATCH_ORDER:
                if _key.upper() in _model.upper():
                    _entry = camera_parser._CAMERA_REGISTRY[_key]
                    _profile_hm["hist_match"] = bool(_entry.get("hist_match", False))
                    break
            hist_match = "true" if camera_parser.should_histogram_match(
                _profile_hm, _wb_setting_for_hm) else "false"
        except ImportError:
            hist_match = "true" if _ext in (".arw", ".nef", ".nrw") else "false"
    except Exception:
        _wb_setting_for_hm = "Camera"
        _wb_temp_for_hm = 5200.0
        _wb_green_for_hm = 1.0
        _wb_bias_for_hm = 0.0
        hist_match = "false"

    # ApplyGammaBeforeInputProfile: always false.
    # Enabling it for Nikon causes colour matrix to apply to already-gamma
    # data → darker render + cyan cast.  HistogramMatching handles the offset.

    exp      = float(recipe["ev"])
    highlights = float(recipe["highlights"])
    shadows    = float(recipe["shadows"])
    vibrance   = float(recipe["vibrance"])
    clarity    = float(recipe["clarity"])
    dehaze     = float(recipe["dehaze"])
    sharpen    = float(recipe["sharpen"])

    # WB values: already computed above for hist_match determination.
    # Reuse those values instead of calling compile_warmth a second time
    # (which would emit duplicate warnings into recipe["warnings"]).
    wb_setting = _wb_setting_for_hm
    wb_temperature = _wb_temp_for_hm
    wb_green = _wb_green_for_hm
    wb_temp_bias = _wb_bias_for_hm
    del _wb_setting_for_hm, _wb_temp_for_hm, _wb_green_for_hm, _wb_bias_for_hm

    sh_enabled      = abs(highlights) > 1e-6 or abs(shadows) > 1e-6
    highlight_compr = clamp(max(0.0, -highlights) * 0.8, 0, 100)
    shadow_compr    = clamp(max(0.0, shadows)     * 0.6, 0, 100)

    vib_enabled  = abs(vibrance) > 1e-6
    vib_pastels  = clamp(50 + vibrance * 0.8,  0, 100)
    vib_saturated= clamp(50 + vibrance * 0.35, 0, 100)

    h_curve = hsv_curve_for_channel(recipe, "hue")
    s_curve = hsv_curve_for_channel(recipe, "sat")
    v_curve = hsv_curve_for_channel(recipe, "lum")

    cbdl_fine   = float(recipe.get("wavelet_fine",   0.0))
    cbdl_medium = float(recipe.get("wavelet_medium", 0.0))
    cbdl_coarse = float(recipe.get("wavelet_coarse", 0.0))
    cbdl_enabled= rt_bool(abs(cbdl_fine) > 0.01 or abs(cbdl_medium) > 0.01 or abs(cbdl_coarse) > 0.01)
    cbdl_0 = 1.0 + cbdl_fine   / 100.0
    cbdl_1 = 1.0 + cbdl_fine   * 0.8 / 100.0
    cbdl_2 = 1.0 + cbdl_medium / 100.0
    cbdl_3 = 1.0 + cbdl_medium * 0.8 / 100.0
    cbdl_4 = 1.0 + cbdl_coarse / 100.0
    cbdl_5 = 1.0 + cbdl_coarse * 0.8 / 100.0

    split_hl_hue = float(recipe.get("split_highlight_hue", 0.0))
    split_hl_sat = float(recipe.get("split_highlight_sat", 0.0))
    split_sh_hue = float(recipe.get("split_shadow_hue",    0.0))
    split_sh_sat = float(recipe.get("split_shadow_sat",    0.0))
    split_balance= float(recipe.get("split_balance",       0.0))
    split_enabled= rt_bool(split_hl_sat > 0.5 or split_sh_sat > 0.5)

    lab_chroma  = float(recipe.get("lab_chromaticity", 0.0))
    lab_enabled = rt_bool(abs(lab_chroma) > 0.1)
    sharpen_rad = float(recipe.get("sharpen_radius", 0.8))

    content = RT_BASE_PP3.format(
        exposure_ev=exp,
        brightness=float(recipe["brightness"]),
        contrast=float(recipe["contrast"]),
        saturation=float(recipe["saturation"]),
        black=float(recipe["blacks"]),
        highlight_compr=highlight_compr,
        shadow_compr=shadow_compr,
        tone_curve=rt_curve_from_recipe(recipe),
        sh_enabled=rt_bool(sh_enabled),
        sh_highlights=highlights,
        sh_shadows=shadows,
        local_contrast=0.0,
        vibrance_enabled=rt_bool(vib_enabled),
        vibrance_pastels=vib_pastels,
        vibrance_saturated=vib_saturated,
        wb_setting=wb_setting,
        wb_temperature=wb_temperature,
        wb_green=wb_green,
        wb_temp_bias=wb_temp_bias,
        lc_enabled=rt_bool(abs(clarity) > 1e-6),
        clarity=clarity,
        dehaze_enabled=rt_bool(abs(dehaze) > 1e-6),
        dehaze=dehaze,
        sharpen_enabled=rt_bool(sharpen > 0),
        sharpen_amount=sharpen,
        sharpen_radius=sharpen_rad,
        h_curve=h_curve,
        s_curve=s_curve,
        v_curve=v_curve,
        histogram_matching=hist_match,
        cbdl_enabled=cbdl_enabled,
        cbdl_0=cbdl_0, cbdl_1=cbdl_1, cbdl_2=cbdl_2,
        cbdl_3=cbdl_3, cbdl_4=cbdl_4, cbdl_5=cbdl_5,
        split_enabled=split_enabled,
        split_strength=50.0,
        split_balance=split_balance,
        split_hl_hue=split_hl_hue, split_hl_sat=split_hl_sat,
        split_sh_hue=split_sh_hue, split_sh_sat=split_sh_sat,
        lab_enabled=lab_enabled,
        lab_chromaticity=lab_chroma,
    )
    pp3_path.write_text(content.replace("\n", "\r\n"), encoding="utf-8")


# Cached reference to the loaded colour module (or False once a load attempt
# has failed). Initially None = not yet attempted.
_color_module_cache: Any = None


def _load_color_module():
    """Discover and import the lowest-numbered color_N.py at SCRIPT_DIR.
    Returns the module on success, None on failure (no module found or import
    error). Result is cached for the life of the process; clear by setting
    _color_module_cache to None and calling again."""
    global _color_module_cache
    if _color_module_cache is False:
        return None
    if _color_module_cache is not None:
        return _color_module_cache
    try:
        import color_loader
        _color_module_cache = color_loader.load_module(SCRIPT_DIR)
        return _color_module_cache
    except Exception as exc:
        print(f"[photoedit] colour module load failed: {exc}", file=sys.stderr)
        _color_module_cache = False
        return None


def write_pp3(recipe: Dict[str, Any], pp3_path: Path,
              camera_ext: str = "") -> None:
    """Write a PP3 by delegating to the loaded colour module if one exists,
    otherwise emit the stable base PP3 directly."""
    module = _load_color_module()
    if module is not None:
        module.write_pp3(recipe, pp3_path, camera_ext=camera_ext)
        return
    _write_pp3_base(recipe, pp3_path, camera_ext=camera_ext)


def sigmoid_baked_into_pp3(pp3_path: Path) -> bool:
    """Check the marker line a colour module writes at the top of the PP3
    to indicate it consumed the ImageMagick sigmoid parameter into the RT
    tone curve. Used by the spawn path to suppress duplicate IM sigmoid."""
    try:
        with pp3_path.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(4):
                line = fh.readline()
                if not line:
                    break
                if "sigmoid_baked=yes" in line:
                    return True
                if not line.startswith("#"):
                    break
    except OSError:
        pass
    return False


# ---------------------------------------------------------------------------
# XMP generation (Adobe Camera Raw sidecar)
# ---------------------------------------------------------------------------

def _find_xmp_template() -> Optional[Path]:
    """
    Find an XMP template beside photoedit.py.

    Preference order:
      1. template.xmp
      2. any other *.xmp in SCRIPT_DIR, sorted by name

    If no template exists, XMP backup is silently skipped. This keeps PP3/render
    delivery independent from Adobe sidecar backup support.
    """
    preferred = SCRIPT_DIR / "template.xmp"
    if preferred.exists() and preferred.is_file():
        return preferred
    candidates = sorted(
        p for p in SCRIPT_DIR.glob("*.xmp")
        if p.is_file() and p.name.lower() != "template.xmp"
    )
    return candidates[0] if candidates else None


def _set_xmp_attr(xmp: str, key: str, value_str: str) -> str:
    """
    Replace key="..." in XMP text. The key includes the namespace prefix,
    e.g. crs:Exposure2012, so crd:Exposure2012 is not touched.
    If the attribute is absent, inject it into the main crs attribute block.
    """
    pattern = re.compile(rf'({re.escape(key)}=")[^"]*(")')
    result, n = pattern.subn(rf'\g<1>{value_str}\2', xmp)
    if n == 0:
        inject = f'\n   {key}="{value_str}"'
        if '   crs:HasSettings=' in result:
            result = result.replace('   crs:HasSettings=', inject + '\n   crs:HasSettings=', 1)
        else:
            # Fallback: add to the first rdf:Description attribute block.
            result = result.replace('>', inject + '>', 1)
    return result


def _fmt_ev(val: float) -> str:
    return f"{val:.2f}"


def _fmt_int(val: float) -> str:
    return str(int(round(val)))


def _fmt_tint(val: float) -> str:
    v = int(round(val))
    return f"+{v}" if v > 0 else str(v)


def _xml_comment_safe(text: str) -> str:
    return text.replace("--", "- -")


def _insert_xmp_comments(xmp: str, comments: List[str]) -> str:
    if not comments:
        return xmp
    block = "\n".join(f"  <!-- {_xml_comment_safe(c)} -->" for c in comments)
    if "<rdf:RDF" in xmp:
        end = xmp.find(">", xmp.find("<rdf:RDF"))
        if end != -1:
            return xmp[:end + 1] + "\n" + block + xmp[end + 1:]
    return block + "\n" + xmp


def _set_xmp_clamped(xmp: str, comments: List[str], key: str,
                     raw: float, lo: float, hi: float, fmt_fn) -> str:
    clamped = clamp(raw, lo, hi)
    if abs(clamped - raw) > 1e-9:
        comments.append(f"{key} edit was clamped from {raw:g} to {clamped:g}")
    return _set_xmp_attr(xmp, key, fmt_fn(clamped))


_XMP_DIRECT_MAP = [
    ("ev",          "crs:Exposure2012",   _fmt_ev),
    ("contrast",    "crs:Contrast2012",   _fmt_int),
    ("highlights",  "crs:Highlights2012", _fmt_int),
    ("shadows",     "crs:Shadows2012",    _fmt_int),
    ("whites",      "crs:Whites2012",     _fmt_int),
    ("clarity",     "crs:Clarity2012",    _fmt_int),
    ("dehaze",      "crs:Dehaze",         _fmt_int),
    ("vibrance",    "crs:Vibrance",       _fmt_int),
    ("saturation",  "crs:Saturation",     _fmt_int),
]

_HSL_COLORS = [
    ("red", "Red"), ("orange", "Orange"), ("yellow", "Yellow"),
    ("green", "Green"), ("aqua", "Aqua"), ("blue", "Blue"),
    ("purple", "Purple"), ("magenta", "Magenta"),
]
_HSL_CHANNELS = [
    ("hue", "HueAdjustment"),
    ("sat", "SaturationAdjustment"),
    ("lum", "LuminanceAdjustment"),
]

_ORIENTATION_PATTERNS = [
    re.compile(r'\s*tiff:Orientation="[^"]*"'),
    re.compile(r'\s*exif:Orientation="[^"]*"'),
    re.compile(r'\s*crs:Orientation="[^"]*"'),
]


def write_xmp(recipe: Dict[str, Any], raw_path: Path,
              xmp_dir: Optional[Path] = None,
              camera_ext: str = "") -> Dict[str, str]:
    """
    Write the live ACR sidecar and the SEQ-marker backup. Runs early in the
    pipeline (before render).

    Writes:
      {stem}.xmp              live ACR sidecar, in xmp_dir (default raws/)
      {stem}_backup.bak       SEQ marker, same dir, same content

    The post-render backup that ships alongside the JPEG preview is written
    separately by write_xmp_backup_to_select() after the preview lands.

    Missing template is a non-error skip. PP3 and render remain independent.
    """
    return _build_xmp(recipe, raw_path, xmp_dir=xmp_dir,
                      camera_ext=camera_ext, write_bak=True)


def write_xmp_backup_to_select(recipe: Dict[str, Any], raw_path: Path,
                               select_dir: Path,
                               camera_ext: str = "") -> Dict[str, str]:
    """
    Write {stem}_backup.bak into select_dir. Runs after the JPEG preview is
    written so the backup that travels with the preview reflects the same
    pipeline result. Content is identical to the SEQ marker in raws/.

    Returns the same shape as write_xmp(). Missing template -> skipped.
    """
    return _build_xmp(recipe, raw_path, xmp_dir=select_dir,
                      camera_ext=camera_ext, write_bak=True,
                      write_live=False, dng_embed=False,
                      bak_target_dir=select_dir)


def _build_xmp(recipe: Dict[str, Any], raw_path: Path,
               xmp_dir: Optional[Path] = None,
               camera_ext: str = "",
               write_bak: bool = True,
               write_live: bool = True,
               dng_embed: bool = True,
               bak_target_dir: Optional[Path] = None) -> Dict[str, str]:
    """Shared XMP builder. write_live controls {stem}.xmp; write_bak controls
    {stem}_backup.bak; bak_target_dir overrides the bak destination."""
    template_path = _find_xmp_template()
    if template_path is None:
        return {"status": "skipped", "reason": "no_xmp_template"}

    try:
        xmp = template_path.read_text(encoding="utf-8")
        if xmp.startswith("\ufeff"):
            xmp = xmp[1:]
        live_xmp = xmp
        bak_xmp = xmp
    except Exception as exc:
        return {"status": "error", "error": f"template read failed: {exc}"}

    out_dir = Path(xmp_dir) if xmp_dir is not None else raw_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = raw_path.stem
    unclamped = recipe.get("unclamped_params", {}) or {}

    clamp_comments: List[str] = []
    xmp_ranges = {
        "crs:Exposure2012": (-5.0, 5.0),
        "crs:Contrast2012": (-100.0, 100.0),
        "crs:Highlights2012": (-100.0, 100.0),
        "crs:Shadows2012": (-100.0, 100.0),
        "crs:Whites2012": (-100.0, 100.0),
        "crs:Clarity2012": (-100.0, 100.0),
        "crs:Dehaze": (-100.0, 100.0),
        "crs:Vibrance": (-100.0, 100.0),
        "crs:Saturation": (-100.0, 100.0),
    }

    for recipe_key, crs_attr, fmt_fn in _XMP_DIRECT_MAP:
        val = float(recipe.get(recipe_key, 0.0))
        raw_val = float(unclamped.get(recipe_key, val))
        lo, hi = xmp_ranges[crs_attr]
        if raw_val < lo or raw_val > hi:
            clamp_comments.append(f"{crs_attr} edit was clamped from {raw_val:g} to {clamp(raw_val, lo, hi):g}")
        live_xmp = _set_xmp_clamped(live_xmp, clamp_comments, crs_attr, val, lo, hi, fmt_fn)
        bak_xmp = _set_xmp_attr(bak_xmp, crs_attr, fmt_fn(raw_val))

    blacks_rt = float(recipe.get("blacks", 0.0))
    blacks_input = float(unclamped.get("blacks", blacks_rt))
    blacks_raw = blacks_input * 1.667
    blacks_live = blacks_rt * 1.667
    if blacks_raw < -100.0 or blacks_raw > 0.0:
        clamp_comments.append(f"crs:Blacks2012 edit was clamped from {blacks_raw:g} to {clamp(blacks_raw, -100.0, 0.0):g}")
    live_xmp = _set_xmp_clamped(live_xmp, clamp_comments, "crs:Blacks2012",
                                blacks_live, -100.0, 0.0, _fmt_int)
    bak_xmp = _set_xmp_attr(bak_xmp, "crs:Blacks2012", _fmt_int(blacks_raw))

    sharpen_rt = float(recipe.get("sharpen", 0.0))
    if sharpen_rt > 0.0:
        sharpen_input = float(unclamped.get("sharpen", sharpen_rt))
        sharpen_raw = sharpen_input / 2.0
        sharpen_live = sharpen_rt / 2.0
        if sharpen_raw < 0.0 or sharpen_raw > 150.0:
            clamp_comments.append(f"crs:Sharpness edit was clamped from {sharpen_raw:g} to {clamp(sharpen_raw, 0.0, 150.0):g}")
        live_xmp = _set_xmp_clamped(live_xmp, clamp_comments, "crs:Sharpness",
                                    sharpen_live, 0.0, 150.0, _fmt_int)
        bak_xmp = _set_xmp_attr(bak_xmp, "crs:Sharpness", _fmt_int(sharpen_raw))

    _ext = camera_ext.lower() or raw_path.suffix.lower()
    
    # Dynamically inject photoshop:SidecarForExtension
    sidecar_ext = _ext.lstrip('.').upper()
    live_xmp = _set_xmp_attr(live_xmp, "photoshop:SidecarForExtension", sidecar_ext)
    bak_xmp = _set_xmp_attr(bak_xmp, "photoshop:SidecarForExtension", sidecar_ext)

    wb_setting, wb_temp, _wb_green, _wb_bias = compile_warmth(recipe, _ext)
    if wb_setting == "Camera":
        live_xmp = _set_xmp_attr(live_xmp, "crs:WhiteBalance", "As Shot")
        bak_xmp = _set_xmp_attr(bak_xmp, "crs:WhiteBalance", "As Shot")
    else:
        live_xmp = _set_xmp_attr(live_xmp, "crs:WhiteBalance", "Custom")
        bak_xmp = _set_xmp_attr(bak_xmp, "crs:WhiteBalance", "Custom")
        live_xmp = _set_xmp_clamped(live_xmp, clamp_comments, "crs:Temperature",
                                    wb_temp, 1500.0, 25000.0, _fmt_int)
        bak_xmp = _set_xmp_attr(bak_xmp, "crs:Temperature", _fmt_int(wb_temp))

    tint_recipe = float(recipe.get("tint", 0.0))
    tint_input = float(unclamped.get("mag_tint", recipe.get("mag_tint", 0.0))) - float(unclamped.get("green_tint", recipe.get("green_tint", 0.0)))
    tint_raw = tint_input * 1.5
    tint_live = tint_recipe * 1.5
    if tint_raw < -150.0 or tint_raw > 150.0:
        clamp_comments.append(f"crs:Tint edit was clamped from {tint_raw:g} to {clamp(tint_raw, -150.0, 150.0):g}")
    live_xmp = _set_xmp_clamped(live_xmp, clamp_comments, "crs:Tint",
                                tint_live, -150.0, 150.0, _fmt_tint)
    bak_xmp = _set_xmp_attr(bak_xmp, "crs:Tint", _fmt_tint(tint_raw))

    hsl = recipe.get("hsl", {})
    for color_key, color_acr in _HSL_COLORS:
        for chan_key, chan_prefix in _HSL_CHANNELS:
            val = float(hsl.get(color_key, {}).get(chan_key, 0.0))
            attr = f"crs:{chan_prefix}{color_acr}"
            raw_val = float(unclamped.get(f"hsl.{color_key}.{chan_key}", val))
            if raw_val < -100.0 or raw_val > 100.0:
                clamp_comments.append(f"{attr} edit was clamped from {raw_val:g} to {clamp(raw_val, -100.0, 100.0):g}")
            live_xmp = _set_xmp_clamped(live_xmp, clamp_comments, attr,
                                        val, -100.0, 100.0, _fmt_int)
            bak_xmp = _set_xmp_attr(bak_xmp, attr, _fmt_int(raw_val))

    for pat in _ORIENTATION_PATTERNS:
        live_xmp = pat.sub("", live_xmp)
        bak_xmp = pat.sub("", bak_xmp)
    live_xmp = _insert_xmp_comments(live_xmp, clamp_comments)
    bak_xmp = _insert_xmp_comments(bak_xmp, clamp_comments)

    live_path = out_dir / f"{stem}.xmp"
    bak_dir = Path(bak_target_dir) if bak_target_dir is not None else out_dir
    bak_dir.mkdir(parents=True, exist_ok=True)
    bak_path = bak_dir / f"{stem}_backup.bak"
    try:
        if write_live:
            live_path.write_text(live_xmp, encoding="utf-8")
        if write_bak:
            bak_path.write_text(bak_xmp, encoding="utf-8")
    except Exception as exc:
        return {"status": "error", "error": f"write failed: {exc}"}

    # If it is a DNG raw file, embed the XMP directly inside the DNG file itself using exiftool
    if _ext == ".dng" and dng_embed and write_live:
        exiftool = which_any(["exiftool"])
        if not exiftool:
            # Cleanup temporary sidecar
            try:
                live_path.unlink()
            except Exception:
                pass
            return {"status": "error", "error": "exiftool not found — unable to embed XMP in DNG"}
        
        cmd = [exiftool, "-overwrite_original", "-tagsfromfile", str(live_path), "-xmp", str(raw_path)]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=10.0, stdin=subprocess.DEVNULL)
            if res.returncode != 0:
                return {"status": "error", "error": f"exiftool embed failed: {res.stderr}"}
        except Exception as exc:
            return {"status": "error", "error": f"exiftool execution failed: {exc}"}
        finally:
            # Always delete the temporary sidecar file for DNG
            try:
                live_path.unlink()
            except Exception:
                pass

        return {
            "status": "ok",
            "message": "XMP embedded in DNG successfully",
            "dng": str(raw_path),
            "bak": str(bak_path),
            "template": str(template_path),
        }

    result: Dict[str, str] = {
        "status": "ok",
        "message": "XMP backup success",
        "template": str(template_path),
    }
    if write_live:
        result["xmp"] = str(live_path)
    if write_bak:
        result["bak"] = str(bak_path)
    return result

# ---------------------------------------------------------------------------
# Resize helpers (n_preview / x_output)
# ---------------------------------------------------------------------------

DEFAULT_PREVIEW_MP = 1.0  # JPEG preview default size in megapixels


def _identify_dims(path: Path) -> Optional[Tuple[int, int]]:
    """Return (width, height) of an image via ImageMagick identify, or None."""
    magick = which_any(["magick"])
    identify = which_any(["identify"])
    if not magick and not identify:
        return None
    base = [magick, "identify"] if magick else [identify]
    try:
        cp = subprocess.run(base + ["-format", "%w %h", str(path)],
                            capture_output=True, text=True, timeout=10,
                            stdin=subprocess.DEVNULL)
        parts = cp.stdout.strip().split()
        if len(parts) >= 2:
            return int(parts[0]), int(parts[1])
    except Exception:
        pass
    return None


def _resize_args_for_mp(source_dims: Optional[Tuple[int, int]],
                        target_mp: Optional[float]) -> List[str]:
    """
    Return ImageMagick -resize args to bring an image to target_mp megapixels.
    Silently clamps to source size when target_mp exceeds it. Floor 1.0 MP.
    Returns [] if no resize is needed (target >= source).
    """
    if target_mp is None or source_dims is None:
        return []
    sw, sh = source_dims
    source_mp = (sw * sh) / 1_000_000.0
    target = max(1.0, float(target_mp))
    if target >= source_mp:
        return []  # clamp to source, no-op
    scale = (target / source_mp) ** 0.5
    new_w = max(1, int(round(sw * scale)))
    new_h = max(1, int(round(sh * scale)))
    return ["-resize", f"{new_w}x{new_h}"]


# ---------------------------------------------------------------------------
# ImageMagick command builders
# ---------------------------------------------------------------------------

def _im_base() -> Tuple[List[str], str]:
    magick  = which_any(["magick"])
    convert = which_any(["convert"])
    if not magick and not convert:
        raise RuntimeError("ImageMagick not found: need magick or convert")
    return ([magick] if magick else [convert]), ("magick" if magick else "convert")

def _orton_args(recipe: Dict[str, Any]) -> List[str]:
    softglow = float(recipe.get("softglow", 0.0))
    if softglow <= 0:
        return []
    opacity    = int(round(clamp(softglow, 1, 100)))
    sigma      = clamp(float(recipe.get("softglow_radius", 10.0)), 1, 50)
    bright_pct = clamp(float(recipe.get("softglow_bright", 150.0)), 50, 300)
    # IM7: sub-group ( starts with empty image list.
    # +clone pulls one image from the outer stack into the group.
    # -evaluate multiply brightens it, -gaussian-blur diffuses it.
    # ) closes the group, pushing the glow as a second image onto the outer stack.
    # Outer stack is now [base, glow] — one -composite with Dissolve blends them.
    bright_mult = clamp(bright_pct / 100.0, 0.5, 3.0)
    return [
        "(",
            "+clone",
            "-evaluate", "multiply", f"{bright_mult:.4g}",
            "-gaussian-blur", f"0x{sigma:.1f}",
        ")",
        "-compose", "Dissolve",
        "-define", f"compose:args={opacity}",
        "-composite",
    ]

def _tone_args(recipe: Dict[str, Any]) -> List[str]:
    args = []
    gamma = float(recipe.get("imagemagick_gamma", 1.0))
    if abs(gamma - 1.0) > 1e-6:
        args += ["-gamma", f"{gamma:.6g}"]
    sig = float(recipe.get("imagemagick_sigmoid_contrast", 0.0))
    if abs(sig) > 1e-6:
        op = "-sigmoidal-contrast" if sig > 0 else "+sigmoidal-contrast"
        args += [op, f"{abs(sig):.6g}x50%"]
    return args

def build_im_command(intermediate: Path, final_png: Path,
                     recipe: Dict[str, Any], output_8bit: bool = False,
                     resize_args: Optional[List[str]] = None) -> List[str]:
    base, _ = _im_base()
    depth = "8" if output_8bit else "16"
    png_prefix = "PNG24:" if output_8bit else "PNG64:"
    return (base + [str(intermediate), "-colorspace", "sRGB", "-depth", depth]
            + (resize_args or [])
            + _tone_args(recipe)
            + _orton_args(recipe)
            + [f"{png_prefix}{final_png}"])


def build_im_preview_command(intermediate: Path, preview_jpg: Path,
                              recipe: Dict[str, Any],
                              resize_args: Optional[List[str]] = None) -> List[str]:
    base, _ = _im_base()
    return (base + [str(intermediate), "-colorspace", "sRGB", "-depth", "8"]
            + (resize_args or [])
            + _tone_args(recipe)
            + _orton_args(recipe)
            + ["-define", "jpeg:extent=2000kb", str(preview_jpg)])

# ─────────────────────────────────────────────────────────────────────────────
# Render
# ─────────────────────────────────────────────────────────────────────────────

def render(raw_path: Path, recipe: Dict[str, Any],
           out_dir: Path, keep_intermediate: bool = False,
           output_8bit: bool = False,
           n_preview_mp: Optional[float] = None,
           x_output_mp: Optional[float] = None,
           preview_dir: Optional[Path] = None,
           ) -> Dict[str, Any]:
    """
    Full pipeline: RT -> TIFF -> PNG64 + JPEG preview, then post-render
    XMP backup to select_dir.

    n_preview_mp: target megapixels for the JPEG preview. Floor 1.0.
                  Default 1.0 if None. Silently clamped to source dims.
    x_output_mp:  target megapixels for the final PNG. Floor 1.0.
                  Default None = source size. Silently clamped to source dims.
    preview_dir:  destination for the post-render XMP backup. Defaults to
                  raw_path.parent when None.
    """
    rt = which_any(["rawtherapee-cli"])
    if not rt:
        raise RuntimeError("rawtherapee-cli not found")

    stem         = raw_path.stem
    pp3_path     = out_dir / "recipes"      / f"{stem}.pp3"
    intermediate = out_dir / "intermediate" / f"{stem}.tif"
    final_png    = out_dir                  / f"{stem}_edited.png"
    preview_jpg  = out_dir / "output"       / f"{stem}_edited.jpg"

    for p in [intermediate.parent, final_png.parent, preview_jpg.parent]:
        p.mkdir(parents=True, exist_ok=True)

    write_pp3(recipe, pp3_path, camera_ext=raw_path.suffix.lower())

    rt_bit_depth = "-b8" if output_8bit else "-b16"
    rt_cmd = [rt, "-o", str(intermediate.absolute()),
              "-p", str(pp3_path.absolute()),
              "-t", rt_bit_depth, "-Y", "-c", str(raw_path.absolute())]
    run(rt_cmd, check=True)
    if not intermediate.exists():
        raise RuntimeError(f"RT did not create intermediate TIFF: {intermediate}")

    iv = verify_intermediate(intermediate)
    if not iv["ok"]:
        raise RuntimeError(f"Intermediate TIFF failed verification: {iv['note']}")

    source_dims = _identify_dims(intermediate)

    png_resize = _resize_args_for_mp(source_dims, x_output_mp)
    im_cmd = build_im_command(intermediate, final_png, recipe,
                              output_8bit=output_8bit, resize_args=png_resize)
    run(im_cmd, check=True)
    if not final_png.exists():
        raise RuntimeError(f"IM did not create final PNG: {final_png}")

    preview_mp = DEFAULT_PREVIEW_MP if n_preview_mp is None else n_preview_mp
    prev_resize = _resize_args_for_mp(source_dims, preview_mp)
    prev_cmd = build_im_preview_command(intermediate, preview_jpg, recipe,
                                         resize_args=prev_resize)
    run(prev_cmd, check=True)

    # Post-render proof image into select/. The SEQ marker _backup.bak in
    # raws/ from the earlier write_xmp() call is the only file SEQ needs.
    # Here we land a glanceable PNG next to the original preview so the
    # operator's file-browser thumbnail shows what edits were applied.
    # The filename suffix is LOW / MID / HIGH, picked from the recipe's
    # normalised edit weight; see proof_image.proof_bucket().
    select_dir = Path(preview_dir) if preview_dir is not None else raw_path.parent
    cand_preview = select_dir / f"{stem}.jpg"
    if not cand_preview.exists():
        cand_preview = select_dir / f"{stem}.png"
    try:
        import proof_image as _proof_image
        post_bak = _proof_image.build_proof_image(
            recipe=recipe,
            source_select_jpg=cand_preview if cand_preview.exists() else None,
            out_dir=select_dir,
            stem=stem,
            preview_for_histogram=preview_jpg if preview_jpg.exists() else None,
        )
    except Exception as exc:
        post_bak = {"status": "error", "error": f"proof skipped: {exc}"}

    if not keep_intermediate and intermediate.exists():
        try:
            intermediate.unlink()
        except Exception:
            pass

    return {
        "pp3_path":            str(pp3_path),
        "intermediate_path":   str(intermediate) if keep_intermediate else None,
        "final_png":           str(final_png),
        "preview_jpg":         str(preview_jpg),
        "rt_cmd":              rt_cmd,
        "im_cmd":              im_cmd,
        "intermediate_verify": iv,
        "render_depth":        "8bit" if output_8bit else "16bit",
        "source_dims":         source_dims,
        "preview_mp_target":   preview_mp,
        "x_output_mp_target":  x_output_mp,
        "proof_image":         post_bak,
    }

# ─────────────────────────────────────────────────────────────────────────────
# Compact model-facing JSON
# ─────────────────────────────────────────────────────────────────────────────

def _colour_summary(recipe: Dict[str, Any], camera_ext: str) -> Dict[str, Any]:
    """Tight colour summary for the model — only non-trivial values."""
    wb_setting, wb_temp, wb_green, _ = compile_warmth(recipe, camera_ext)
    out: Dict[str, Any] = {
        "wb_setting":  wb_setting,
        "wb_temp_K":   round(wb_temp, 0),
        "wb_green":    round(wb_green, 4),
        "ev":          round(float(recipe["ev"]), 3),
    }
    for k in ["brightness","contrast","saturation","vibrance",
              "highlights","shadows","whites","blacks",
              "clarity","dehaze","sharpen","lab_chromaticity"]:
        v = float(recipe.get(k, 0.0))
        if abs(v) > 0.1:
            out[k] = round(v, 1)
    for k in ["green_tint", "mag_tint"]:
        v = float(recipe.get(k, 0.0))
        if abs(v) > 0.1:
            out[k] = round(v, 0)
    # HSL non-zero channels — keys as underscore (hsl_red_sat) for model consistency
    hsl_out = {}
    for colour in ["red","orange","yellow","green","aqua","blue","purple","magenta"]:
        for ch in ["hue","sat","lum"]:
            v = float(recipe["hsl"][colour][ch])
            if abs(v) > 0.1:
                hsl_out[f"hsl_{colour}_{ch}"] = round(v, 1)
    if hsl_out:
        out["hsl"] = hsl_out
    # Wavelet
    for k in ["wavelet_fine","wavelet_medium","wavelet_coarse"]:
        v = float(recipe.get(k, 0.0))
        if abs(v) > 0.1: out[k] = round(v, 1)
    # Split toning
    for k in ["split_highlight_hue","split_highlight_sat",
               "split_shadow_hue","split_shadow_sat","split_balance"]:
        v = float(recipe.get(k, 0.0))
        if abs(v) > 0.1: out[k] = round(v, 1)
    # IM
    for k in ["imagemagick_gamma","imagemagick_sigmoid_contrast","softglow"]:
        v = float(recipe.get(k, 1.0 if k == "imagemagick_gamma" else 0.0))
        ref = 1.0 if k == "imagemagick_gamma" else 0.0
        if abs(v - ref) > 1e-4: out[k] = round(v, 4)
    return out

def build_response(
    status:           str,
    parsed:           ParsedEdit,
    raw_path:         Path,
    preview_path:     Optional[Path],
    recipe:           Dict[str, Any],
    baseline_verify:  Optional[Dict[str, Any]],
    render_result:    Optional[Dict[str, Any]],
    error:            Optional[str],
    xmp_result:       Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    The only thing that goes back to the MCP caller.
    Tight, actionable, no noise.
    """
    camera_ext = raw_path.suffix.lower()

    resp: Dict[str, Any] = {
        "status":       status,
        "raw":          str(raw_path),
        "camera_format":camera_ext.lstrip(".").upper(),
        "prompt":       parsed.raw_text,
    }

    if baseline_verify is not None:
        resp["baseline_verify"] = baseline_verify

    # In dry-run or pre-flight: return compiled colour decisions for model review
    resp["colour_summary"] = _colour_summary(recipe, camera_ext)

    if render_result:
        resp["output_png"]     = render_result["final_png"]
        resp["output_preview"] = render_result["preview_jpg"]
        if render_result.get("render_depth"):
            resp["render_depth"] = render_result["render_depth"]
        if render_result.get("intermediate_path"):
            resp["intermediate_tif"] = render_result["intermediate_path"]
        iv = render_result.get("intermediate_verify")
        if iv:
            # strip raw quantum stats — the note is sufficient for the model
            resp["intermediate_verify"] = {"ok": iv["ok"], "note": iv["note"]}
        resp["pp3"] = render_result["pp3_path"]

    if xmp_result and xmp_result.get("status") == "ok":
        if xmp_result.get("dng"):
            resp["xmp_status"] = "XMP embedded in DNG success"
        else:
            resp["xmp_status"] = "XMP backup success"
            resp["xmp"] = xmp_result.get("xmp")
            resp["xmp_bak"] = xmp_result.get("bak")
    elif xmp_result and xmp_result.get("status") == "error":
        resp["xmp_error"] = xmp_result.get("error")

    if error:
        resp["error"] = error

    # Parse notes — only unusual ones (not routine token matches)
    notable = [n for n in parsed.notes
               if not n.startswith("token:") and not n.startswith("regex:")]
    if recipe.get("warnings"):
        notable.extend(recipe["warnings"])
    if notable:
        resp["parse_notes"] = notable

    return resp

# ─────────────────────────────────────────────────────────────────────────────
# Core process function
# ─────────────────────────────────────────────────────────────────────────────

def _strip_size_flag(edit_text: str, flag: str
                     ) -> Tuple[str, Optional[float]]:
    """Strip `<flag> <N>` from edit_text and return (clean_text, value).
    Accepts colon/equals/whitespace separators. Floor 1.0; bare or malformed
    matches yield no value but are still stripped."""
    pattern = re.compile(rf"\b{re.escape(flag)}[:\s=_-]+([0-9]+(?:\.[0-9]+)?)\b",
                         re.IGNORECASE)
    m = pattern.search(edit_text)
    value: Optional[float] = None
    if m:
        try:
            value = max(1.0, float(m.group(1)))
        except ValueError:
            value = None
        edit_text = (edit_text[:m.start()] + " " + edit_text[m.end():])
    # Also strip bare flag token left behind
    edit_text = re.sub(rf"\b{re.escape(flag)}\b", " ", edit_text, flags=re.IGNORECASE)
    edit_text = " ".join(edit_text.split())
    return edit_text, value


def process_one(edit_text: str,
                raw_dir:     Path,
                preview_dir: Path,
                out_dir:     Path,
                dry_run:     bool = False,
                keep_intermediate: bool = False,
                output_8bit: bool = False,
                n_preview_mp: Optional[float] = None,
                x_output_mp:  Optional[float] = None,
                ) -> Tuple[int, Dict[str, Any]]:

    # Strip operator flags from the prompt before grammar parsing.
    # These do not surface to the model; they live in the edit-prompt syntax
    # as operator overrides and are CLI-replayable.
    edit_text, n_from_prompt = _strip_size_flag(edit_text, "n_preview")
    edit_text, x_from_prompt = _strip_size_flag(edit_text, "x_output")
    if n_from_prompt is not None:
        n_preview_mp = n_from_prompt
    if x_from_prompt is not None:
        x_output_mp = x_from_prompt
    prompt_lower = edit_text.lower()

    # 8-bit / 8full / 8inter are now handled as proper control aliases
    # by parse_edit_text. No regex stripping needed — the parser resolves
    # them and the recipe flags are extracted after compilation.

    # Overwrite support: overwrite, overwrite enable, overwrite:enable, etc.
    if re.search(r"\boverwrite\b", prompt_lower):
        # Strip from edit_text
        clean_text = edit_text
        for flag in [r"\boverwrite[:\s_-]+enable\b",
                     r"\boverwrite[:\s_-]+disable\b",
                     r"\boverwrite\b"]:
            clean_text = re.sub(flag, "", clean_text, flags=re.I)
        edit_text = " ".join(clean_text.split())

    parsed      = parse_edit_text(edit_text)
    raw_path    = resolve_raw(parsed.target, raw_dir)
    camera_ext  = raw_path.suffix.lower()
    preview_path= resolve_preview(raw_path, preview_dir)

    # ── Baseline verification ────────────────────────────────────────────────
    # The model was shown the select/ JPEG as its reference frame.
    # Before doing anything, confirm it matches the RAW it's about to edit.
    baseline_verify: Optional[Dict[str, Any]] = None
    if preview_path:
        baseline_verify = verify_baseline(preview_path)
        if not baseline_verify["ok"]:
            print(f"WARNING baseline_verify: {baseline_verify['note']}",
                  file=sys.stderr)

    # Luma stats from the select JPEG drive the exposure compiler. With no
    # preview present, fall back to a neutral 43% mean instead of {} (which
    # the compiler would read as 0% and treat as "very dark", silently
    # injecting +0.60 EV). The server uses the same fallback so CLI and MCP
    # paths emit byte-identical PP3s for the same prompt.
    _FALLBACK_PRE_STATS = {"mean_quantum": 28000.0, "stddev_quantum": 12000.0,
                            "min_quantum": 0.0, "max_quantum": 65535.0}
    pre_stats = (identify_stats(preview_path) if preview_path
                 else _FALLBACK_PRE_STATS)

    # ── Compile recipe ───────────────────────────────────────────────────────
    recipe = compile_params_to_recipe(
        parsed.params, pre_stats, raw_path, parsed.raw_text)
    recipe["unclamped_params"] = dict(parsed.raw_params)

    # ── Resolve 8-bit output controls from parsed params ─────────────────────
    # output_8bit: 8-bit TIFF intermediate + 8-bit PNG output
    # output_8full: 8-bit output at full resolution (no resize)
    # output_8inter: 8-bit intermediate TIFF, keep intermediate file
    # These are in parsed.params (from the control parser) but NOT in recipe
    # (compile_params_to_recipe doesn't copy them — they're pipeline flags).
    _recipe_8bit = bool(parsed.params.get("output_8bit", False))
    _recipe_8full = bool(parsed.params.get("output_8full", False))
    _recipe_8inter = bool(parsed.params.get("output_8inter", False))
    if _recipe_8full:
        _recipe_8bit = True  # 8full implies 8bit
        n_preview_mp = None  # disable resize
        x_output_mp = None
    if _recipe_8inter:
        _recipe_8bit = True  # 8inter implies 8bit
        keep_intermediate = True
    output_8bit = output_8bit or _recipe_8bit

    # ── XMP backup sidecar: independent from PP3/render. Missing template is
    # a silent skip; successful writes are surfaced to the model.
    xmp_result = write_xmp(recipe, raw_path, raw_path.parent, camera_ext=camera_ext)

    # ── Dry run: write PP3, return summary without rendering ─────────────────
    if dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)
        pp3_path = out_dir / "recipes" / f"{raw_path.stem}.pp3"
        write_pp3(recipe, pp3_path, camera_ext=camera_ext)
        resp = build_response(
            status="dry_run",
            parsed=parsed,
            raw_path=raw_path,
            preview_path=preview_path,
            recipe=recipe,
            baseline_verify=baseline_verify,
            render_result={"pp3_path": str(pp3_path), "final_png": None,
                           "preview_jpg": None, "intermediate_path": None,
                           "intermediate_verify": None,
                           "render_depth": "8bit" if output_8bit else "16bit"},
            error=None,
            xmp_result=xmp_result,
        )
        return 0, resp

    # ── Full render ──────────────────────────────────────────────────────────
    render_result = None
    error         = None
    status        = "ok"
    try:
        ki = parsed.keep_intermediate or keep_intermediate
        render_result = render(raw_path, recipe, out_dir,
                               keep_intermediate=ki,
                               output_8bit=output_8bit,
                               n_preview_mp=n_preview_mp,
                               x_output_mp=x_output_mp,
                               preview_dir=preview_dir)
    except Exception as e:
        status = "error"
        error  = str(e)
        print(f"ERROR: {e}", file=sys.stderr)
        # Delete recipe, PNG, preview, and intermediate TIFF on failure to avoid stale/corrupt files
        stem = raw_path.stem
        for p in [
            out_dir / "recipes" / f"{stem}.pp3",
            out_dir / "intermediate" / f"{stem}.tif",
            out_dir / f"{stem}_edited.png",
            out_dir / "output" / f"{stem}_edited.jpg"
        ]:
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass

    resp = build_response(
        status=status,
        parsed=parsed,
        raw_path=raw_path,
        preview_path=preview_path,
        recipe=recipe,
        baseline_verify=baseline_verify,
        render_result=render_result,
        error=error,
        xmp_result=xmp_result,
    )
    return (0 if status == "ok" else 2), resp

# ─────────────────────────────────────────────────────────────────────────────
# CLI entry point
# ─────────────────────────────────────────────────────────────────────────────

def list_controls() -> None:
    """Print all control surfaces."""
    for name in sorted(CONTROL_DOC):
        meta    = CONTROL_DOC[name]
        aliases = ", ".join(meta.get("aliases", []))
        rng     = meta.get("range", "")
        note    = meta.get("notes", "")
        print(f"{name:32s} {str(rng):18s}  {meta.get('kind',''):10s}  aliases: {aliases}")
        if note:
            print(f"    {note}")

def check_deps() -> int:
    missing = False
    tmpl = _find_xmp_template()
    print(f"  {'xmp template':20s}: {tmpl or 'NOT FOUND (XMP backup skipped)'}", file=sys.stderr)
    for dep in ["rawtherapee-cli", "magick", "convert", "exiftool"]:
        found = which_any([dep])
        status = found or "NOT FOUND"
        print(f"  {dep:20s}: {status}", file=sys.stderr)
        if not found and dep not in ("convert",):  # convert is IM fallback
            missing = True
    return 1 if missing else 0

def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(
        description="Batonpass — natural-language RAW edit via RawTherapee + ImageMagick")
    ap.add_argument("edit", nargs="*",
                    help="edit prompt: 'FILENAME adjustments…'")
    ap.add_argument("--raw-dir",     default=str(DEFAULT_RAW_DIR))
    ap.add_argument("--preview-dir", default=str(DEFAULT_PREVIEW_DIR))
    ap.add_argument("--out-dir",     default=str(DEFAULT_OUT_DIR))
    ap.add_argument("--dry-run",     action="store_true",
                    help="write PP3 only, return colour summary — no render")
    ap.add_argument("--KI", dest="keep_intermediate", action="store_true",
                    help="keep intermediate TIFF after render")
    ap.add_argument("--8bit", "--eight-bit", dest="output_8bit", action="store_true",
                    help="8-bit TIFF intermediate and 8-bit PNG output")
    ap.add_argument("--n-preview", dest="n_preview_mp", type=float, default=None,
                    help="JPEG preview target megapixels. Default 1.0. "
                         "Floor 1.0; silently clamps to source size if larger.")
    ap.add_argument("--x-output", dest="x_output_mp", type=float, default=None,
                    help="Final PNG target megapixels. Default = source size. "
                         "Floor 1.0; silently clamps to source size if larger. "
                         "Stacks with --8bit.")
    ap.add_argument("--list-controls", action="store_true")
    ap.add_argument("--check-deps",    action="store_true")
    ap.add_argument("--extract-preview", metavar="RAW",
                    help="extract embedded JPEG from RAW and print path")
    ns = ap.parse_args(argv)

    if ns.list_controls:
        list_controls()
        return 0

    if ns.check_deps:
        return check_deps()

    if ns.extract_preview:
        rp  = Path(ns.extract_preview)
        out = Path(ns.out_dir) / "select" / f"{rp.stem}.jpg"
        got = extract_preview_from_raw(rp, out)
        print(json.dumps({"extracted": str(got) if got else None}))
        return 0 if got else 1

    if not ns.edit:
        ap.error("provide edit prompt text, --list-controls, or --check-deps")

    edit_text = " ".join(ns.edit)

    # SEQ mode — first token "SEQ" picks the next raw under ./raws (relative
    # to this script) whose corresponding {stem}_backup.bak does not yet
    # exist beside it. Sorting is natural-by-name. The remainder of the
    # prompt is preserved verbatim.
    toks = edit_text.split(None, 1)
    if toks and toks[0].strip().upper() == "SEQ":
        try:
            from mask_common import seq_target_raw as _seq_target_raw  # type: ignore
        except Exception as ie:
            print(json.dumps({"status": "error",
                              "error": f"SEQ requires mask_common: {ie}"}))
            return 2
        script_dir = Path(__file__).resolve().parent
        # EDITOR: advance the sequence and PIN this frame so a later
        # SEQ / SEQ_edited mask follows the SAME raw (advance=True).
        seq_raw = _seq_target_raw(script_dir=script_dir, base_dir=script_dir,
                                  advance=True)
        if seq_raw is None:
            print(json.dumps({"status": "error",
                              "error": "SEQ: every raw under ./raws already has *_backup.bak"}))
            return 2
        remainder = toks[1] if len(toks) > 1 else ""
        edit_text = f"{seq_raw.stem} {remainder}".strip()
        print(json.dumps({"status": "info",
                          "seq_selected": str(seq_raw)}), flush=True)

    rc, result = process_one(
        edit_text,
        raw_dir=Path(ns.raw_dir),
        preview_dir=Path(ns.preview_dir),
        out_dir=Path(ns.out_dir),
        dry_run=ns.dry_run,
        keep_intermediate=ns.keep_intermediate,
        output_8bit=ns.output_8bit,
        n_preview_mp=ns.n_preview_mp,
        x_output_mp=ns.x_output_mp,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return rc


def ensure_dependencies() -> None:
    missing = []
    if not which_any(["rawtherapee-cli"]):
        missing.append("rawtherapee-cli — install from rawtherapee.com")
    if not which_any(["magick"]) and not which_any(["convert"]):
        missing.append("ImageMagick — install from imagemagick.org")
    if missing:
        print(json.dumps({"status": "error", "missing_deps": missing}))
        sys.exit(1)


if __name__ == "__main__":
    try:
        ensure_dependencies()
        sys.exit(main())
    except Exception as e:
        print(json.dumps({"status": "error", "error": str(e)}))
        sys.exit(1)
