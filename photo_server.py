#!/usr/bin/env python3
"""
photo_server.py  —  Batonpass MCP Server
──────────────────────────────────────────────────────────────────────────────
Internal name : Batonpass
Version       : 1.0.2
License       : AGPLv3
Developer     : ArcticWinter
──────────────────────────────────────────────────────────────────────────────

Universal stdio MCP server for photo editing.  Works with any MCP client:
  • Claude Desktop  — python.exe  photo_server.py
  • Qwen Studio     — uvx fastmcp run C:/editing/photo_server.py
  • Antigravity     — python.exe  photo_server.py  (stdio)
  • Any JSON-RPC stdio client

Architecture
────────────
1. AI calls  process_photo(prompt)
2. Server IN-PROCESS (no subprocess):
     a. Parses the prompt        (photoedit module — direct import)
     b. Resolves RAW file        (fast fs lookup)
     c. Resolves preview JPG     (fast fs lookup)
     d. Writes + validates PP3   (pure Python, no external tools)
     e. Spawns a DETACHED Tkinter progress window (batonpass_runner.py)
     f. Returns JSON "command_landed" to the AI
3. The Tkinter process runs rawtherapee-cli → ImageMagick in the background.

Why in-process?
───────────────
When this server runs as an MCP stdio server its stdin/stdout are the
JSON-RPC transport.  Spawning `python photoedit.py --dry-run` as a child
subprocess causes a Windows pipe handle inheritance deadlock — the parent
subprocess.run() never sees EOF.  By importing photoedit as a module and
calling functions directly we eliminate the subprocess entirely.

Logging
───────
All server logs go to stderr so they appear in the terminal / MCP client log
without interfering with the JSON-RPC protocol on stdout.
"""

from __future__ import annotations

import json
import logging
import os
import site
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, Optional

# ── Logging to stderr (never touches the MCP stdio transport) ────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [batonpass] %(levelname)s  %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stderr,
)
log = logging.getLogger("batonpass")


def _add_compat_site_packages() -> None:
    """Bridge user-site and system-Python site-packages into sys.path so
    packages such as fastmcp and Pillow are visible when launched via
    `uvx python photo_server.py`. The bridge logic is shared with the
    runner and lives in site_bridge.py."""
    try:
        from site_bridge import bridge_user_site
    except ImportError:
        # site_bridge is a sibling file; fall through quietly so the
        # original failure mode (no fastmcp) still surfaces with its own
        # message.
        return
    for added in bridge_user_site():
        log.info("site_bridge: added %s", added)


_add_compat_site_packages()

# ── FastMCP import ───────────────────────────────────────────────────────────
try:
    from fastmcp import FastMCP
except ImportError:
    log.fatal("fastmcp not installed.  Run:  pip install fastmcp")
    sys.exit(1)

# ── Locate companion files next to this script ──────────────────────────────
_SERVER_DIR = Path(__file__).resolve().parent
_RUNNER     = _SERVER_DIR / "batonpass_runner.py"

def _clean_path(value: str) -> Path:
    return Path(os.path.normpath(str(value))).expanduser()

# ── Default paths (override with env vars) ───────────────────────────────────
_RAW_DIR     = _clean_path(os.environ.get("BATONPASS_RAW_DIR",     str(_SERVER_DIR / "raws")))
_PREVIEW_DIR = _clean_path(os.environ.get("BATONPASS_PREVIEW_DIR", str(_SERVER_DIR / "select")))
_OUT_DIR     = _clean_path(os.environ.get("BATONPASS_OUT_DIR",     str(_SERVER_DIR / "edits")))

# ── Import photoedit as a module (the core fix) ─────────────────────────────
# Add the server directory to sys.path so we can import photoedit directly.
# This is the key change: no more subprocess.run() for dry-run.
if str(_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVER_DIR))

try:
    import photoedit
    log.info("photoedit module imported from %s", photoedit.__file__)
except ImportError as e:
    log.fatal("Cannot import photoedit: %s", e)
    sys.exit(1)


# ─────────────────────────────────────────────────────────────────────────────
mcp = FastMCP("PhotoEdit")
# ─────────────────────────────────────────────────────────────────────────────


def _python() -> str:
    """Return the Python interpreter running this server."""
    return sys.executable or "python3"


# _MOCK_PRE_STATS removed — server now uses real identify stats from
# verify_baseline's _stats field when a select JPEG is present.
# Fallback for missing preview: neutral 43% mean (dim-normal boundary).
_FALLBACK_PRE_STATS = {"mean_quantum": 28000.0, "stddev_quantum": 12000.0,
                        "min_quantum": 0.0, "max_quantum": 65535.0}


def _run_dry_run_inprocess(prompt: str, wb: str = "disable", histogram: str = "disable") -> Dict[str, Any]:
    """
    In-process dry-run: parse prompt, resolve files, compile recipe, write PP3.

    This replaces the old subprocess-based approach that deadlocked on Windows
    when running as an MCP stdio server.  Everything here is pure Python — no
    external tool invocation, no subprocess, no pipe handles.
    """
    log.info("── dry-run start ──")
    log.info("  prompt: %s", prompt)

    # 1. Parse the edit text
    try:
        parsed = photoedit.parse_edit_text(prompt)
    except ValueError as e:
        log.error("  parse failed: %s", e)
        return {"status": "error", "error": f"Parse error: {e}"}

    log.info("  target: %s", parsed.target)
    log.info("  params: %s", parsed.params)
    if parsed.notes:
        log.info("  notes:  %s", parsed.notes)

    # 2. Resolve RAW file
    try:
        raw_path = photoedit.resolve_raw(parsed.target, _RAW_DIR)
    except FileNotFoundError as e:
        log.error("  RAW resolve failed: %s", e)
        return {"status": "error", "error": str(e)}

    log.info("  raw:     %s", raw_path)

    # 3. Resolve preview JPG and verify it (confirms select/ JPEG is sane)
    preview_path = photoedit.resolve_preview(raw_path, _PREVIEW_DIR)
    log.info("  preview: %s", preview_path or "(none)")

    baseline_verify = None
    if preview_path:
        baseline_verify = photoedit.verify_baseline(preview_path)
        log.info("  baseline: ok=%s mean=%.1f%%", baseline_verify["ok"],
                 baseline_verify.get("luma", 0.0))
        if not baseline_verify["ok"]:
            log.warning("  baseline WARN: %s", baseline_verify["note"])

    # Compute histogram match confidence if histogram is enabled (Feature B)
    hist_match_conf = None
    if histogram == "enable" and preview_path and raw_path:
        import tempfile
        embedded_jpg = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
                embedded_jpg = Path(tmp.name)
            extracted = photoedit.extract_preview_from_raw(raw_path, embedded_jpg)
            if extracted and extracted.exists():
                emb_stats = photoedit.identify_stats(extracted)
                if "mean_quantum" in emb_stats and baseline_verify and "luma" in baseline_verify:
                    luma_raw = photoedit.norm_mean(emb_stats) * 100.0
                    luma_select = baseline_verify["luma"]
                    diff = abs(luma_raw - luma_select)
                    hist_match_conf = max(0.0, min(100.0, 100.0 - diff))
        except Exception as e:
            log.warning("  failed to compute histogram match confidence: %s", e)
        finally:
            if embedded_jpg is not None:
                try:
                    embedded_jpg.unlink(missing_ok=True)
                except Exception:
                    pass

    # 4. Compile recipe — use real luma from baseline identify if available,
    #    otherwise fall back to neutral 43% mean. This makes exposure compilation
    #    respond to the actual image brightness instead of a hardcoded constant.
    pre_stats = (baseline_verify.get("_stats") or _FALLBACK_PRE_STATS
                 if baseline_verify else _FALLBACK_PRE_STATS)
    recipe = photoedit.compile_params_to_recipe(
        parsed.params, pre_stats, raw_path, parsed.raw_text
    )
    recipe["unclamped_params"] = dict(getattr(parsed, "raw_params", parsed.params))

    # Extract shot temperature from recipe's wb_info if wb is enabled (Feature A)
    shot_temp = recipe.get("wb_info", {}).get("color_temp") if wb == "enable" and recipe.get("wb_info") else None

    # 5. Write PP3
    _OUT_DIR.mkdir(parents=True, exist_ok=True)
    pp3_path = _OUT_DIR / "recipes" / f"{raw_path.stem}.pp3"
    try:
        photoedit.write_pp3(
            recipe, pp3_path, camera_ext=raw_path.suffix.lower()
        )
    except Exception as e:
        log.error("  PP3 write failed: %s", e)
        return {"status": "error", "error": f"PP3 write error: {e}"}

    log.info("  pp3:     %s", pp3_path)

    # XMP backup sidecar. Missing template is a silent skip; success is
    # returned to the model as "XMP backup success".
    xmp_result = None
    if hasattr(photoedit, "write_xmp"):
        try:
            xmp_result = photoedit.write_xmp(
                recipe, raw_path, raw_path.parent,
                camera_ext=raw_path.suffix.lower(),
            )
            if xmp_result and xmp_result.get("status") == "ok":
                log.info("  xmp:     %s", xmp_result.get("xmp"))
            elif xmp_result and xmp_result.get("status") == "error":
                log.warning("  XMP backup failed: %s", xmp_result.get("error"))
        except Exception as e:
            xmp_result = {"status": "error", "error": str(e)}
            log.warning("  XMP backup exception: %s", e)

    # 6. Validate PP3 was written and contains expected sections
    if not pp3_path.exists():
        log.error("  PP3 not on disk after write")
        return {"status": "error", "error": f"PP3 not found after write: {pp3_path}"}

    pp3_text = pp3_path.read_text(encoding="utf-8", errors="replace")
    missing_sections = []
    for section in ["[Version]", "[Exposure]", "[White Balance]", "[ColorToning]"]:
        if section not in pp3_text:
            missing_sections.append(section)
    if missing_sections:
        log.error("  PP3 missing sections: %s", missing_sections)
        return {
            "status": "error",
            "error": f"PP3 missing sections: {missing_sections}",
        }

    log.info("  PP3 validated ✓  (%d bytes, all sections present)", len(pp3_text))
    log.info("── dry-run complete ──")

    # Translate dot-keyed hsl params to underscore for consistent model output
    def _dot_to_under(d):
        return {k.replace(".", "_"): v for k, v in d.items()}

    return {
        "status": "dry_run",
        "baseline_verify": baseline_verify,
        "raw_path": str(raw_path),
        "preview_path": str(preview_path) if preview_path else None,
        "pp3_path": str(pp3_path),
        "params_parsed": _dot_to_under(parsed.params),
        "params_compiled": {k: v for k, v in recipe.items() if k != "hsl"},
        "hsl": {
            colour: channels
            for colour, channels in recipe.get("hsl", {}).items()
            if any(abs(float(v)) > 0.01 for v in channels.values())
        },
        "notes": parsed.notes,
        "raw_wb_kelvin": shot_temp,
        "histogram_match_confidence": hist_match_conf,
        "xmp_result": xmp_result,
    }


def _surface_xmp_result(res: Dict[str, Any], dry: Dict[str, Any]) -> None:
    xmp = dry.get("xmp_result") or {}
    if xmp.get("status") == "ok":
        res["xmp_status"] = "XMP backup success"
        if xmp.get("xmp"):
            res["xmp"] = xmp.get("xmp")
        if xmp.get("bak"):
            res["xmp_bak"] = xmp.get("bak")
    elif xmp.get("status") == "error":
        res["xmp_error"] = xmp.get("error")


def _spawn_runner(
    prompt: str,
    raw_path: str,
    pp3_path: str,
    preview_path: Optional[str],
    compiled: Optional[Dict[str, Any]] = None,
    render_8bit: bool = False,
    n_preview_mp: Optional[float] = None,
    x_output_mp: Optional[float] = None,
) -> None:
    """
    Spawn batonpass_runner.py as a fully detached process with Tkinter UI.

    Critical Windows details:
    - stdin=DEVNULL prevents the child from inheriting MCP transport pipes
    - close_fds=True prevents handle leak
    - DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP gives the child its own
      console and process group so it survives if the MCP server exits
    """
    cmd = [
        _python(),
        str(_RUNNER),
        "--prompt",      prompt,
        "--raw",         raw_path,
        "--pp3",         pp3_path,
        "--out-dir",     str(_OUT_DIR),
        "--raw-dir",     str(_RAW_DIR),
        "--preview-dir", str(_PREVIEW_DIR),
    ]
    if preview_path:
        cmd += ["--preview", preview_path]
    if render_8bit:
        cmd += ["--8bit"]
    if n_preview_mp is not None:
        cmd += ["--n-preview", str(float(n_preview_mp))]
    if x_output_mp is not None:
        cmd += ["--x-output", str(float(x_output_mp))]

    # Pass compiled ImageMagick controls to the runner.  Do not make the
    # detached renderer re-parse prompt text; the server has already resolved
    # aliases, ranges and defaults into the recipe.
    compiled = compiled or {}

    def _add_float(flag: str, key: str) -> None:
        val = compiled.get(key)
        if val is not None:
            try:
                cmd.extend([flag, str(float(val))])
            except (TypeError, ValueError):
                pass

    _add_float("--softglow", "softglow")
    _add_float("--softglow-radius", "softglow_radius")
    _add_float("--softglow-bright", "softglow_bright")
    _add_float("--im-gamma", "imagemagick_gamma")
    _add_float("--im-sigmoid-contrast", "imagemagick_sigmoid_contrast")

    # Optional quality/performance control; 0.5 is the fast default.
    scale = os.environ.get("BATONPASS_SOFTGLOW_SCALE", "0.5")
    cmd.extend(["--softglow-scale", scale])

    log.info("Spawning runner: %s", " ".join(cmd[:4]) + " ...")

    kwargs: Dict[str, Any] = {
        "stdin":     subprocess.DEVNULL,
        "stdout":    subprocess.DEVNULL,
        "stderr":    subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        # Give the Tkinter process its own console + process group
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.DETACHED_PROCESS
        )
    else:
        kwargs["start_new_session"] = True

    subprocess.Popen(cmd, **kwargs)
    log.info("Runner spawned ✓")


# ─────────────────────────────────────────────────────────────────────────────
# MCP TOOLS
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
def process_photo(prompt: str) -> str:
    """
    Edit a RAW photo. Prompt format: FILENAME_STEM param_name value ...
    First token must be the file stem or number. Parameters are underscore_separated.
    """
    log.info("═══ process_photo called ═══")

    try:
        import importlib
        importlib.reload(photoedit)
        log.info("Dynamic reload of photoedit module completed successfully.")
    except Exception as reload_err:
        log.warning("Dynamic reload of photoedit module failed: %s", reload_err)

    if not prompt or not prompt.strip():
        log.warning("Empty prompt received")
        return json.dumps({
            "status":  "error",
            "message": "Empty prompt. Provide a filename and edit intent.",
        }, indent=2)

    import re
    wb = "disable"
    histogram = "disable"
    overwrite = "disable"
    render_8bit = "disable"

    prompt_lower = prompt.lower()
    # Parse from prompt string if present (case-insensitive, supporting colons, spaces, dashes, and underscores)
    if re.search(r"\bwb[:\s_-]+enable\b", prompt_lower):
        wb = "enable"
    elif re.search(r"\bwb[:\s_-]+disable\b", prompt_lower):
        wb = "disable"

    if re.search(r"\bhistogram\b", prompt_lower):
        if not re.search(r"\bhistogram[:\s_-]+disable\b", prompt_lower):
            histogram = "enable"
        else:
            histogram = "disable"

    if re.search(r"\boverwrite\b", prompt_lower):
        if not re.search(r"\boverwrite[:\s_-]+disable\b", prompt_lower):
            overwrite = "enable"
        else:
            overwrite = "disable"

    bit_pat = r"(?<!\w)(?:8[-_\s]*bit|eight[-_\s]*bit)(?!\w)"
    if re.search(bit_pat, prompt_lower):
        if not re.search(r"(?<!\w)(?:8[-_\s]*bit|eight[-_\s]*bit)[:\s_-]+disable\b", prompt_lower):
            render_8bit = "enable"
        else:
            render_8bit = "disable"

    # Operator-only size knobs. Hidden from the MCP-facing model; surfaced
    # via documentation to specific operator profiles only.
    n_preview_mp: Optional[float] = None
    x_output_mp: Optional[float] = None
    m_n = re.search(r"\bn_preview[:\s=_-]+([0-9]+(?:\.[0-9]+)?)\b", prompt, re.I)
    if m_n:
        try:
            n_preview_mp = max(1.0, float(m_n.group(1)))
        except ValueError:
            pass
    m_x = re.search(r"\bx_output[:\s=_-]+([0-9]+(?:\.[0-9]+)?)\b", prompt, re.I)
    if m_x:
        try:
            x_output_mp = max(1.0, float(m_x.group(1)))
        except ValueError:
            pass

    # Clean the prompt string in correct order of specificity
    clean_prompt = prompt
    for flag in [r"\bwb[:\s_-]+enable\b", r"\bwb[:\s_-]+disable\b",
                 r"\bhistogram[:\s_-]+enable\b", r"\bhistogram[:\s_-]+disable\b", r"\bhistogram\b",
                 r"\boverwrite[:\s_-]+enable\b", r"\boverwrite[:\s_-]+disable\b", r"\boverwrite\b",
                 r"(?<!\w)(?:8[-_\s]*bit|eight[-_\s]*bit)[:\s_-]+enable\b",
                 r"(?<!\w)(?:8[-_\s]*bit|eight[-_\s]*bit)[:\s_-]+disable\b",
                 r"(?<!\w)(?:8[-_\s]*bit|eight[-_\s]*bit)(?!\w)",
                 r"\bn_preview[:\s=_-]+[0-9]+(?:\.[0-9]+)?\b",
                 r"\bx_output[:\s=_-]+[0-9]+(?:\.[0-9]+)?\b"]:
        clean_prompt = re.sub(flag, "", clean_prompt, flags=re.I)
    clean_prompt = " ".join(clean_prompt.split()) # normalize spacing

    # ── Step 1: resolve files in-process to check if output already exists ──
    # SEQ shortcut — first token "SEQ" → next raw under ./raws missing a
    # *_backup.bak sibling. We rewrite the prompt so the rest of the pipeline
    # (parse_edit_text, dry-run, runner) sees a normal stem prompt.
    try:
        first_tok = clean_prompt.split(None, 1)[0] if clean_prompt.split() else ""
        if first_tok.upper() == "SEQ":
            # Lazy import to keep mask deps out of the photo-only path.
            try:
                from mask_common import seq_target_raw as _seq_target_raw
            except Exception as ie:
                raise RuntimeError(f"SEQ requires mask_common on path: {ie}")
            # EDITOR: advance the sequence and PIN this frame so a later
            # SEQ / SEQ_edited mask follows the SAME raw (advance=True).
            seq_raw = _seq_target_raw(script_dir=_SERVER_DIR, base_dir=_SERVER_DIR,
                                      advance=True)
            if seq_raw is None:
                raise RuntimeError(
                    "SEQ: every raw under ./raws already has a *_backup.bak"
                )
            remainder = clean_prompt.split(None, 1)[1] if len(clean_prompt.split(None, 1)) > 1 else ""
            log.info("SEQ mode: selected raw %s", seq_raw)
            clean_prompt = f"{seq_raw.stem} {remainder}".strip()

        parsed = photoedit.parse_edit_text(clean_prompt)
        raw_path = photoedit.resolve_raw(parsed.target, _RAW_DIR)
    except Exception as e:
        log.error("Failed to parse prompt or resolve RAW file: %s", e)
        return json.dumps({
            "status":  "error",
            "message": f"Validation failed: {e}",
        }, indent=2)

    final_png = _OUT_DIR / f"{raw_path.stem}_edited.png"
    preview_jpg = _OUT_DIR / "output" / f"{raw_path.stem}_edited.jpg"

    # Define zero defaults for clean output
    _zero_defaults = {
        "brightness": 0.0, "dehaze": 0.0, "sharpen": 0.0,
        "sharpen_radius": 0.8, "softglow": 0.0, "softglow_bright": 150.0,
        "softglow_radius": 10.0, "split_balance": 0.0,
        "split_highlight_hue": 0.0, "split_highlight_sat": 0.0,
        "split_shadow_hue": 0.0, "split_shadow_sat": 0.0,
        "lab_chromaticity": 0.0, "imagemagick_gamma": 1.0,
        "wavelet_fine": 0.0, "wavelet_coarse": 0.0,
        "wb_shot_temperature": None, "warmth": 0.0, "whites": 0.0,
        "saturation": 0.0, "vibrance": 0.0, "wb_kelvin_base": None,
        "green_tint": 0.0, "mag_tint": 0.0,
    }

    # If output files already exist and overwrite is not enabled, skip background render
    if final_png.exists() and preview_jpg.exists() and overwrite != "enable":
        log.info("Output file %s already exists and overwrite:enable is not set. Skipping render.", final_png.name)
        try:
            dry = _run_dry_run_inprocess(clean_prompt, wb=wb, histogram=histogram)
        except Exception as e:
            return json.dumps({"status": "error", "message": f"Validation failed during skip: {e}"}, indent=2)
            
        if dry.get("status") == "error":
            return json.dumps({"status": "error", "message": dry.get("error"), "detail": dry}, indent=2)

        _colour = dry.get("params_compiled", {})
        colour_out = {
            k: v for k, v in _colour.items()
            if k != "tint" and (k not in _zero_defaults or v != _zero_defaults[k])
        }
        hsl_out = {}
        for colour, channels in dry.get("hsl", {}).items():
            for ch, v in channels.items():
                if abs(float(v)) > 0.01:
                    hsl_out[f"hsl_{colour}_{ch}"] = round(float(v), 1)
        if hsl_out:
            colour_out["hsl"] = hsl_out

        res = {
            "status":   "ok",
            "file":     Path(raw_path).name,
            "baseline": {
                k: v for k, v in (dry.get("baseline_verify") or {"ok": None}).items()
                if k not in ("_stats",)
            },
        }
        if colour_out:
            res["colour"] = colour_out
        if dry.get("raw_wb_kelvin") is not None:
            res["raw_wb_kelvin"] = dry["raw_wb_kelvin"]
        if dry.get("histogram_match_confidence") is not None:
            res["histogram_match_confidence"] = dry["histogram_match_confidence"]
        _surface_xmp_result(res, dry)
        # render_depth / output size / overwrite are operator-only controls
        # and are intentionally not surfaced to the MCP model.

        warnings = dry.get("params_compiled", {}).get("warnings", [])
        if warnings:
            res["warnings"] = warnings
        return json.dumps(res, indent=2)

    # ── Step 2: in-process dry-run (parse + resolve + write PP3) ─────────────
    try:
        dry = _run_dry_run_inprocess(clean_prompt, wb=wb, histogram=histogram)
    except Exception as e:
        log.error("Unexpected error in dry-run: %s\n%s", e, traceback.format_exc())
        return json.dumps({
            "status":  "error",
            "message": f"Internal error during validation: {e}",
        }, indent=2)

    if dry.get("status") == "error":
        log.error("Dry-run failed: %s", dry.get("error"))
        return json.dumps({
            "status":  "error",
            "message": f"Validation failed: {dry.get('error', 'unknown')}",
            "detail":  dry,
        }, indent=2)

    raw_path     = dry.get("raw_path")
    pp3_path     = dry.get("pp3_path")
    preview_path = dry.get("preview_path")

    # Sanity checks
    missing: list[str] = []
    if not raw_path or not Path(raw_path).exists():
        missing.append(f"RAW not found: {raw_path}")
    if not pp3_path or not Path(pp3_path).exists():
        missing.append(f"PP3 not written: {pp3_path}")

    if missing:
        log.error("Post-dry-run file check failed: %s", missing)
        return json.dumps({
            "status":  "error",
            "message": "File check failed after validation.",
            "missing": missing,
            "detail":  dry,
        }, indent=2)

    # ── Step 3: spawn the render runner (Tkinter UI + actual render) ─────────
    try:
        _spawn_runner(
            prompt       = clean_prompt,
            raw_path     = raw_path,
            pp3_path     = pp3_path,
            preview_path = preview_path,
            compiled     = dry.get("params_compiled", {}),
            render_8bit  = (render_8bit == "enable"),
            n_preview_mp = n_preview_mp,
            x_output_mp  = x_output_mp,
        )
    except Exception as e:
        log.error("Runner spawn failed: %s\n%s", e, traceback.format_exc())
        return json.dumps({
            "status":  "error",
            "message": f"Failed to spawn render process: {e}",
        }, indent=2)

    # ── Step 4: return immediately ───────────────────────────────────────────
    log.info("✓ command_landed — render running in background")
    _colour = dry.get("params_compiled", {})
    colour_out = {
        k: v for k, v in _colour.items()
        if k != "tint" and (k not in _zero_defaults or v != _zero_defaults[k])
    }
    hsl_out = {}
    for colour, channels in dry.get("hsl", {}).items():
        for ch, v in channels.items():
            if abs(float(v)) > 0.01:
                hsl_out[f"hsl_{colour}_{ch}"] = round(float(v), 1)
    if hsl_out:
        colour_out["hsl"] = hsl_out

    res = {
        "status":   "ok",
        "file":     Path(raw_path).name,
        "baseline": {
            k: v for k, v in (dry.get("baseline_verify") or {"ok": None}).items()
            if k not in ("_stats",)
        },
    }
    if colour_out:
        res["colour"] = colour_out
    if dry.get("raw_wb_kelvin") is not None:
        res["raw_wb_kelvin"] = dry["raw_wb_kelvin"]
    if dry.get("histogram_match_confidence") is not None:
        res["histogram_match_confidence"] = dry["histogram_match_confidence"]
    _surface_xmp_result(res, dry)
    # render_depth / output size / overwrite are operator-only controls
    # and are intentionally not surfaced to the MCP model.

    warnings = dry.get("params_compiled", {}).get("warnings", [])
    if warnings:
        res["warnings"] = warnings
    return json.dumps(res, indent=2)


# ─────────────────────────────────────────────────────────────────────────────
def _mask_secret(value: Optional[str]) -> str:
    """Mask a token for logs."""
    if not value:
        return "(none)"
    if len(value) <= 8:
        return "***"
    return f"{value[:4]}…{value[-4:]}"


def _build_token_middleware(token: Optional[str]):
    """
    Build Starlette middleware for SSE token auth.

    ChatGPT can be used with "No Auth" by putting the token in the SSE URL:
        https://example.ngrok-free.app/sse?token=...

    If a client supports headers, Bearer auth also works:
        Authorization: Bearer ...

    For compatibility with FastMCP's SSE transport, only the initial GET /sse
    handshake is blocked.  The SSE session then hands the client an unguessable
    message endpoint.  Requiring the token on every POST would break clients
    that can only put the token on the SSE URL.
    """
    if not token:
        return []

    try:
        from starlette.middleware.base import BaseHTTPMiddleware
        from starlette.middleware import Middleware
        from starlette.responses import Response
    except ImportError as e:
        raise RuntimeError(
            "SSE token auth requires starlette. Install/upgrade fastmcp with "
            "its web dependencies, or run without --token."
        ) from e

    class TokenAuthMiddleware(BaseHTTPMiddleware):
        def __init__(self, app, token: str):
            super().__init__(app)
            self.token = token

        async def dispatch(self, request, call_next):
            path = request.url.path.rstrip("/") or "/"
            if path == "/sse" and request.method.upper() == "GET":
                supplied = request.query_params.get("token")
                auth_header = request.headers.get("authorization", "")
                if auth_header.lower().startswith("bearer "):
                    supplied = auth_header.split(" ", 1)[1].strip()
                if not supplied or supplied != self.token:
                    return Response("Unauthorized", status_code=401)
            return await call_next(request)

    return [Middleware(TokenAuthMiddleware, token=token)]


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Batonpass MCP server",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--sse", action="store_true",
                        help="Run an HTTP/SSE MCP server instead of stdio")
    parser.add_argument("--host", default="127.0.0.1",
                        help="Host/interface for SSE mode")
    parser.add_argument("--port", type=int, default=8000,
                        help="Port for SSE mode")
    parser.add_argument("--token", default=None,
                        help="Optional token required on GET /sse via ?token= or Bearer auth")
    args = parser.parse_args()

    if args.sse:
        log.info("Starting Batonpass MCP server (SSE)")
        log.info("  host:        %s", args.host)
        log.info("  port:        %d", args.port)
        log.info("  token:       %s", _mask_secret(args.token))
        log.info("  raw_dir:     %s", _RAW_DIR)
        log.info("  preview_dir: %s", _PREVIEW_DIR)
        log.info("  out_dir:     %s", _OUT_DIR)
        log.info("  python:      %s", sys.executable)

        middleware = _build_token_middleware(args.token)
        run_kwargs = {
            "transport": "sse",
            "host": args.host,
            "port": args.port,
        }
        if middleware:
            run_kwargs["middleware"] = middleware

        try:
            mcp.run(**run_kwargs)
        except TypeError as e:
            if middleware:
                log.fatal(
                    "This FastMCP version rejected middleware=. Upgrade fastmcp "
                    "or run without --token. Original error: %s", e,
                )
            raise
        return

    log.info("Starting Batonpass MCP server (stdio)")
    log.info("  raw_dir:     %s", _RAW_DIR)
    log.info("  preview_dir: %s", _PREVIEW_DIR)
    log.info("  out_dir:     %s", _OUT_DIR)
    log.info("  python:      %s", sys.executable)
    mcp.run()


if __name__ == "__main__":
    main()
