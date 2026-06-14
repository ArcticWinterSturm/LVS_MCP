#!/usr/bin/env python3
"""
mask_runner.py  —  Rifinire Mask Runner
──────────────────────────────────────────────────────────────────────────────
Internal name : Rifinire
Version       : 1.0.2
License       : AGPLv3
Developer     : ArcticWinter
──────────────────────────────────────────────────────────────────────────────

Spawned by mask_server / MCP as a DETACHED subprocess.
Shows a VISIBLE Tkinter window with real-time mask generation progress.
Calls Runware FLUX.2 [klein] via HTTP, writes PNG mask.
The AI / MCP server has already returned "command_landed" before this starts.

Window stays open after completion so the user can see the result.
User closes it manually when done.

UI:
  Each step is a "rainbow" panel — six pairs of complementary colours
  (red/indigo, orange/blue, yellow/violet, green/magenta, blue/orange,
  magenta/red) softened by a glow halo so the strong hues do not clash.
  The title text carries the same soft glow.

Behaviour:
  * Knows how many masks have already been launched for this stem (so the
    header reads "mask N of M").
  * Catches the engineered EngineeredRaceCondition coming out of
    mask_common.read_image_size and retries after 500 ms with the message
    "mask race conditions are working too well! retrying in 500ms".
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from site_bridge import bridge_user_site

# Ensure uvx-launched Python can see user-site packages
bridge_user_site()

from mask_common import (
    DEFAULT_API_URL, DEFAULT_MODEL, EngineeredRaceCondition, base_dir_from,
    clean_path, count_launched_masks, image_to_data_uri, iso, mark_job,
    read_image_size, read_runware_key, record_mask_to_db,
    runware_dimensions_for_source, verify_png,
)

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
# Colour palette — restrained "step accent" scheme
#
# Design intent: the window is a progress tracker — "which mask step are we up
# to" — not a colour swatch demo. The previous build painted every panel a
# different fully-saturated hue with an *opposing* colour for its text, which
# read as garish (the Windows-98 "I have 65,123 colours!" look) and made the
# six panels clash.
#
# New approach: every card shares one calm dark body with consistent off-white
# text. The only per-step colour is a single MUTED accent used for the left
# rail + status icon. That still gives an at-a-glance positional cue (each step
# has its own quiet hue, so you can see how far along you are) while staying
# elegant and readable. Completed steps light their accent; the active step is
# slightly brighter; pending steps stay grey.
# ─────────────────────────────────────────────────────────────────────────────

C_BG       = "#0d0612"   # near-black with violet undertone
C_PANEL    = "#1b0f24"
C_TEXT     = "#f4f1ea"   # off-white default body text
C_DIM      = "#8a7e95"
C_OK       = "#5dffb1"
C_WARN     = "#ffd95a"
C_ERR      = "#ff5a7a"
C_BAR_BG   = "#0a0410"
C_BAR_FG   = "#ffd76b"   # gold sweep
C_GLOW     = "#fff2c2"   # soft warm halo

# Card body shades (shared by every step — no clashing full-panel fills).
C_CARD        = "#160c1f"   # resting card body
C_CARD_ACTIVE = "#1f1430"   # active card body (subtly lifted, still dark)
C_CARD_DONE   = "#130b1b"   # completed card body (calm)
C_STEP_IDLE   = "#150a1d"   # pending/waiting body
C_STEP_HINT   = "#6a5f7b"   # pending text/icon (muted)

# ── Rainbow that CYCLES by mask number ──────────────────────────────────────
# Six controlled (not neon) rainbow hues: red → orange → yellow → green → blue
# → indigo. The accent for step i (0-based) of mask N (1-based) is
#     RAINBOW[((N - 1) + i) % 6]
# so mask 1 runs red→indigo, mask 2 starts at orange, mask 3 at yellow, etc.,
# always cycling up to indigo and wrapping back to red. This gives at-a-glance
# differentiation between consecutive masks even though the step labels repeat.
# Used only for the left rail + status icon, never as a full panel fill.
RAINBOW: list[str] = [
    "#e0556a",   # red
    "#e08a3c",   # orange
    "#d9c24a",   # yellow
    "#5fb27a",   # green
    "#5b8fd0",   # blue
    "#8d6fce",   # indigo
]
C_DOT_OFF = "#2a2036"   # unlit header dot


def rainbow_for_mask(mask_index: int) -> list[str]:
    """Return the 6 step accents for a given 1-based mask number (cycled)."""
    off = (max(1, int(mask_index)) - 1) % len(RAINBOW)
    return [RAINBOW[(off + i) % len(RAINBOW)] for i in range(len(RAINBOW))]


# Back-compat shim: older call sites referenced STEP_PALETTE as (bg, text, glow)
# triples. Default to mask-1's cycle so any stray reference still renders.
STEP_PALETTE: list[tuple[str, str, str]] = [
    (C_CARD, a, a) for a in rainbow_for_mask(1)
]


# ─────────────────────────────────────────────────────────────────────────────
# Steps definition for mask generation
# ─────────────────────────────────────────────────────────────────────────────

STEPS = [
    ("prepare",   "① Preparing & reading key"),
    ("encode",    "② Encoding source to data URI"),
    ("api",       "③ Calling Runware API"),
    ("download",  "④ Downloading / saving PNG"),
    ("verify",    "⑤ Verifying output"),
    ("done",      "⑥ Complete"),
]


NEGATIVE_PROMPT = (
    "gradients, soft shading, antialias haze, text, typography, icons, watermark, "
    "labels, grey, grayscale, semi-transparent colors, photographic rendering"
)


def log(msg: str) -> None:
    print(msg, flush=True)


# ─────────────────────────────────────────────────────────────────────────────
# Race-condition tolerant readers
# ─────────────────────────────────────────────────────────────────────────────

def _resilient_read_image_size(path: Path, post=None,
                               max_attempts: int = 6) -> tuple[int, int]:
    """
    Wrap mask_common.read_image_size with the engineered-race retry path.

    The 1‑in‑1000 EngineeredRaceCondition raised by read_image_size simulates
    the real "preview JPEG is still being written" race we used to hit. When
    it fires we surface a friendly message, wait 500 ms and try again.
    """
    delay = 0.5
    last_exc: Optional[Exception] = None
    for attempt in range(1, max_attempts + 1):
        try:
            return read_image_size(path)
        except EngineeredRaceCondition as e:
            last_exc = e
            msg = (f"mask race conditions are working too well! "
                   f"retrying in 500ms (attempt {attempt}/{max_attempts})")
            log(msg)
            if post is not None:
                post("prepare", "active", msg, log_line=str(e))
            time.sleep(delay)
        except Exception as e:
            # A real-world race shows up as Pillow's "cannot identify image
            # file" or our own "Could not read image dimensions for ..."
            # wrapper. Treat both as transient on the first few tries — the
            # source preview is almost certainly still being written.
            s = str(e)
            transient = (
                "cannot identify image file" in s
                or "Could not read image dimensions" in s
            )
            if not transient or attempt >= max_attempts:
                raise
            last_exc = e
            msg = (f"mask race conditions are working too well! "
                   f"retrying in 500ms (attempt {attempt}/{max_attempts})")
            log(msg)
            if post is not None:
                post("prepare", "active", msg, log_line=s)
            time.sleep(delay)
    raise RuntimeError(
        f"Could not read image dimensions for {path}: race retries exhausted "
        f"({last_exc})"
    )


def post_json(url: str, payload: Any, api_key: str, timeout: float) -> Dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Runware HTTP {e.code}: {body[:1000]}") from e


def extract_result(resp: Dict[str, Any], task_uuid: str) -> Dict[str, Any]:
    if "error" in resp:
        raise RuntimeError(f"Runware error: {resp['error']}")
    if "errors" in resp:
        raise RuntimeError(f"Runware errors: {resp['errors']}")
    data = resp.get("data")
    if not isinstance(data, list) or not data:
        raise RuntimeError(f"Runware response has no data: {resp}")
    for item in data:
        if item.get("taskUUID") == task_uuid:
            return item
    return data[0]


def download_result(item: Dict[str, Any], output: Path, timeout: float) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    if item.get("imageURL"):
        url = item["imageURL"]
        log("Downloading from CDN...")
        with urllib.request.urlopen(url, timeout=timeout) as r:
            output.write_bytes(r.read())
        return
    data_uri = item.get("imageDataURI") or item.get("dataURI")
    if data_uri:
        _, b64 = data_uri.split(",", 1)
        output.write_bytes(base64.b64decode(b64))
        return
    b64 = item.get("imageBase64Data") or item.get("base64Data")
    if b64:
        output.write_bytes(base64.b64decode(b64))
        return
    raise RuntimeError(f"Runware result did not contain imageURL/dataURI/base64Data: {item}")


# ─────────────────────────────────────────────────────────────────────────────
# Render worker  (runs in a thread; posts messages to the UI queue)
# ─────────────────────────────────────────────────────────────────────────────

def _mask_worker(args: argparse.Namespace, q: "queue.Queue[dict]") -> None:
    def post(step: str, state: str, msg: str = "", log_line: str = ""):
        q.put({"step": step, "state": state, "msg": msg, "log": log_line})

    base_dir = clean_path(args.base_dir)
    stem = args.stem
    index = args.index
    source = clean_path(args.source)
    output = clean_path(args.output)
    prompt_file_path = clean_path(args.prompt_file)
    prompt = prompt_file_path.read_text(encoding="utf-8", errors="replace")
    model = args.model
    api_url = args.api_url
    mode = getattr(args, "mode", "standard")

    mark_job(base_dir, stem, index, "running", started_at=iso(), pid=os.getpid())

    # Mirror this submission into edit.db (no-op if absent).
    try:
        record_mask_to_db(
            stem=stem, mask_index=int(index), source=source,
            prompt_text=prompt, prompt_file=prompt_file_path,
            model=model, output=output, mode=mode,
            base_dir=base_dir,
            script_dir=Path(__file__).resolve().parent,
        )
    except Exception:
        pass  # never block on the DB

    # Step prepare
    post("prepare", "active", "Loading Runware key & dimensions…")
    time.sleep(0.1)
    try:
        api_key = read_runware_key(base_dir=base_dir, script_dir=Path(__file__).resolve().parent)
        src_w, src_h = _resilient_read_image_size(source, post=post)
        w, h, scale = runware_dimensions_for_source(src_w, src_h)
        post("prepare", "done", f"Key loaded • {w}×{h} request")
    except Exception as e:
        post("prepare", "error", str(e))
        mark_job(base_dir, stem, index, "error", error=str(e))
        return

    # Step encode
    post("encode", "active", "Building data URI…")
    try:
        data_uri = image_to_data_uri(source, target_size=(w, h))
        post("encode", "done", f"Data URI ready ({len(data_uri)/1024/1024:.1f} MB)")
    except Exception as e:
        post("encode", "error", str(e))
        mark_job(base_dir, stem, index, "error", error=str(e))
        return

    # Step api
    post("api", "active", f"Calling {model}…")
    task_uuid = str(uuid.uuid4())
    task = {
        "taskType": "imageInference",
        "taskUUID": task_uuid,
        "model": model,
        "positivePrompt": prompt,
        "negativePrompt": NEGATIVE_PROMPT,
        "width": w,
        "height": h,
        "numberResults": 1,
        "outputType": "URL",
        "outputFormat": "PNG",
        "includeCost": True,
        "safety": {"checkContent": False},
        "inputs": {"referenceImages": [data_uri]},
        "acceleration": "high",
        "steps": 4,
        "CFGScale": 4,
    }
    timeout = float(os.environ.get("MASK_API_TIMEOUT", "600"))
    try:
        resp = post_json(api_url, [task], api_key=api_key, timeout=timeout)
        item = extract_result(resp, task_uuid)
        post("api", "done", "API response received")
    except Exception as e:
        post("api", "error", str(e))
        mark_job(base_dir, stem, index, "error", error=str(e))
        return

    # Step download
    post("download", "active", "Saving mask PNG…")
    try:
        download_result(item, output, timeout=timeout)
        post("download", "done", f"Saved {output.name}")
    except Exception as e:
        post("download", "error", str(e))
        mark_job(base_dir, stem, index, "error", error=str(e))
        return

    # Step verify — use the resilient reader because the PNG dimension
    # check is the most likely place for the engineered race to surface.
    post("verify", "active", "Verifying PNG…")
    try:
        ow, oh = _resilient_read_image_size(output, post=post)
        if (ow, oh) != (w, h):
            raise RuntimeError(
                f"PNG dimension mismatch: expected {(w, h)}, got {(ow, oh)}"
            )
        if output.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
            raise RuntimeError(f"Output is not a PNG: {output}")
        post("verify", "done", f"Verified {ow}×{oh}")
    except Exception as e:
        post("verify", "error", str(e))
        mark_job(base_dir, stem, index, "error", error=str(e))
        return

    # Final meta
    meta = {
        "taskUUID": task_uuid,
        "imageUUID": item.get("imageUUID"),
        "imageURL": item.get("imageURL"),
        "seed": item.get("seed"),
        "cost": item.get("cost"),
        "width": ow,
        "height": oh,
        "source_width": src_w,
        "source_height": src_h,
        "request_width": w,
        "request_height": h,
        "request_scale": round(scale, 6),
        "elapsed_sec": round(time.time() - time.time(), 2),  # placeholder
    }
    mark_job(base_dir, stem, index, "complete", output=str(output), **meta)
    post("done", "done", f"Mask #{index} ready ✓")


# ─────────────────────────────────────────────────────────────────────────────
# Backwards-compatible API for mask_builder.py (synchronous helper).
# ─────────────────────────────────────────────────────────────────────────────

def run_mask_job(base_dir: Path, stem: str, index: int, source: Path,
                 output: Path, prompt: str, model: str,
                 api_url: str = DEFAULT_API_URL) -> Dict[str, Any]:
    """Run the same pipeline as the runner, synchronously, returning meta."""
    # Pretend we're a worker invocation by funneling through _mask_worker.
    # mask_builder.py imports this name; keep the contract stable.
    ns = argparse.Namespace(
        base_dir=str(base_dir), stem=stem, index=int(index),
        source=str(source), output=str(output),
        prompt_file="",  # not used directly here
        model=model, api_url=api_url, mode="standard",
    )
    # We need a prompt_file path because _mask_worker reads from disk.
    # Write a temp one if the caller did not provide.
    tmp_prompt = Path(output).with_suffix(".prompt.txt")
    try:
        tmp_prompt.parent.mkdir(parents=True, exist_ok=True)
        tmp_prompt.write_text(prompt, encoding="utf-8")
        ns.prompt_file = str(tmp_prompt)

        q: "queue.Queue[dict]" = queue.Queue()
        _mask_worker(ns, q)

        # Drain and surface the final state for the caller.
        last = {}
        try:
            while True:
                last = q.get_nowait()
        except queue.Empty:
            pass
        if last.get("state") == "error":
            raise RuntimeError(last.get("msg", "mask worker failed"))
        return {
            "width": None, "height": None,
            "output": str(output),
            "final": last,
        }
    finally:
        try:
            tmp_prompt.unlink()
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# Tkinter UI — Rifinire window with rainbow steps + glow
# ─────────────────────────────────────────────────────────────────────────────

def _glow_text(canvas: "tk.Canvas", x: int, y: int, text: str,
               *, font, fill: str, glow: str, anchor: str = "w",
               steps: int = 4) -> int:
    """Render text with a soft glow halo using stacked stipple/colour passes.

    Tkinter has no real text shadow API, so we paint the same string several
    times with the glow colour at small offsets, then the foreground on top.
    """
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


class _StepPanel:
    """One step row: calm dark card with a single muted accent rail + icon.

    The accent (self.accent) is the only per-step colour. The card body and
    text stay constant across all six steps so the window reads as an elegant
    progress tracker rather than a colour-swatch grid.
    """

    def __init__(self, parent: "tk.Widget", step_id: str, label: str,
                 palette: tuple[str, str, str],
                 fonts: dict) -> None:
        self.step_id = step_id
        self.label = label
        # palette is (card_body, accent, accent) from STEP_PALETTE; the accent
        # is the meaningful per-step colour.
        _body, self.accent, _glow = palette
        self.fonts = fonts
        self.state = "waiting"
        self.msg = ""

        # Outer frame keeps the dark page background; the canvas inside is the
        # calm card with a left accent rail.
        self.frame = tk.Frame(parent, bg=C_BG, padx=0, pady=3)
        self.frame.pack(fill="x")

        self.canvas = tk.Canvas(
            self.frame, height=52, bg=C_BG,
            highlightthickness=0, bd=0,
        )
        self.canvas.pack(fill="x", padx=10)
        self.canvas.bind("<Configure>", lambda _e: self.redraw())

    def set_state(self, state: str, msg: str = "") -> None:
        self.state = state
        if msg:
            self.msg = msg
        self.redraw()

    def redraw(self) -> None:
        c = self.canvas
        c.delete("all")
        w = c.winfo_width() or 540
        h = int(c["height"])

        # Resolve per-state colours. Body and text are shared; only the rail/
        # icon colour changes with the step's accent, and dims when pending.
        if self.state == "active":
            body = C_CARD_ACTIVE
            rail = self.accent
            title_fg = C_TEXT
            msg_fg = C_DIM
            icon = "◐"
        elif self.state == "done":
            body = C_CARD_DONE
            rail = self.accent
            title_fg = C_TEXT
            msg_fg = C_DIM
            icon = "✓"
        elif self.state == "error":
            body = "#24101a"
            rail = C_ERR
            title_fg = C_ERR
            msg_fg = "#e89aa9"
            icon = "✗"
        else:  # waiting
            body = C_STEP_IDLE
            rail = C_STEP_HINT
            title_fg = C_STEP_HINT
            msg_fg = C_STEP_HINT
            icon = "○"

        # Flat card body (no stacked neon halo).
        c.create_rectangle(6, 4, w - 6, h - 4, fill=body, outline="")
        # Left accent rail — the single positional colour cue.
        c.create_rectangle(6, 4, 12, h - 4, fill=rail, outline="")

        # Status icon in the accent colour (plain text, no heavy glow stack).
        c.create_text(30, h // 2, text=icon, font=self.fonts["step"],
                      fill=rail, anchor="w")

        # Title + sub message, consistent off-white for legibility.
        c.create_text(52, 16, text=self.label, font=self.fonts["step"],
                      fill=title_fg, anchor="w")
        if self.msg:
            c.create_text(52, 35, text=self.msg[:90], font=self.fonts["status"],
                          fill=msg_fg, anchor="w")


def _hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return "#%02x%02x%02x" % rgb


def _blend(a: str, b: str, t: float) -> str:
    """Blend hex a towards hex b by t∈[0,1]."""
    ar, ag, ab = _hex_to_rgb(a)
    br, bg, bb = _hex_to_rgb(b)
    return _rgb_to_hex((
        int(ar * (1 - t) + br * t),
        int(ag * (1 - t) + bg * t),
        int(ab * (1 - t) + bb * t),
    ))


class RifinireWindow:
    """Progress window for the Rifinire mask generation pipeline."""

    def __init__(self, root: "tk.Tk", args: argparse.Namespace) -> None:
        self.root = root
        self.args = args
        self.q: "queue.Queue[dict]" = queue.Queue()

        # How many masks have been launched for this stem so far?
        try:
            base = clean_path(args.base_dir)
            self.launched, self.max_allowed = count_launched_masks(base, args.stem)
        except Exception:
            self.launched, self.max_allowed = int(args.index), 6
        self.this_index = int(args.index)
        # Rainbow accents for THIS mask, cycled by mask number (see RAINBOW).
        self.accents = rainbow_for_mask(self.this_index)

        root.title(f"Rifinire  —  Mask {self.this_index} of {self.max_allowed}")
        root.configure(bg=C_BG)
        root.resizable(True, True)
        # Shorter window: the Log panel was removed, so the steps + header are
        # all that need to fit. This makes the Rifinire spawn visibly more
        # compact than the Batonpass render window.
        root.minsize(560, 430)

        try:
            _f = tkfont.Font
            self.f_title = _f(family="Helvetica", size=16, weight="bold")
            self.f_step = _f(family="Helvetica", size=11, weight="bold")
            self.f_status = _f(family="Courier", size=9)
            self.f_sub = _f(family="Helvetica", size=9)
        except Exception:
            self.f_title = self.f_step = self.f_status = self.f_sub = None

        self.fonts = {
            "title": self.f_title, "step": self.f_step,
            "status": self.f_status, "sub": self.f_sub,
        }

        self._build_ui()
        self._step_widgets: dict[str, _StepPanel] = {}
        self._build_steps()

        t = threading.Thread(target=_mask_worker, args=(args, self.q), daemon=True)
        t.start()
        root.after(80, self._poll)

    # ── UI construction ──────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = self.root

        # Title bar — gold/silver glow on near-black
        hdr_canvas = tk.Canvas(root, bg="#0a0610", height=58,
                               highlightthickness=0)
        hdr_canvas.pack(fill="x")
        def _paint_header(_e=None):
            hdr_canvas.delete("all")
            w = hdr_canvas.winfo_width() or 600
            # gradient backdrop
            for i in range(58):
                t = i / 57.0
                col = _blend("#0a0610", "#1e0f2c", t)
                hdr_canvas.create_line(0, i, w, i, fill=col)
            title = "⬡  Rifinire"
            _glow_text(hdr_canvas, 22, 30, title,
                       font=self.f_title, fill="#f4e6c2",
                       glow="#7a5e1f", steps=2)
            subtitle = (f"Mask {self.this_index} of {self.max_allowed} "
                        f"• {self.launched} launched so far for {self.args.stem}")
            hdr_canvas.create_text(22, 50, text=subtitle, font=self.f_sub,
                                   fill="#cfc1d9", anchor="w")
            # Header dots: one per mask slot. The first `this_index` dots are
            # lit with this mask's cycled rainbow (dot 0 = this mask's starting
            # hue, then up the rainbow), the rest stay grey. So mask 1 shows a
            # single red dot, mask 2 shows orange+yellow, mask 3 yellow/green/
            # blue, … — an at-a-glance "which mask number am I" cue.
            try:
                pip_r = 4
                gap = 16
                ndots = len(self.accents)
                x0 = w - 20 - gap * (ndots - 1)
                for i in range(ndots):
                    cx = x0 + i * gap
                    fill = self.accents[i] if i < self.this_index else C_DOT_OFF
                    hdr_canvas.create_oval(cx - pip_r, 26 - pip_r,
                                           cx + pip_r, 26 + pip_r,
                                           fill=fill, outline="")
            except Exception:
                pass
        hdr_canvas.bind("<Configure>", _paint_header)
        root.after(50, _paint_header)

        prompt_short = (self.args.prompt_file[:60] + "…" if len(self.args.prompt_file) > 60 else self.args.prompt_file)
        tk.Label(root, text=f"Prompt file: {prompt_short}", bg=C_BG, fg=C_DIM,
                 font=self.f_sub, wraplength=540, anchor="w", padx=14, pady=6).pack(fill="x")

        # Hairline divider in gold
        tk.Frame(root, bg="#d4af37", height=1).pack(fill="x")

        self.steps_frame = tk.Frame(root, bg=C_BG, pady=6)
        self.steps_frame.pack(fill="both", expand=True, padx=4)

        # NOTE: the Log panel was intentionally removed from Rifinire so the
        # window spawns notably shorter than the Batonpass render window. The
        # detailed per-step messages still appear on each step card, and full
        # logs are still written to masks/logs/<stem>_maskN.log by the server.
        # _append_log() below is now a no-op guarded by hasattr.
        self.log_text = None

        self.statusvar = tk.StringVar(value="Initialising…")
        tk.Label(root, textvariable=self.statusvar, bg=C_PANEL, fg=C_DIM,
                 font=self.f_sub, anchor="w", padx=12, pady=4).pack(fill="x", side="bottom")

        self.bar_canvas = tk.Canvas(root, bg=C_BAR_BG, height=6, highlightthickness=0)
        self.bar_canvas.pack(fill="x", side="bottom")
        self.bar_fill = self.bar_canvas.create_rectangle(0, 0, 0, 6, fill=C_BAR_FG, outline="")
        self._bar_pct = 0.0

    def _build_steps(self) -> None:
        for i, (step_id, label) in enumerate(STEPS):
            # Each step gets this mask's cycled rainbow accent for its index.
            accent = self.accents[i % len(self.accents)]
            palette = (C_CARD, accent, accent)
            panel = _StepPanel(self.steps_frame, step_id, label, palette,
                               self.fonts)
            self._step_widgets[step_id] = panel

    _STEP_IDX = {s[0]: i for i, s in enumerate(STEPS)}

    def _set_step(self, step_id: str, state: str, msg: str = "",
                  log_line: str = "") -> None:
        if step_id in self._step_widgets:
            self._step_widgets[step_id].set_state(state, msg)

        if log_line:
            self._append_log(log_line)

        idx = self._STEP_IDX.get(step_id, 0)
        n = len(STEPS)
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
            self.root.title("Rifinire  —  ERROR")

        if step_id == "done" and state == "done":
            self.root.title(f"Rifinire  —  Mask {self.this_index}/{self.max_allowed} Done ✓")
            self.statusvar.set("All steps complete. Close this window when ready.")

    def _append_log(self, text: str) -> None:
        # Log panel removed from Rifinire (window kept short). No-op when absent.
        if not getattr(self, "log_text", None):
            return
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _update_bar(self, pct: float) -> None:
        self._bar_pct = max(0.0, min(1.0, pct))
        w = self.bar_canvas.winfo_width() or 580
        self.bar_canvas.coords(self.bar_fill, 0, 0, int(w * self._bar_pct), 6)

    def _poll(self) -> None:
        try:
            while True:
                msg = self.q.get_nowait()
                self._set_step(msg["step"], msg["state"], msg.get("msg", ""), msg.get("log", ""))
        except queue.Empty:
            pass
        self.root.after(80, self._poll)


def _headless_run(args: argparse.Namespace) -> None:
    print(f"[Rifinire] Headless mask: {args.stem}", flush=True)
    q: queue.Queue = queue.Queue()
    def printer():
        while True:
            try:
                msg = q.get(timeout=0.5)
                print(f"  [{msg['state'].upper():6s}] {msg['step']}: {msg.get('msg','')}", flush=True)
                if msg["state"] in ("done", "error") and msg["step"] == "done":
                    break
            except queue.Empty:
                continue
    t = threading.Thread(target=_mask_worker, args=(args, q), daemon=True)
    t.start()
    printer()
    t.join(timeout=1200)


def main() -> None:
    ap = argparse.ArgumentParser(description="Rifinire mask runner")
    ap.add_argument("--base-dir", required=True)
    ap.add_argument("--stem", required=True)
    ap.add_argument("--index", type=int, required=True)
    ap.add_argument("--source", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--prompt-file", required=True)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--api-url", default=DEFAULT_API_URL)
    ap.add_argument("--mode", default="standard",
                    choices=("standard", "seq"),
                    help="how the source was resolved upstream")
    ap.add_argument("--headless", action="store_true")
    args = ap.parse_args()

    if args.headless or not _HAS_TK:
        _headless_run(args)
        return

    try:
        root = tk.Tk()
    except Exception:
        _headless_run(args)
        return

    # Shorter than Batonpass: Rifinire has no Log panel.
    root.geometry("600x450")
    try:
        icon_data = "R0lGODlhEAAQAPAAAOSVYP///yH5BAAAAAAALAAAAAAQABAAAARcEMhJqw046807TkCQeSNjnh9hpKVaAoJwvB1gxEdhzIYgz3fPKRiNIYdSIF6pFiZ5LJJMRqtWi9WaeVmu2e0WAAA7"
        import base64
        img = tk.PhotoImage(data=base64.b64decode(icon_data))
        root.iconphoto(True, img)
    except Exception:
        pass

    app = RifinireWindow(root, args)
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
