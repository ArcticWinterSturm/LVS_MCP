#!/usr/bin/env python3
"""Human CLI for Batonpass mask generation. Synchronous, same core as MCP."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from site_bridge import bridge_user_site

# Ensure uvx-launched Python can see user-site packages
bridge_user_site()

from mask_common import (
    DEFAULT_API_URL, DEFAULT_HUMAN_LIMIT, DEFAULT_MCP_LIMIT, DEFAULT_MODEL,
    allocate_job, base_dir_from, collect_unreported_completed, is_seq_token,
    log_file_path, mark_job, next_seq_raw, normalize_stem,
    parse_mask_prompt, parse_seq_token, read_runware_key, record_mask_to_db,
    resolve_seq_mask_source, seq_target_raw, resolve_source,
)
from mask_runner import run_mask_job


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Build a Batonpass mask synchronously via Runware FLUX.2 [klein] 4B"
    )
    ap.add_argument("edit", nargs="+", help="DSC basename plus mask prompt")
    ap.add_argument("--base-dir", default=None, help="Working folder containing select/ and receiving masks/")
    ap.add_argument("--model", default=os.environ.get("RUNWARE_MODEL", DEFAULT_MODEL))
    ap.add_argument("--api-url", default=os.environ.get("RUNWARE_API_URL", DEFAULT_API_URL))
    ap.add_argument("--human", action="store_true",
                    help="human/manual limit: allow up to 12 masks per basename instead of MCP's 6")
    ns = ap.parse_args()

    try:
        base_dir = base_dir_from(ns.base_dir, Path(__file__).resolve().parent)
        text = " ".join(ns.edit)
        # SEQ mode shortcut: first token "SEQ" → pick next raw under ./raws
        # that has no *_backup.bak sibling yet.
        toks = text.split(None, 1)
        mode = "standard"
        seq_flag, want_edited = parse_seq_token(toks[0]) if toks else (False, False)
        if seq_flag:
            prompt = toks[1].strip() if len(toks) > 1 else ""
            if not prompt:
                raise ValueError("SEQ needs mask instructions after the SEQ token")
            # Mask FOLLOWS the editor's pinned frame (advance=False) so it
            # targets the SAME raw the editor last claimed.
            seq_raw = seq_target_raw(
                script_dir=Path(__file__).resolve().parent,
                base_dir=base_dir,
                advance=False,
            )
            if seq_raw is None:
                raise RuntimeError(
                    "SEQ: every raw under ./raws already has a *_backup.bak"
                )
            # SEQ_edited → mask the edited render; bare SEQ → the raw itself.
            stem, source = resolve_seq_mask_source(base_dir, seq_raw, want_edited)
            mode = "seq"
        else:
            stem, prompt = parse_mask_prompt(text)
            source = resolve_source(base_dir, stem)
        # Preflight before allocating a mask number. The key stays local and is
        # never printed or passed through MCP JSON.
        read_runware_key(base_dir=base_dir, script_dir=Path(__file__).resolve().parent)
        max_masks = DEFAULT_HUMAN_LIMIT if ns.human else DEFAULT_MCP_LIMIT
        job = allocate_job(base_dir, stem, prompt, source, ns.model, max_masks)
        # Mirror this submission into edit.db, if present. Failure is silent;
        # we never want the DB to block the live render.
        record_mask_to_db(
            stem=stem, mask_index=int(job["index"]),
            source=Path(job["source"]),
            prompt_text=prompt,
            prompt_file=Path(job["prompt_file"]),
            model=ns.model,
            output=Path(job["output"]),
            mode=mode,
            base_dir=base_dir,
            script_dir=Path(__file__).resolve().parent,
        )
    except Exception as e:
        print(json.dumps({"status": "error", "error": str(e)}), file=sys.stderr)
        return 2
    print(f"Basename: {stem}")
    print(f"Source:   {source}")
    print(f"Output:   {Path(job['output']).name}  (mask #{job['index']})")
    print(f"Model:    {ns.model}")
    if ns.human:
        print(f"Human mode: max {DEFAULT_HUMAN_LIMIT} masks for this basename")

    try:
        meta = run_mask_job(
            base_dir, stem, int(job["index"]), source, Path(job["output"]),
            prompt, ns.model, ns.api_url,
        )
        received = collect_unreported_completed(base_dir, stem, mark_reported=True)
        # Strip model, cost, seed from final response as requested
        clean_meta = {k: v for k, v in meta.items() if k not in ("model", "cost", "seed")}
        fallback_msg = None
        if "edit" in stem.lower() or stem.lower().endswith(("_edit", "_edited", "edit", "edited")):
            # Check if we actually used an edited file or fell back
            if "edits/output" not in str(source).replace("\\", "/"):
                fallback_msg = "Photo editing has not finished, falling back to preview."

        resp = {
            "status": "ok",
            "message": f"mask {job['index']} received",
            "file": stem,
            "mask": int(job["index"]),
            "output": job["output"],
            "meta": clean_meta,
            "received": [{"mask": int(r["index"]), "output": r.get("output")} for r in received],
        }
        if fallback_msg:
            resp["note"] = fallback_msg
        print(json.dumps(resp, indent=2))
        return 0
    except Exception as e:
        mark_job(base_dir, stem, int(job["index"]), "error", error=str(e), output=job["output"])
        print(json.dumps({"status": "error", "error": str(e), "mask": int(job["index"])}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
