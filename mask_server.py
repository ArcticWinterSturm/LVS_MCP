#!/usr/bin/env python3
"""
mask_server.py  —  Batonpass Mask MCP Server
──────────────────────────────────────────────────────────────────────────────
Internal name : BatonpassMaskBuilder
Version       : 1.1.0
License       : AGPLv3
Developer     : ArcticWinter
──────────────────────────────────────────────────────────────────────────────

Local-only detached MCP server for mask generation.  Works with any MCP client:
  • Qwen Studio     — uvx python C:\editing\mask_server.py
  • Claude Desktop  — python.exe mask_server.py
  • Any JSON-RPC stdio client

Architecture
────────────
1. AI calls mask(prompt)
2. Server resolves stem, allocates job, writes prompt file
3. Server spawns a DETACHED mask_runner.py process (Runware API call)
4. Returns JSON "ok" to the AI immediately — rendering happens in background

Why the uvx python pattern?
───────────────────────────
Qwen Studio requires `uvx` as the command wrapper. Using `uvx python`
starts a uv-managed interpreter that runs the script directly, letting
mcp.run() own the STDIO transport natively. The `fastmcp run` wrapper
intercepts and buffers the streams in a way that causes Qwen to see the
connection drop instantly (-32000).

Logging
───────
All server logs go to stderr so they appear in the MCP client log
without interfering with the JSON-RPC protocol on stdout.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from site_bridge import bridge_user_site

# ── Logging to stderr (never touches the MCP stdio transport) ────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [mask_server] %(levelname)s  %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stderr,
)
log = logging.getLogger("mask_server")


# ── Make uvx-launched Python able to see user-site packages ─────────────────
bridge_user_site()

# ── FastMCP import ───────────────────────────────────────────────────────────
try:
    from fastmcp import FastMCP
except ImportError:
    log.fatal("fastmcp not installed.  Run:  pip install fastmcp")
    sys.exit(1)

# ── Locate companion files next to this script ──────────────────────────────
SERVER_DIR = Path(__file__).resolve().parent
RUNNER     = SERVER_DIR / "mask_runner.py"

# ── Add server directory to sys.path for mask_common import ─────────────────
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

try:
    from mask_common import (
        DEFAULT_API_URL, DEFAULT_MCP_LIMIT, DEFAULT_MODEL, allocate_job,
        base_dir_from, collect_outstanding, collect_unreported_completed,
        is_seq_token, log_file_path, next_seq_raw, normalize_stem,
        parse_mask_prompt, parse_seq_token, read_runware_key, resolve_source,
        resolve_seq_mask_source, seq_target_raw, masks_dir,
    )
    log.info("mask_common module imported successfully")
except ImportError as e:
    log.fatal("Cannot import mask_common: %s", e)
    sys.exit(1)

# ── Default configuration ───────────────────────────────────────────────────
BASE_DIR  = base_dir_from(default_dir=SERVER_DIR)
MODEL     = os.environ.get("RUNWARE_MODEL", DEFAULT_MODEL)
API_URL   = os.environ.get("RUNWARE_API_URL", DEFAULT_API_URL)
MCP_LIMIT = int(os.environ.get("MASK_MAX_MCP", str(DEFAULT_MCP_LIMIT)))

# ─────────────────────────────────────────────────────────────────────────────
mcp = FastMCP("BatonpassMaskBuilder")
# ─────────────────────────────────────────────────────────────────────────────


def _python() -> str:
    """Return the Python interpreter running this server."""
    return sys.executable or "python3"


def _spawn_runner(job: Dict[str, Any], base_dir: Path) -> Path:
    """
    Spawn mask_runner.py as a fully detached process.

    Critical Windows details:
    - stdin=DEVNULL prevents the child from inheriting MCP transport pipes
    - close_fds=True prevents handle leak
    - DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP gives the child its own
      console and process group so it survives if the MCP server exits
    """
    log_path = log_file_path(base_dir, job["stem"], int(job["index"]))
    cmd = [
        _python(), str(RUNNER),
        "--base-dir", str(base_dir),
        "--stem", job["stem"],
        "--index", str(job["index"]),
        "--source", job["source"],
        "--output", job["output"],
        "--prompt-file", job["prompt_file"],
        "--model", job.get("model", MODEL),
        "--api-url", API_URL,
        "--mode", job.get("mode", "standard"),
    ]
    log_path.parent.mkdir(parents=True, exist_ok=True)

    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write("\n── spawned mask runner ──\n")
        fh.write(" ".join(cmd[:8]) + " ...\n")
        fh.flush()

        kwargs: Dict[str, Any] = {
            "stdin":  subprocess.DEVNULL,
            "stdout": fh,
            "stderr": subprocess.STDOUT,
            "close_fds": True,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.DETACHED_PROCESS
            )
        else:
            kwargs["start_new_session"] = True

        subprocess.Popen(cmd, **kwargs)

    log.info("Runner spawned for %s mask %s", job["stem"], job["index"])
    return log_path


def _response(
    stem: str,
    submitted: Optional[Dict[str, Any]],
    base_dir: Path,
    sent_log: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build the JSON response including any newly completed masks."""
    received   = collect_unreported_completed(base_dir, stem, mark_reported=True)
    outstanding = collect_outstanding(base_dir, stem)

    messages: List[str] = []
    if submitted:
        messages.append(f"mask {submitted['index']} success sent")
    for r in received:
        messages.append(f"mask {r['index']} received")
    for o in outstanding:
        if submitted and int(o.get("index", 0)) == int(submitted["index"]):
            continue
        messages.append(f"mask {o['index']} not returned yet")

    out: Dict[str, Any] = {
        "status": "ok",
        "file": stem,
        "message": "; ".join(messages) if messages else "no new mask status",
        "model": MODEL,
        "masks_dir": str(masks_dir(base_dir)),
        "limit": MCP_LIMIT,
    }
    if submitted:
        out.update({
            "submitted_mask": int(submitted["index"]),
            "expected_output": submitted["output"],
            "source": submitted["source"],
        })
        if sent_log:
            out["log"] = str(sent_log)
    if received:
        out["received"] = [
            {"mask": int(r["index"]), "output": r.get("output"), "seed": r.get("seed")}
            for r in received
        ]
    if outstanding:
        out["outstanding"] = [
            {"mask": int(o["index"]), "expected_output": o.get("output"),
             "status": o.get("status")}
            for o in outstanding
        ]
    return out


# ─────────────────────────────────────────────────────────────────────────────
# MCP TOOLS
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
def mask(prompt: str) -> str:
    """
    Submit one detached mask build. Input format: DSC04278 mask instructions...

    The server auto-increments mask numbers per DSC stem and writes outputs to
    ./masks/DSC04278_maskN.png relative to the directory where the server runs.
    The MCP server is capped at six submissions per DSC because every call can
    spend real Runware money.
    """
    log.info("═══ mask called ═══")

    try:
        raw = (prompt or "").strip()
        parts = raw.split(None, 1)
        mode = "standard"
        seq_flag, want_edited = parse_seq_token(parts[0]) if parts else (False, False)

        if seq_flag:
            instructions = parts[1].strip() if len(parts) > 1 else ""
            if not instructions:
                raise ValueError("SEQ needs mask instructions after the SEQ token")
            # Mask FOLLOWS the editor's pinned frame (advance=False) so SEQ /
            # SEQ_edited target the SAME raw the editor last claimed.
            seq_raw = seq_target_raw(script_dir=SERVER_DIR, base_dir=BASE_DIR,
                                     advance=False)
            if seq_raw is None:
                raise RuntimeError(
                    "SEQ: every raw under ./raws already has a *_backup.bak"
                )
            stem, source = resolve_seq_mask_source(BASE_DIR, seq_raw, want_edited)
            mode = "seq"
        else:
            stem, instructions = parse_mask_prompt(prompt)
            source = resolve_source(BASE_DIR, stem)

        # Preflight only — never return or log the paid key.
        read_runware_key(base_dir=BASE_DIR, script_dir=SERVER_DIR)

        job = allocate_job(BASE_DIR, stem, instructions, source, MODEL, MCP_LIMIT)
        job["mode"] = mode

        log_path = _spawn_runner(job, BASE_DIR)
        resp = _response(stem, job, BASE_DIR, sent_log=log_path)

        if mode == "seq":
            resp["seq"] = {"selected_raw": str(source)}

        log.info("✓ mask job submitted — runner in background")
        return json.dumps(resp, indent=2)

    except Exception as e:
        log.error("mask failed: %s", e)
        return json.dumps({"status": "error", "error": str(e)}, indent=2)


# ─────────────────────────────────────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    global BASE_DIR, MODEL, API_URL, MCP_LIMIT

    ap = argparse.ArgumentParser(description="Batonpass local detached mask MCP server")
    ap.add_argument("--base-dir", default=None,
                    help="Working folder containing select/ and receiving masks/")
    ap.add_argument("--model", default=MODEL,
                    help="Runware AIR model id")
    ap.add_argument("--api-url", default=API_URL)
    ap.add_argument("--limit", type=int, default=MCP_LIMIT,
                    help="MCP submission cap per basename")
    ns = ap.parse_args()

    BASE_DIR  = base_dir_from(ns.base_dir, SERVER_DIR)
    MODEL     = ns.model
    API_URL   = ns.api_url
    MCP_LIMIT = ns.limit
    masks_dir(BASE_DIR).mkdir(parents=True, exist_ok=True)

    log.info("Starting BatonpassMaskBuilder MCP server (stdio)")
    log.info("  base_dir:  %s", BASE_DIR)
    log.info("  select:    %s", BASE_DIR / "select")
    log.info("  masks:     %s", masks_dir(BASE_DIR))
    log.info("  model:     %s", MODEL)
    log.info("  limit:     %s", MCP_LIMIT)
    log.info("  python:    %s", sys.executable)

    mcp.run()


if __name__ == "__main__":
    main()
