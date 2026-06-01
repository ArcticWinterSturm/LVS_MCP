#!/usr/bin/env python3
"""
Local-only detached MCP server for Batonpass mask generation.

Tool input format is intentionally simple:
    DSC04278 mask instructions here...

No public tunnel, no remote exposure. Each call submits one paid Runware job to a
detached runner and returns immediately.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional

try:
    from fastmcp import FastMCP
except ImportError:
    print("fastmcp not installed. Run: pip install fastmcp", file=sys.stderr)
    raise

from mask_common import (
    DEFAULT_API_URL, DEFAULT_MCP_LIMIT, DEFAULT_MODEL, allocate_job,
    base_dir_from, collect_outstanding, collect_unreported_completed,
    is_seq_token, log_file_path, next_seq_raw, normalize_stem,
    parse_mask_prompt, parse_seq_token, read_runware_key, resolve_source,
    resolve_seq_mask_source, seq_target_raw, masks_dir,
)

SERVER_DIR = Path(__file__).resolve().parent
RUNNER = SERVER_DIR / "mask_runner.py"
BASE_DIR = base_dir_from(default_dir=SERVER_DIR)
MODEL = os.environ.get("RUNWARE_MODEL", DEFAULT_MODEL)
API_URL = os.environ.get("RUNWARE_API_URL", DEFAULT_API_URL)
MCP_LIMIT = int(os.environ.get("MASK_MAX_MCP", str(DEFAULT_MCP_LIMIT)))

mcp = FastMCP("BatonpassMaskBuilder")


def _python() -> str:
    return sys.executable or "python3"


def spawn_runner(job: Dict[str, Any], base_dir: Path) -> Path:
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
    fh = open(log_path, "a", encoding="utf-8")
    fh.write("\n── spawned mask runner ──\n")
    fh.write(" ".join(cmd[:8]) + " ...\n")
    fh.flush()
    kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": fh,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)
    return log_path


def _response(stem: str, submitted: Optional[Dict[str, Any]], base_dir: Path,
              sent_log: Optional[Path] = None) -> Dict[str, Any]:
    received = collect_unreported_completed(base_dir, stem, mark_reported=True)
    outstanding = collect_outstanding(base_dir, stem)

    messages: list[str] = []
    if submitted:
        messages.append(f"mask {submitted['index']} success sent")
    for r in received:
        messages.append(f"mask {r['index']} received")
    # Only surface a compact outstanding note; this prevents the model thinking
    # a detached job failed merely because it has not finished yet.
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
            {"mask": int(o["index"]), "expected_output": o.get("output"), "status": o.get("status")}
            for o in outstanding
        ]
    return out


@mcp.tool()
def mask(prompt: str) -> str:
    """
    Submit one detached mask build. Input format: DSC04278 mask instructions...

    The server auto-increments mask numbers per DSC stem and writes outputs to
    ./masks/DSC04278_maskN.png relative to the directory where the server runs.
    The MCP server is capped at six submissions per DSC because every call can
    spend real Runware money.
    """
    try:
        # SEQ mode: pick the next raw under ./raws that has no _backup.bak yet.
        # The remainder of the prompt is used verbatim as the mask instructions.
        raw = (prompt or "").strip()
        parts = raw.split(None, 1)
        mode = "standard"
        seq_flag, want_edited = parse_seq_token(parts[0]) if parts else (False, False)
        if seq_flag:
            instructions = parts[1].strip() if len(parts) > 1 else ""
            if not instructions:
                raise ValueError("SEQ needs mask instructions after the SEQ token")
            # Mask FOLLOWS the editor's pinned frame (advance=False) so SEQ /
            # SEQ_edited target the SAME raw the editor last claimed, even
            # though that raw now carries a *_backup.bak.
            seq_raw = seq_target_raw(script_dir=SERVER_DIR, base_dir=BASE_DIR,
                                     advance=False)
            if seq_raw is None:
                raise RuntimeError(
                    "SEQ: every raw under ./raws already has a *_backup.bak"
                )
            # SEQ_edited → mask the edited render of the selected frame;
            # bare SEQ → mask the raw itself (historical behaviour).
            stem, source = resolve_seq_mask_source(BASE_DIR, seq_raw, want_edited)
            mode = "seq"
        else:
            stem, instructions = parse_mask_prompt(prompt)
            source = resolve_source(BASE_DIR, stem)
        # Preflight only. Never return or log the paid key. The detached runner
        # loads the same local runware.key file when it performs the API call.
        read_runware_key(base_dir=BASE_DIR, script_dir=SERVER_DIR)
        job = allocate_job(BASE_DIR, stem, instructions, source, MODEL, MCP_LIMIT)
        job["mode"] = mode
        log_path = spawn_runner(job, BASE_DIR)
        resp = _response(stem, job, BASE_DIR, sent_log=log_path)
        if mode == "seq":
            resp["seq"] = {"selected_raw": str(source)}
        return json.dumps(resp, indent=2)
    except Exception as e:
        return json.dumps({"status": "error", "error": str(e)}, indent=2)


def main() -> None:
    global BASE_DIR, MODEL, API_URL, MCP_LIMIT
    ap = argparse.ArgumentParser(description="Batonpass local detached mask MCP server")
    ap.add_argument("--base-dir", default=None, help="Working folder containing select/ and receiving masks/")
    ap.add_argument("--model", default=MODEL, help="Runware AIR model id")
    ap.add_argument("--api-url", default=API_URL)
    ap.add_argument("--limit", type=int, default=MCP_LIMIT, help="MCP submission cap per basename")
    ns = ap.parse_args()
    BASE_DIR = base_dir_from(ns.base_dir, SERVER_DIR)
    MODEL = ns.model
    API_URL = ns.api_url
    MCP_LIMIT = ns.limit
    masks_dir(BASE_DIR).mkdir(parents=True, exist_ok=True)
    print(f"[mask_server] base_dir: {BASE_DIR}", file=sys.stderr)
    print(f"[mask_server] select:   {BASE_DIR / 'select'}", file=sys.stderr)
    print(f"[mask_server] masks:    {masks_dir(BASE_DIR)}", file=sys.stderr)
    print(f"[mask_server] model:    {MODEL}", file=sys.stderr)
    print(f"[mask_server] limit:    {MCP_LIMIT}", file=sys.stderr)
    mcp.run()


if __name__ == "__main__":
    main()
