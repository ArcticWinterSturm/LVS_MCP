#!/usr/bin/env python3
"""
batonpass_runner.py  —  Batonpass Render Runner
──────────────────────────────────────────────────────────────────────────────
Internal name : Batonpass
Version       : 1.0.2
License       : AGPLv3
Developer     : ArcticWinter
──────────────────────────────────────────────────────────────────────────────

Spawned by photo_server.py as a DETACHED subprocess.
Shows a VISIBLE Tkinter window with real-time render progress.
Runs rawtherapee-cli then ImageMagick.
The AI / MCP server has already returned "command_landed" before this starts.

Window stays open after completion so the user can see the result.
User closes it manually when done.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

# Bridge user-site / system-site so Pillow, fastmcp, and friends are visible
# when this script runs under `uvx python ...` (the Qwen Studio configuration).
# Must run before any third-party import.
try:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from site_bridge import bridge_user_site
    bridge_user_site()
except Exception:
    pass

def _clean_path(value: str) -> Path:
    return Path(os.path.normpath(str(value))).expanduser()

# ─────────────────────────────────────────────────────────────────────────────
# Tkinter bootstrap
# ─────────────────────────────────────────────────────────────────────────────

try:
    import tkinter as tk
    from tkinter import font as tkfont
    _HAS_TK = True
except ImportError:
    _HAS_TK = False


# ─────────────────────────────────────────────────────────────────────────────
# Colour palette — black / gold / silver with text glow
# ─────────────────────────────────────────────────────────────────────────────

C_BG      = "#070707"   # deep matte black
C_PANEL   = "#111114"   # slightly lifted panel black
C_ACCENT  = "#d4af37"   # gold accent (wordmark)
C_ACCENT2 = "#c0c0c0"   # silver secondary accent
C_TEXT    = "#f5efd6"   # warm off-white text
C_DIM     = "#8a8270"   # muted secondary text
C_OK      = "#d4af37"   # gold tick
C_WARN    = "#ffd76b"   # bright gold warning
C_ERR     = "#ff5a7a"   # error red — kept for legibility
C_STEP_A  = "#1a1208"   # step active bg (warm black)
C_STEP_D  = "#0a0a0d"   # step done / waiting bg
C_BAR_BG  = "#0a0a0d"   # progress bar bg
C_BAR_FG  = "#d4af37"   # progress bar fill (gold)
C_GLOW_GOLD   = "#fff2c2"   # soft gold halo
C_GLOW_SILVER = "#e6e6e6"   # soft silver halo

# ── Elegant flat-card scheme (matches Rifinire's calm cards) ────────────────
# Black background; the per-step ACCENT (left + right rail and icon) is the
# only colour: YELLOW when the step is complete, RED while it is active. The
# "⬡ Batonpass" wordmark stays gold, in the same title font as Rifinire.
C_CARD_RESTING = "#0c0c0f"   # pending card body
C_CARD_ACTIVE  = "#16100a"   # active card body (faint warm lift on black)
C_CARD_DONE    = "#0d0d10"   # completed card body
C_RAIL_DONE    = "#e6c84d"   # yellow — completed
C_RAIL_ACTIVE  = "#e0556a"   # red — active
C_RAIL_IDLE    = "#3a3a42"   # grey — waiting
C_HINT         = "#7d7768"   # muted text for pending steps

# Wordmark icon. The old ⬡ hexagon is replaced; ❖ reads as a stylised
# aperture/jewel and suits a photo-render marquee. Change here if desired.
WORDMARK_ICON = "❖"


# ─────────────────────────────────────────────────────────────────────────────
# Steps definition
# ─────────────────────────────────────────────────────────────────────────────

STEPS = [
    ("verify",    "① Verifying files & PP3"),
    ("rawtherapee","② Rendering RAW  (rawtherapee-cli)"),
    ("imagemagick","③ Converting to PNG  (ImageMagick)"),
    ("preview",   "④ Writing JPEG preview"),
    ("done",      "⑤ Complete"),
]


# ─────────────────────────────────────────────────────────────────────────────
# Utilities
# ─────────────────────────────────────────────────────────────────────────────

def _which(names: List[str]) -> Optional[str]:
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import photoedit
        p = photoedit.which_any(names)
        if p:
            return p
    except Exception:
        pass
    import shutil
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    fb = {
        "rawtherapee-cli": ["/usr/bin/rawtherapee-cli",
                             "/usr/local/bin/rawtherapee-cli"],
        "magick":  ["/usr/bin/magick", "/usr/local/bin/magick"],
        "convert": ["/usr/bin/convert", "/usr/local/bin/convert"],
    }
    for n in names:
        for path in fb.get(n, []):
            if os.path.exists(path):
                return path
    return None


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


# ─────────────────────────────────────────────────────────────────────────────
# Glow-text helper — paints a string several times with a halo colour at
# small offsets so the foreground appears to glow. Used everywhere the
# Batonpass UI needs the gold-on-black "Hollywood marquee" treatment.
# ─────────────────────────────────────────────────────────────────────────────

def _hex_to_rgb(h: str) -> tuple:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _rgb_to_hex(rgb) -> str:
    return "#%02x%02x%02x" % rgb


def _blend(a: str, b: str, t: float) -> str:
    ar, ag, ab = _hex_to_rgb(a)
    br, bg, bb = _hex_to_rgb(b)
    return _rgb_to_hex((
        int(ar * (1 - t) + br * t),
        int(ag * (1 - t) + bg * t),
        int(ab * (1 - t) + bb * t),
    ))


def _glow_text(canvas, x: int, y: int, text: str, *, font,
               fill: str, glow: str, anchor: str = "w",
               steps: int = 3) -> int:
    for r in range(steps, 0, -1):
        for dx, dy in ((-r, 0), (r, 0), (0, -r), (0, r),
                       (-r, -r), (r, r), (-r, r), (r, -r)):
            canvas.create_text(
                x + dx, y + dy, text=text, font=font,
                fill=glow, anchor=anchor,
            )
    return canvas.create_text(
        x, y, text=text, font=font, fill=fill, anchor=anchor,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Render worker  (runs in a thread; posts messages to the UI queue)
# ─────────────────────────────────────────────────────────────────────────────

def _render_worker(args: argparse.Namespace,
                   q: "queue.Queue[dict]") -> None:
    """
    All heavy lifting happens here in a background thread.
    Posts status dicts to q for the Tkinter thread to consume.
    """
    def post(step: str, state: str, msg: str = "", log: str = ""):
        q.put({"step": step, "state": state, "msg": msg, "log": log})

    raw_path  = _clean_path(args.raw)
    pp3_path  = _clean_path(args.pp3)
    out_dir   = _clean_path(args.out_dir)
    stem      = raw_path.stem

    intermediate = out_dir / "intermediate" / f"{stem}.tif"
    final_png    = out_dir / f"{stem}_edited.png"
    preview_jpg  = out_dir / "output" / f"{stem}_edited.jpg"
    render_8bit  = bool(getattr(args, "eight_bit", False))
    rt_bit_depth = "-b8" if render_8bit else "-b16"
    im_depth     = "8" if render_8bit else "16"
    png_prefix   = "PNG24:" if render_8bit else "PNG64:"

    intermediate.parent.mkdir(parents=True, exist_ok=True)
    final_png.parent.mkdir(parents=True, exist_ok=True)
    preview_jpg.parent.mkdir(parents=True, exist_ok=True)

    # ── Step 1: verify ───────────────────────────────────────────────────────
    post("verify", "active", "Checking RAW and PP3…")
    time.sleep(0.2)   # tiny pause so window renders first

    errors: List[str] = []
    if not raw_path.exists():
        errors.append(f"RAW not found: {raw_path}")
    if not pp3_path.exists():
        errors.append(f"PP3 not found: {pp3_path}")
    else:
        text = pp3_path.read_text(encoding="utf-8", errors="replace")
        required = ["[Version]", "[Exposure]", "[White Balance]",
                    "[ColorToning]"]
        for sec in required:
            if sec not in text:
                errors.append(f"PP3 missing section: {sec}")

    if errors:
        post("verify", "error", "\n".join(errors))
        return

    # Generate and backup XMP in the runner process
    xmp_msg = ""
    xmp_log = ""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import photoedit
        preview_path = photoedit.resolve_preview(raw_path, Path(args.preview_dir) if args.preview_dir else raw_path.parent)
        pre_stats = photoedit.identify_stats(preview_path) if preview_path else {}
        parsed = photoedit.parse_edit_text(args.prompt)
        recipe = photoedit.compile_params_to_recipe(parsed.params, pre_stats, raw_path, parsed.raw_text)
        recipe["unclamped_params"] = dict(getattr(parsed, "raw_params", parsed.params))
        xmp_res = photoedit.write_xmp(recipe, raw_path, raw_path.parent, camera_ext=raw_path.suffix.lower())
        
        if xmp_res.get("status") == "ok":
            tmpl_path = xmp_res.get("template")
            xmp_path = xmp_res.get("xmp")
            bak_path = xmp_res.get("bak")
            dng_path = xmp_res.get("dng")
            
            if dng_path:
                xmp_msg = " [XMP template found, embedded XMP directly inside DNG]"
                xmp_log = (
                    f"XMP template found: {tmpl_path}\n"
                    f"Embedded XMP directly inside: {dng_path}"
                )
            else:
                xmp_msg = " [XMP template found, written XMP and backup]"
                xmp_log = (
                    f"XMP template found: {tmpl_path}\n"
                    f"Written XMP: {xmp_path}\n"
                    f"Written XMP Backup: {bak_path}"
                )
        elif xmp_res.get("status") == "skipped":
            xmp_msg = " [XMP skipped]"
            xmp_log = f"XMP skipped: {xmp_res.get('reason')}"
        elif xmp_res.get("status") == "error":
            xmp_msg = " [XMP error]"
            xmp_log = f"XMP error: {xmp_res.get('error')}"
    except Exception as ex:
        xmp_msg = " [XMP exception]"
        xmp_log = f"XMP exception during runner verify: {ex}"

    post("verify", "done", f"RAW and PP3 verified ✓{xmp_msg}", log=xmp_log)

    # ── Step 2: rawtherapee-cli ───────────────────────────────────────────────
    rt = _which(["rawtherapee-cli"])
    if not rt:
        post("rawtherapee", "error", "rawtherapee-cli not found in PATH")
        return

    post("rawtherapee", "active",
         f"Rendering {raw_path.name} → {intermediate.name} ({'8-bit' if render_8bit else '16-bit'})…")

    rt_cmd = [
        rt,
        "-o", str(intermediate.absolute()),
        "-p", str(pp3_path.absolute()),
        "-t", rt_bit_depth, "-Y",
        "-c", str(raw_path.absolute()),
    ]
    log_lines: List[str] = []
    try:
        proc = subprocess.Popen(
            rt_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL,
        )
        for line in proc.stdout:
            line = line.rstrip()
            log_lines.append(line)
            # Stream last line to UI for live feedback
            post("rawtherapee", "active", line[-90:] if line else "",
                 log=line)
        proc.wait()
    except Exception as e:
        post("rawtherapee", "error", f"RT exception: {e}")
        return

    if not intermediate.exists():
        post("rawtherapee", "error",
             f"rawtherapee-cli did not produce TIFF.\n"
             f"Last lines:\n" + "\n".join(log_lines[-8:]))
        return

    sz = intermediate.stat().st_size / (1024 * 1024)
    post("rawtherapee", "done",
         f"TIFF created ✓  ({sz:.1f} MB)  — {intermediate.name}")

    # ── Step 3: ImageMagick → PNG ─────────────────────────────────────────────
    magick  = _which(["magick"])
    convert = _which(["convert"])
    if not magick and not convert:
        post("imagemagick", "error", "ImageMagick (magick/convert) not found")
        return

    base = [magick] if magick else [convert]

    # ImageMagick args are passed by the server from the compiled recipe.
    # Fallback prompt parsing remains for compatibility with older servers.
    tone_args = _tone_args_from_args(args)
    orton_args = _orton_args_from_args(args)

    # Source dims for resize arithmetic. n_preview defaults to 1 MP; x_output
    # defaults to source size. Both silently clamp to source dims if exceeded.
    try:
        import photoedit
        source_dims = photoedit._identify_dims(intermediate)
        png_resize = photoedit._resize_args_for_mp(
            source_dims, getattr(args, "x_output_mp", None))
        n_target = getattr(args, "n_preview_mp", None)
        if n_target is None:
            n_target = photoedit.DEFAULT_PREVIEW_MP
        prev_resize = photoedit._resize_args_for_mp(source_dims, n_target)
    except Exception:
        source_dims = None
        png_resize = []
        prev_resize = []

    im_cmd = (
        base
        + [str(intermediate), "-colorspace", "sRGB", "-depth", im_depth]
        + png_resize
        + tone_args
        + orton_args
        + [f"{png_prefix}{final_png}"]
    )

    post("imagemagick", "active", f"Writing {'8-bit PNG' if render_8bit else 'PNG64'}…")
    try:
        cp2 = subprocess.run(
            im_cmd, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL,
        )
    except Exception as e:
        post("imagemagick", "error", f"IM exception: {e}")
        return

    if not final_png.exists():
        post("imagemagick", "error",
             f"ImageMagick did not produce PNG.\nstderr: {cp2.stderr[:400]}")
        return

    sz2 = final_png.stat().st_size / (1024 * 1024)
    post("imagemagick", "done",
         f"{'8-bit PNG' if render_8bit else 'PNG64'} created ✓  ({sz2:.1f} MB)  — {final_png.name}")

    # ── Step 4: JPEG preview ──────────────────────────────────────────────────
    post("preview", "active", "Writing JPEG preview…")
    # Build the preview from the already-rendered PNG.  This avoids running
    # the expensive Orton blur a second time on the full 61MP TIFF.
    # Preview resize is computed from source dims, not the (possibly already
    # downsized) PNG, so a small x_output does not constrain the preview.
    prev_cmd = (
        base
        + [str(final_png), "-colorspace", "sRGB", "-depth", "8"]
        + prev_resize
        + ["-define", "jpeg:extent=2000kb", str(preview_jpg)]
    )
    try:
        subprocess.run(prev_cmd, capture_output=True, stdin=subprocess.DEVNULL)
    except Exception as e:
        post("preview", "error", f"Preview exception: {e}")
        return
    post("preview", "done",
         f"JPEG preview ✓  — {preview_jpg.name}")

    # ── Step 4b: post-preview proof image into select/ ────────────────────────
    # The early write_xmp() in the dry-run stage already produced the SEQ
    # marker (_backup.bak) in raws/, so SEQ semantics are preserved without
    # any select/ write. Here we land an at-a-glance proof PNG next to the
    # original preview JPG so the operator (FastStone / Explorer thumbnail)
    # can see what edits were applied to that frame.
    try:
        import photoedit
        import proof_image
        select_dir = Path(args.preview_dir) if args.preview_dir else raw_path.parent
        # Rebuild the same recipe the renderer used so the proof reflects
        # the same parameter set.
        parsed = photoedit.parse_edit_text(args.prompt)
        cand_preview = select_dir / f"{stem}.jpg"
        if not cand_preview.exists():
            cand_preview = select_dir / f"{stem}.png"
        pre_stats = (photoedit.identify_stats(cand_preview)
                     if cand_preview.exists() else {})
        recipe = photoedit.compile_params_to_recipe(
            parsed.params, pre_stats, raw_path, parsed.raw_text)
        recipe["unclamped_params"] = dict(parsed.raw_params)

        proof_image.build_proof_image(
            recipe=recipe,
            source_select_jpg=cand_preview if cand_preview.exists() else None,
            out_dir=select_dir,
            stem=stem,
            preview_for_histogram=preview_jpg if preview_jpg.exists() else None,
        )
    except Exception as e:
        post("preview", "active", f"proof image skipped: {e}")

    # ── Cleanup intermediate ──────────────────────────────────────────────────
    try:
        intermediate.unlink()
    except Exception:
        pass

    # ── Step 5: done ─────────────────────────────────────────────────────────
    post("done", "done",
         f"All done.\nOutput: {final_png}\nPreview: {preview_jpg}")


def _parse_orton_from_prompt(prompt: str) -> dict:
    """
    Compatibility parser for older servers.  Newer photo_server.py passes the
    compiled recipe values as explicit CLI args, so this parser is only a
    fallback.
    """
    import re
    p = (prompt or "").lower()

    def number_after(pattern: str):
        m = re.search(pattern, p)
        return float(m.group(1)) if m else None

    strength = number_after(
        r'\b(?:orton(?:\s+strength)?|softglow|soft\s+glow|glow(?:\s+strength)?)\s+([0-9]+(?:\.[0-9]+)?)\b'
    ) or 0.0
    radius = number_after(
        r'\b(?:softglow[_\s-]*radius|soft\s+glow\s+radius|orton\s+radius|glow\s+radius|glow\s+blur|orton\s+spread)\s+([0-9]+(?:\.[0-9]+)?)\b'
    )
    bright = number_after(
        r'\b(?:softglow[_\s-]*bright|softglow[_\s-]*brightness|soft\s+glow\s+bright|glow\s+bright|glow\s+intensity|orton\s+brightness)\s+([0-9]+(?:\.[0-9]+)?)\b'
    )
    # Historical prompt-only knob.  It is treated as an extra sigmoidal step,
    # not as brightness.  Compiled recipes should use --im-sigmoid-contrast.
    contrast = number_after(
        r'\b(?:orton\s+contrast|glow\s+contrast)\s+([0-9]+(?:\.[0-9]+)?)\b'
    )
    return {
        "softglow": strength,
        "softglow_radius": 20.0 if radius is None else radius,
        "softglow_bright": 150.0 if bright is None else bright,
        "orton_contrast": contrast,
    }


def _sigmoid_baked_in_pp3(pp3_path: str) -> bool:
    """Read up to the first four lines of the PP3 looking for the
    'sigmoid_baked=yes' marker the colour module writes when it has
    consumed the IM sigmoid into the RT tone curve. Used to suppress
    a second application of the same operator in ImageMagick."""
    if not pp3_path:
        return False
    try:
        with open(pp3_path, "r", encoding="utf-8", errors="replace") as fh:
            for _ in range(4):
                line = fh.readline()
                if not line:
                    return False
                if "sigmoid_baked=yes" in line:
                    return True
                if not line.startswith("#"):
                    return False
    except OSError:
        return False
    return False


def _tone_args_from_args(args: argparse.Namespace) -> List[str]:
    out: List[str] = []
    gamma = getattr(args, "im_gamma", None)
    if gamma is not None and abs(float(gamma) - 1.0) > 1e-6:
        out += ["-gamma", f"{float(gamma):.6g}"]
    sig = getattr(args, "im_sigmoid_contrast", None)
    if (sig is not None and abs(float(sig)) > 1e-6
            and not _sigmoid_baked_in_pp3(getattr(args, "pp3", ""))):
        op = "-sigmoidal-contrast" if float(sig) > 0 else "+sigmoidal-contrast"
        out += [op, f"{abs(float(sig)):.6g}x50%"]
    return out


def _orton_args_from_args(args: argparse.Namespace) -> List[str]:
    parsed = _parse_orton_from_prompt(getattr(args, "prompt", ""))
    strength = getattr(args, "softglow", None)
    radius   = getattr(args, "softglow_radius", None)
    bright   = getattr(args, "softglow_bright", None)

    if strength is None:
        strength = parsed["softglow"]
    if radius is None:
        radius = parsed["softglow_radius"]
    if bright is None:
        bright = parsed["softglow_bright"]

    orton_args = _build_orton_args(
        strength=float(strength or 0.0),
        radius=float(radius or 10.0),
        bright_pct=float(bright or 150.0),
        scale=float(getattr(args, "softglow_scale", 0.5) or 0.5),
    )

    # Backward compatibility: if the original prompt used "orton contrast"
    # and the server did not pass explicit IM sigmoid contrast, append the old
    # contrast effect as a separate operation.  Do not confuse this with
    # softglow_bright.
    if getattr(args, "im_sigmoid_contrast", None) is None and parsed.get("orton_contrast"):
        contrast = max(0.5, min(3.0, float(parsed["orton_contrast"])))
        sig = max(0.0, (contrast - 1.0) * 8.0)
        if sig > 0.1:
            orton_args = ["-sigmoidal-contrast", f"{sig:.2f}x50%"] + orton_args
    return orton_args


def _build_orton_args(strength: float, radius: float, bright_pct: float,
                      scale: float = 0.5) -> List[str]:
    """
    Build a fast scalar Orton/softglow operation.

    The glow layer is downscaled before blur and upscaled before compositing.
    For a low-frequency glow this is visually close to full-resolution blur and
    avoids the 61MP, 16-bit Gaussian blur becoming the whole render time.
    Set --softglow-scale 1.0 for full-resolution blur.
    """
    if strength < 0.5:
        return []

    strength  = max(1.0, min(100.0, strength))
    radius    = max(1.0, min(50.0, radius))
    bright    = max(0.5, min(3.0, bright_pct / 100.0))
    scale     = max(0.125, min(1.0, scale))
    opacity   = strength

    args: List[str] = ["(", "+clone"]
    if scale < 0.999:
        down_pct = scale * 100.0
        up_pct   = 100.0 / scale
        # Blur radius is in pixels of the current, downscaled glow layer.
        args += ["-resize", f"{down_pct:.6g}%"]
        blur_radius = max(0.3, radius * scale)
    else:
        blur_radius = radius

    args += [
        "-evaluate", "multiply", f"{bright:.4g}",
        "-gaussian-blur", f"0x{blur_radius:.2f}",
    ]

    if scale < 0.999:
        args += ["-resize", f"{up_pct:.6g}%", "+repage"]

    args += [
        ")",
        "-compose", "Dissolve",
        "-define", f"compose:args={opacity:.1f}",
        "-composite",
    ]
    return args


# ─────────────────────────────────────────────────────────────────────────────
# Tkinter UI
# ─────────────────────────────────────────────────────────────────────────────

class BatonpassWindow:
    """
    Progress window for the Batonpass render pipeline.
    Always-visible to the user.  Runs the render in a daemon thread.
    """

    def __init__(self, root: "tk.Tk", args: argparse.Namespace) -> None:
        self.root  = root
        self.args  = args
        self.q: "queue.Queue[dict]" = queue.Queue()

        root.title("Batonpass  —  Rendering")
        root.configure(bg=C_BG)
        root.resizable(True, True)
        root.minsize(560, 400)

        # ── Fonts ─────────────────────────────────────────────────────────────
        try:
            _f = tkfont.Font
            # Title matches Rifinire's wordmark font (Helvetica 16 bold).
            self.f_title  = _f(family="Helvetica",  size=16, weight="bold")
            self.f_step   = _f(family="Helvetica",  size=11, weight="bold")
            self.f_status = _f(family="Courier",    size=9)
            self.f_sub    = _f(family="Helvetica",  size=9)
        except Exception:
            self.f_title = self.f_step = self.f_status = self.f_sub = None

        self._build_ui()
        self._step_widgets: dict = {}  # step_id → (frame, icon_lbl, msg_lbl)
        self._build_steps()

        # Start render thread
        t = threading.Thread(
            target=_render_worker, args=(args, self.q), daemon=True)
        t.start()

        # Poll the queue every 80 ms
        root.after(80, self._poll)

    # ── UI construction ───────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = self.root

        # Title bar — black backdrop with a gold/silver glowing wordmark.
        hdr = tk.Canvas(root, bg=C_BG, height=64, highlightthickness=0)
        hdr.pack(fill="x")

        def _paint_hdr(_e=None):
            hdr.delete("all")
            w = hdr.winfo_width() or 600
            # Subtle vertical gradient from pitch black to warm black so the
            # gold glow has something to bloom against.
            for i in range(64):
                t = i / 63.0
                # blend two near-black hexes
                r = int(0x07 * (1 - t) + 0x18 * t)
                g = int(0x07 * (1 - t) + 0x12 * t)
                b = int(0x07 * (1 - t) + 0x08 * t)
                hdr.create_line(0, i, w, i, fill=f"#{r:02x}{g:02x}{b:02x}")
            # Gold sweep underline
            hdr.create_line(0, 62, w, 62, fill=C_ACCENT)
            hdr.create_line(0, 63, w, 63, fill=C_ACCENT2)
            # Gold wordmark, same font/treatment as Rifinire (light glow).
            _glow_text(hdr, 22, 32, f"{WORDMARK_ICON}  Batonpass",
                       font=self.f_title, fill=C_ACCENT,
                       glow="#7a5e1f", steps=2)
        hdr.bind("<Configure>", _paint_hdr)
        root.after(50, _paint_hdr)

        # Prompt label
        prompt_short = (self.args.prompt[:80] + "…"
                        if len(self.args.prompt) > 80 else self.args.prompt)
        tk.Label(
            root, text=f"Prompt: {prompt_short}",
            bg=C_BG, fg=C_DIM, font=self.f_sub, wraplength=520, anchor="w",
            padx=14, pady=6,
        ).pack(fill="x")

        tk.Frame(root, bg=C_ACCENT, height=1).pack(fill="x")
        tk.Frame(root, bg=C_ACCENT2, height=1).pack(fill="x")

        # Steps container
        self.steps_frame = tk.Frame(root, bg=C_BG, pady=4)
        self.steps_frame.pack(fill="x", padx=12)

        # Log area
        log_frame = tk.Frame(root, bg=C_BG)
        log_frame.pack(fill="both", expand=True, padx=12, pady=(6, 0))
        tk.Label(log_frame, text="Log", bg=C_BG, fg=C_DIM,
                 font=self.f_sub, anchor="w").pack(fill="x")

        self.log_text = tk.Text(
            log_frame,
            bg=C_PANEL, fg=C_TEXT, font=self.f_status,
            wrap="word", state="disabled", relief="flat",
            height=7,
        )
        sb = tk.Scrollbar(log_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log_text.pack(fill="both", expand=True)

        # Status bar
        self.statusvar = tk.StringVar(value="Initialising…")
        tk.Label(
            root, textvariable=self.statusvar,
            bg=C_PANEL, fg=C_DIM, font=self.f_sub,
            anchor="w", padx=12, pady=4,
        ).pack(fill="x", side="bottom")

        # Progress bar
        self.bar_canvas = tk.Canvas(
            root, bg=C_BAR_BG, height=5, highlightthickness=0)
        self.bar_canvas.pack(fill="x", side="bottom")
        self.bar_fill = self.bar_canvas.create_rectangle(
            0, 0, 0, 5, fill=C_BAR_FG, outline="")
        self._bar_pct = 0.0

    def _build_steps(self) -> None:
        # Each step is a Canvas so we can paint a soft gold/silver glow halo
        # around the step body and run glow text on the label.
        for step_id, label in STEPS:
            outer = tk.Frame(self.steps_frame, bg=C_BG, pady=3)
            outer.pack(fill="x")
            cnv = tk.Canvas(outer, height=52, bg=C_BG,
                            highlightthickness=0)
            cnv.pack(fill="x", padx=8)
            entry = {
                "canvas": cnv,
                "label": label,
                "state": "waiting",
                "msg": "",
            }
            cnv.bind("<Configure>",
                     lambda _e, sid=step_id: self._redraw_step(sid))
            self._step_widgets[step_id] = entry
            self._redraw_step(step_id)

    # ── State management ──────────────────────────────────────────────────────

    _STEP_IDX = {s[0]: i for i, s in enumerate(STEPS)}

    def _set_step(self, step_id: str, state: str,
                  msg: str = "", log: str = "") -> None:
        if step_id not in self._step_widgets:
            return
        entry = self._step_widgets[step_id]
        entry["state"] = state
        if msg:
            entry["msg"] = msg
        self._redraw_step(step_id)

        if log:
            self._append_log(log)

        # Progress bar
        idx = self._STEP_IDX.get(step_id, 0)
        n   = len(STEPS)
        if state == "done":
            pct = (idx + 1) / n
        elif state == "active":
            pct = idx / n + 0.5 / n
        else:
            pct = self._bar_pct
        self._update_bar(pct)

        if state == "done":
            self.statusvar.set(f"Step {idx+1}/{n} complete")
        elif state == "active":
            self.statusvar.set(f"Step {idx+1}/{n}: running…")
        elif state == "error":
            self.statusvar.set(f"✗ Error at step: {step_id}")
            self.root.title("Batonpass  —  ERROR")

        if step_id == "done" and state == "done":
            self.root.title("Batonpass  —  Done ✓")
            self.statusvar.set("All steps complete.  Close this window when ready.")

    def _redraw_step(self, step_id: str) -> None:
        entry = self._step_widgets.get(step_id)
        if not entry:
            return
        cnv = entry["canvas"]
        state = entry["state"]
        label = entry["label"]
        msg = entry["msg"]

        cnv.delete("all")
        w = cnv.winfo_width() or 540
        h = int(cnv["height"])

        # Flat card: black body + one accent used for BOTH side rails and the
        # icon. Yellow = done, Red = active, grey = waiting, red = error.
        if state == "active":
            body = C_CARD_ACTIVE
            rail = C_RAIL_ACTIVE
            title_fg = C_TEXT
            msg_fg = C_DIM
            icon = "◐"
        elif state == "done":
            body = C_CARD_DONE
            rail = C_RAIL_DONE
            title_fg = C_TEXT
            msg_fg = C_DIM
            icon = "✓"
        elif state == "error":
            body = "#1a0a10"
            rail = C_ERR
            title_fg = C_ERR
            msg_fg = "#ff9bb0"
            icon = "✗"
        else:  # waiting
            body = C_CARD_RESTING
            rail = C_RAIL_IDLE
            title_fg = C_HINT
            msg_fg = C_HINT
            icon = "○"

        # Card body.
        cnv.create_rectangle(6, 4, w - 6, h - 4, fill=body, outline="")
        # Accent rails on BOTH sides (left and right).
        cnv.create_rectangle(6, 4, 12, h - 4, fill=rail, outline="")
        cnv.create_rectangle(w - 12, 4, w - 6, h - 4, fill=rail, outline="")

        # Status icon in the accent colour.
        cnv.create_text(30, h // 2, text=icon, font=self.f_step,
                        fill=rail, anchor="w")
        # Title + sub message, consistent off-white for legibility.
        cnv.create_text(52, 17, text=label, font=self.f_step,
                        fill=title_fg, anchor="w")
        if msg:
            cnv.create_text(52, 36, text=msg[:110], font=self.f_status,
                            fill=msg_fg, anchor="w")

    def _append_log(self, text: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _update_bar(self, pct: float) -> None:
        self._bar_pct = _clamp(pct, 0.0, 1.0)
        w = self.bar_canvas.winfo_width()
        if w < 2:
            w = 560
        self.bar_canvas.coords(
            self.bar_fill, 0, 0, int(w * self._bar_pct), 5)

    # ── Queue polling ─────────────────────────────────────────────────────────

    def _poll(self) -> None:
        try:
            while True:
                msg = self.q.get_nowait()
                self._set_step(
                    msg["step"], msg["state"],
                    msg.get("msg", ""), msg.get("log", ""),
                )
        except queue.Empty:
            pass
        self.root.after(80, self._poll)


# ─────────────────────────────────────────────────────────────────────────────
# Fallback: headless mode (no Tkinter)
# ─────────────────────────────────────────────────────────────────────────────

def _headless_run(args: argparse.Namespace) -> None:
    """Run without Tkinter — print progress to stdout."""
    print(f"[Batonpass] Headless render: {args.prompt}", flush=True)
    q: queue.Queue = queue.Queue()

    def printer():
        while True:
            try:
                msg = q.get(timeout=0.5)
                step  = msg["step"]
                state = msg["state"]
                text  = msg.get("msg", "")
                log_text = msg.get("log", "")
                print(f"  [{state.upper():6s}] {step}: {text}", flush=True)
                if log_text:
                    for line in log_text.splitlines():
                        print(f"           {line}", flush=True)
                if state in ("done", "error") and step == "done":
                    break
            except queue.Empty:
                continue

    t = threading.Thread(target=_render_worker, args=(args, q), daemon=True)
    t.start()
    printer()
    t.join(timeout=1200)
    print("[Batonpass] Render thread finished.", flush=True)


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

def _setup_file_logging(out_dir: str) -> None:
    """Redirect stderr to a log file when running detached (no console)."""
    import datetime
    log_dir = Path(out_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "runner.log"
    try:
        fh = open(log_path, "a", encoding="utf-8")
        fh.write(f"\n── runner started {datetime.datetime.now().isoformat()} ──\n")
        fh.flush()
        sys.stderr = fh
    except Exception:
        pass  # If we can't log, soldier on


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description="Batonpass render runner")
    ap.add_argument("--prompt",      required=True, help="original prompt string")
    ap.add_argument("--raw",         required=True, help="resolved RAW path")
    ap.add_argument("--pp3",         required=True, help="validated PP3 path")
    ap.add_argument("--out-dir",     required=True, help="output directory")
    ap.add_argument("--raw-dir",     default="")
    ap.add_argument("--preview-dir", default="")
    ap.add_argument("--preview",     default="", help="resolved preview path")
    # Compiled ImageMagick controls supplied by photo_server.py.  None means
    # "older server; fall back to parsing --prompt".
    ap.add_argument("--softglow", type=float, default=None)
    ap.add_argument("--softglow-radius", dest="softglow_radius", type=float, default=None)
    ap.add_argument("--softglow-bright", dest="softglow_bright", type=float, default=None)
    ap.add_argument("--softglow-scale", dest="softglow_scale", type=float, default=0.5,
                    help="Orton blur resolution scale: 0.5 fast, 1.0 full quality")
    ap.add_argument("--im-gamma", dest="im_gamma", type=float, default=None)
    ap.add_argument("--im-sigmoid-contrast", dest="im_sigmoid_contrast", type=float, default=None)
    ap.add_argument("--8bit", "--eight-bit", dest="eight_bit", action="store_true",
                    help="use 8-bit TIFF intermediate and 8-bit PNG final")
    ap.add_argument("--n-preview", dest="n_preview_mp", type=float, default=None,
                    help="JPEG preview target megapixels (default 1.0; silent clamp to source)")
    ap.add_argument("--x-output", dest="x_output_mp", type=float, default=None,
                    help="Final PNG target megapixels (default source size; silent clamp to source)")
    ap.add_argument("--headless",    action="store_true",
                    help="skip Tkinter, print to stdout")
    args = ap.parse_args()

    # When spawned detached from MCP server, stderr is DEVNULL.
    # Redirect to a file so we can debug crashes.
    _setup_file_logging(args.out_dir)

    if args.headless or not _HAS_TK:
        # Track WHY we have no GUI so a regression here is visible in runner.log.
        reason = "--headless flag" if args.headless else "tkinter import failed (_HAS_TK=False)"
        print(f"[Batonpass] GUI disabled ({reason}) — running headless. "
              f"Render output is unaffected.", file=sys.stderr, flush=True)
        _headless_run(args)
        return

    # ── Tkinter window ────────────────────────────────────────────────────────
    # tk.Tk() can still fail at runtime even when the import succeeded:
    # detached process with no console/display, TclError, missing display, etc.
    # Previously this was unguarded, so such a failure crashed main() to the
    # __main__ traceback handler and NO render happened. Now we degrade to the
    # headless renderer (which is why "edits landed but no window" was seen) and
    # log the exact reason so we can tell whether a code/env change caused it.
    try:
        root = tk.Tk()
    except Exception as e:
        print(f"[Batonpass] tk.Tk() failed at runtime: {e!r} — "
              f"falling back to headless render so the edit still lands.",
              file=sys.stderr, flush=True)
        _headless_run(args)
        return
    root.geometry("600x520")

    # Icon (red square — works without external file)
    try:
        icon_data = (
            "R0lGODlhEAAQAPAAAOSVYP///yH5BAAAAAAALAAAAAAQABAA"
            "AARcEMhJqw046807TkCQeSNjnh9hpKVaAoJwvB1gxEdhzIYg"
            "z3fPKRiNIYdSIF6pFiZ5LJJMRqtWi9WaeVmu2e0WAAA7"
        )
        import base64
        img = tk.PhotoImage(data=base64.b64decode(icon_data))
        root.iconphoto(True, img)
    except Exception:
        pass

    app = BatonpassWindow(root, args)  # noqa: F841

    # Ensure window is on top at start
    root.lift()
    root.attributes("-topmost", True)
    root.after(1500, lambda: root.attributes("-topmost", False))

    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        traceback.print_exc()
        sys.exit(1)
