# Batonpass / Rifinire — Architecture & Modification Map

> **Purpose of this document.** This is an action-oriented map for an AI (or
> engineer) who has to *modify* this codebase. It tells you **what each file
> does, which function owns which behaviour, and exactly where to go when you
> want to change X**. Read the "If you want to change…" tables — they are the
> fast path. Line numbers refer to the original `.py`/`.txt` sources and are
> approximate anchors; always re-grep the function name before editing.

---

## 0. TL;DR mental model

There are **two cooperating pipelines** that share a folder layout, a `raws/`
SEQ convention, and one helper module:

| Pipeline | Job | Entry (MCP) | Entry (CLI) | Detached UI worker | Engine |
|----------|-----|-------------|-------------|--------------------|--------|
| **Batonpass** (photo edit) | Turn a RAW into an edited PNG/JPEG from a natural-language prompt | `photo_server.py` → `process_photo` | `photoedit.py` `main()` | `batonpass_runner.py` | RawTherapee-CLI → ImageMagick |
| **Rifinire** (mask gen) | Generate an AI mask PNG for a select/edited image | `mask_server.py` → `mask()` | `mask_builder.py` `main()` | `mask_runner.py` | Runware FLUX.2 [klein] HTTP API |

Both follow the same **"command_landed" pattern**:

```
AI/MCP client → server parses + validates (in-process, fast, pure-python)
              → server spawns a DETACHED Tkinter progress window (subprocess)
              → server returns JSON immediately ("ok"/"command_landed")
              → detached window runs the slow engine + shows live progress
```

The detached split exists to avoid a **Windows stdio pipe-inheritance deadlock**
when the server is itself an MCP stdio server. Do not "simplify" it back into a
blocking subprocess.run() — that is the bug it was built to avoid (see
`photo_server.py` module docstring, "Why in-process?").

```
                         ┌───────────────────────── shared ─────────────────────────┐
photoedit.py  ◄──import──┤  (no shared module; photo side is self-contained)         │
   ▲                     └───────────────────────────────────────────────────────────┘
   │import (module, in-process)
photo_server.py ──spawn──► batonpass_runner.py ──import──► photoedit.py (re-uses helpers)
   ▲                                                          │
   │ (SSE launch)                                             │ uses mask_common.seq_target_raw for SEQ (shared pin)
photo_remotemcp.py                                            ▼
                                                        mask_common.py  ◄──import── mask_server.py
                                                              ▲                      mask_builder.py
                                                              │                      mask_runner.py
                                                              └── edit.db (optional, mask side only)
```

---

## 1. File-by-file responsibility

### Photo-edit (Batonpass) side

| File | Role | Key symbols | Modify when… |
|------|------|-------------|--------------|
| **`photoedit.py`** (~2280 lines) | **The brain.** Pure-python core: parse prompt → recipe → PP3/XMP, and (in CLI) actually render. Imported as a module by the server and the runner. | `parse_edit_text`, `compile_params_to_recipe`, `write_pp3`, `write_xmp`, `render`, `process_one`, `CONTROL_DOC`, `RT_BASE_PP3` | You touch parsing, parameter math, PP3/XMP output, or RawTherapee/ImageMagick command construction. **This is where ~90% of edit-behaviour changes live.** |
| **`photo_server.py`** (~760 lines) | MCP stdio/SSE server. Imports `photoedit`, runs a dry-run in-process, then spawns the renderer. Owns prompt-level flag parsing (`wb`, `histogram`, `overwrite`, `8bit`, `SEQ`). | `process_photo` (MCP tool), `_run_dry_run_inprocess`, `_spawn_runner`, `_build_token_middleware`, `main` | You change MCP-facing JSON, flag handling, the skip-if-exists logic, SSE/token auth, or what args get passed to the runner. |
| **`batonpass_runner.py`** (~880 lines) | Detached Tkinter window. Re-imports `photoedit` for helpers, runs RT-CLI → ImageMagick, writes the XMP, draws gold/black glow UI. | `_render_worker`, `_build_orton_args`, `_tone_args_from_args`, `BatonpassWindow`, `_headless_run`, `main` | You change the actual render steps, the live progress UI, the Orton/softglow IM math used at render time, or 8-bit handling. |
| **`photo_remotemcp.py`** (~400 lines) | Launcher: starts `photo_server.py --sse`, starts ngrok, discovers the public URL, prints ChatGPT connection details. | `find_ngrok`, `find_server`, `discover_ngrok_url`, `print_banner`, `main` | You change remote exposure, ngrok flags, token plumbing, or the printed setup banner. |

### Mask-gen (Rifinire) side

| File | Role | Key symbols | Modify when… |
|------|------|-------------|--------------|
| **`mask_common.py`** (~680 lines) | **Shared helper lib** for the whole mask pipeline (+ SEQ for photo side). State machine, locking, key loading, source resolution, image sizing, edit.db mirroring, SEQ resolver. | `allocate_job`, `mark_job`, `collect_unreported_completed`, `collect_outstanding`, `state_lock`, `resolve_source`, `read_runware_key`, `runware_dimensions_for_source`, `next_seq_raw`, `seq_target_raw` (shared SEQ pin), `_atomic_replace`, `record_mask_to_db`, `EngineeredRaceCondition` | You change mask numbering/limits, job state, file locking, where masks/sources/keys live, SEQ selection, or the edit.db schema. |
| **`mask_server.py`** (~195 lines) | Local-only detached MCP server for masks. One paid Runware job per call, capped per stem. | `mask` (MCP tool), `spawn_runner`, `_response`, `main` | You change the mask MCP tool contract, submission cap surfacing, or how the runner is spawned. |
| **`mask_runner.py`** (~770 lines) | Detached Tkinter window ("Rifinire"). Calls Runware HTTP, downloads PNG, verifies, marks job complete. Rainbow-glow UI. | `_mask_worker`, `post_json`, `extract_result`, `download_result`, `_resilient_read_image_size`, `run_mask_job`, `RifinireWindow`, `_headless_run`, `main` | You change the Runware request payload/model params, download/verify logic, retry behaviour, or the mask progress UI. |
| **`mask_builder.py`** (~120 lines) | Human CLI. Synchronous; same core as MCP but runs `run_mask_job` in-process and writes to edit.db. Higher limit with `--human`. | `main` | You change the human CLI behaviour, the higher human limit, or DB recording on the CLI path. |

---

## 2. The two data flows, step by step

### 2A. Photo edit (`process_photo`)

`photo_server.py:process_photo()` is the spine. Order of operations:

1. **Hot-reload** `photoedit` (`importlib.reload`) so edits to `photoedit.py`
   take effect without restarting the server. *(line ~399)*
2. **Flag scan** on the raw prompt via regex: `wb`, `histogram`, `overwrite`,
   `8bit`. Flags are detected, set, then **stripped** from the prompt before
   parsing. *(lines ~417–460)*
3. **SEQ rewrite**: if first token is `SEQ`, call
   `mask_common.seq_target_raw(advance=True)` (advances + pins) and rewrite
   prompt to `"<stem> <rest>"`.
   *(lines ~470–490)*
4. `photoedit.parse_edit_text` + `photoedit.resolve_raw` to validate. *(~492)*
5. **Skip path**: if `{stem}_edited.png` **and** the preview JPEG already exist
   and `overwrite` is off → return summary without rendering. *(~505)*
6. **Dry-run in-process** (`_run_dry_run_inprocess`): parse → resolve RAW →
   resolve preview → `verify_baseline` → compile recipe → `write_pp3` →
   `write_xmp` → validate PP3 sections. Returns the compiled recipe. *(~146)*
7. **Spawn** `batonpass_runner.py` detached with compiled IM controls as CLI
   args (`_spawn_runner`, ~314). Returns `{"status":"ok", ...}` immediately.
8. The detached **`_render_worker`** in `batonpass_runner.py` then does the real
   work: verify → write XMP → `rawtherapee-cli` (RAW→TIFF) → ImageMagick
   (TIFF→PNG64 + Orton) → ImageMagick (PNG→JPEG preview) → delete intermediate.

> **Important duplication:** ImageMagick / Orton command building exists in
> **two** places: `photoedit.py` (`_orton_args`, `_tone_args`,
> `build_im_command`) used by the CLI `render()`, **and**
> `batonpass_runner.py` (`_build_orton_args`, `_tone_args_from_args`,
> `_orton_args_from_args`) used by the detached render. The runner is given the
> *compiled* values by the server, but it still keeps a prompt-parsing fallback
> (`_parse_orton_from_prompt`) for older servers. **If you change glow/tone math,
> change it in both, or you'll get different output from CLI vs MCP.**

### 2B. Mask generation (`mask`)

`mask_server.py:mask()` flow:

1. Parse prompt. If first token is `SEQ`/`SEQ_edited` → `seq_target_raw(advance=False)` (follows the editor's pin) selects source and
   `mode="seq"`; else `parse_mask_prompt` (`<stem> <instructions>`) +
   `resolve_source`. *(lines ~135–160)*
2. **Preflight** `read_runware_key` (never logged/returned). *(~163)*
3. `allocate_job` reserves the next mask number under the per-stem cap
   (`DEFAULT_MCP_LIMIT=6`), writes the prompt file, records job state. *(~165)*
4. `spawn_runner` launches `mask_runner.py` detached. *(~48)*
5. `_response` reports newly-completed and still-outstanding masks. Returns JSON.
6. Detached **`_mask_worker`** (`mask_runner.py`): mark running → read key +
   source dims (`_resilient_read_image_size`) → compute Runware dims
   (`runware_dimensions_for_source`) → encode source to data URI → POST
   `imageInference` task → download PNG → verify PNG → `mark_job(...,"complete")`.

---

## 3. "If you want to change X, go here" — the fast index

### Prompt / natural-language parsing
| Change | Location |
|--------|----------|
| Add/rename an editable control or its **aliases** | `photoedit.py` `CONTROL_DOC` (~272). HSL channels are generated in the loop below it. |
| Add a **style phrase** ("gothic", "pastel", …) that injects multiple params | `photoedit.py` `STYLE_PHRASES` (~258) |
| Change color/channel word mapping for `"blue sat +20"` style | `photoedit.py` `COLOR_WORDS`, `CHANNEL_WORDS`, `FUZZY_COLORS`, `FUZZY_CHANNELS` (~272–300) |
| Words that **flip sign** (`cool`, `darken`, `drop`) | `photoedit.py` `DIRECTION_NEGATIVE_ALIASES` (~304) |
| How a token like `ev0.5`, `warmth=30`, `7700K` is tokenized | `photoedit.py` `parse_edit_text` (~979); helpers `try_expand_token`, `alias_to_canonical`, `canonical_by_word`, `parse_value`, `resolve_fuzzy_hsl` |
| Vague directional defaults ("up"→+10, "down"→−10) | inside `parse_edit_text`, the look-ahead block (~1060) |
| Disabled keyword notes (film/lut/preset noted-but-ignored) | `parse_edit_text` "Disabled keywords" loop (~1004) |

### Parameter compilation (the "secret sauce" that adjusts what the user asked)
| Change | Location |
|--------|----------|
| Hidden exposure lift based on image brightness / high-key / low-key | `photoedit.py` `compile_exposure` (~1126). Cap is **+0.60 EV**, output clamped `[-1.25, 2.40]`. |
| Auto highlight/white protection for fragile scenes / high EV | `compile_highlights` (~1164) |
| Auto shadow lift triggers | `compile_shadows` (~1179) |
| Blacks crush rules | `compile_blacks` (~1189) |
| **White balance / tint** translation (Kelvin, green/magenta) and the NEF/NRW & DNG "preserve Camera WB" safety rules | `compile_warmth` (~1198). Nikon base green `1.34`, scaling constants live here. |
| Saturation→vibrance routing (sat split 70/30 unless "global saturation") | `compile_params_to_recipe` (~1330) |
| The full recipe default skeleton | `empty_recipe` (~1275) |
| Luma class thresholds (dark<0.18, dim<0.32, bright>0.62) | `classify_luma` (~1119) and mirrored in `verify_baseline` |

### RawTherapee output (PP3)
| Change | Location |
|--------|----------|
| The PP3 file template / sections / defaults | `photoedit.py` `RT_BASE_PP3` (~69) |
| Mapping recipe → PP3 values (compr, vibrance pastels, curves, CbDL, split-toning, lab) | `write_pp3` (~1398) |
| Tone curve shape | `rt_curve_from_recipe` (~1369) |
| Per-color HSV equalizer curves | `hsv_curve_for_channel` (~1381) |
| HistogramMatching on/off per format (ARW/NEF/NRW true) | top of `write_pp3` (~1404) |
| The required PP3 sections the server/runner validate against | `photo_server.py` `_run_dry_run_inprocess` and `batonpass_runner.py` `_render_worker` both check `[Version] [Exposure] [White Balance] [ColorToning]` |

### ImageMagick / Orton glow / tone (render-time)
| Change | Location |
|--------|----------|
| Orton/softglow IM args (CLI path) | `photoedit.py` `_orton_args` (~1793) |
| Orton/softglow IM args (detached render path, with downscale-for-speed) | `batonpass_runner.py` `_build_orton_args` (~447) + `_orton_args_from_args` (~415) |
| Gamma / sigmoidal-contrast IM args | `photoedit.py` `_tone_args` (~1817); runner `_tone_args_from_args` (~403) |
| Final PNG depth (PNG64 vs PNG24) and preview JPEG build | `photoedit.py` `build_im_command`/`build_im_preview_command` (~1828); runner `_render_worker` (~290) |
| `--softglow-scale` perf knob (0.5 fast, 1.0 full) | runner `_build_orton_args`; server passes `BATONPASS_SOFTGLOW_SCALE` |

### XMP sidecar (Adobe Camera Raw backup)
| Change | Location |
|--------|----------|
| Whole XMP writer (live `.xmp` + `_backup.bak`, DNG embed via exiftool) | `photoedit.py` `write_xmp` (~1609) |
| Which recipe keys map to which `crs:` attributes | `_XMP_DIRECT_MAP`, `_HSL_COLORS`, `_HSL_CHANNELS` (~1579) |
| Scaling between RT units and ACR units (blacks ×1.667, sharpen ÷2, tint ×1.5) | inside `write_xmp` |
| Template discovery (needs a `*.xmp` beside `photoedit.py`, else skipped) | `_find_xmp_template` (~1504) |
| XMP string mutation / clamp comments | `_set_xmp_attr`, `_set_xmp_clamped`, `_insert_xmp_comments` (~1525) |
| **Note:** the `_backup.bak` written here is the same `{stem}_backup.bak` SEQ uses as its "already processed" marker (`next_seq_raw`). Changing the bak naming breaks SEQ. |

### File resolution & I/O
| Change | Location |
|--------|----------|
| How a RAW is found from a token/number | `photoedit.py` `resolve_raw` (~514), `discover_raws`, `normalize_stem`, `extract_number`, `prefer_nef_then_shortest` |
| How the select/ preview JPEG is matched | `photoedit.py` `resolve_preview` (~534) |
| Mask source resolution incl. **edit mode** (`*_edited` → `edits/output/` then fallback to `select/`) | `mask_common.py` `resolve_source` (~156) |
| Recognized RAW / image extensions | `photoedit.py` `RAW_EXTS`, `PREVIEW_EXTS` (~52); `mask_common.py` `IMAGE_EXTS`, `RAW_EXTS_SEQ` (~17) |
| External tool discovery (rawtherapee-cli, magick, convert, exiftool) incl. Windows quirks | `photoedit.py` `which_any` (~334). Runner has its own slim `_which` (~86) that defers to `photoedit.which_any`. |

### EXIF / White-balance extraction
| Change | Location |
|--------|----------|
| Per-format WB extraction (ARW WB_RGGBLevels, NEF/NRW WB_RBLevels, DNG AsShotNeutral/ColorMatrix) | `photoedit.py` `detect_file_type_and_extract_wb` (~608) |
| CCT estimate from R/B multipliers | `estimate_cct_from_rb` (~596) |
| Shot temperature pull | `extract_shot_temperature` (~574) |
| Embedded preview extraction from RAW | `extract_preview_from_raw` (~555) |

### Verification / safety gates
| Change | Location |
|--------|----------|
| Select-JPEG sanity (black/blown), luma class, RGB cast | `photoedit.py` `verify_baseline` (~822) |
| Post-render TIFF sanity | `verify_intermediate` (~893) |
| Black/blown thresholds | `VERIFY_MIN_MEAN_NORM=0.04`, `VERIFY_MAX_MEAN_NORM=0.97` (~64) |
| ImageMagick `identify` stats parsing | `identify_stats` (~761), `norm_mean` (~789) |

### Mask job state machine, limits, numbering
| Change | Location |
|--------|----------|
| Reserve next mask number, write prompt file, create job record | `mask_common.py` `allocate_job` (~304) |
| Per-stem caps | `DEFAULT_MCP_LIMIT=6`, `DEFAULT_HUMAN_LIMIT=12` (~54). Chosen in `mask_builder` via `--human`; MCP always uses MCP limit. |
| Transition a job (running/complete/error/reported) | `mark_job` (~359) |
| Report newly-finished / still-outstanding masks to caller | `collect_unreported_completed` (~372), `collect_outstanding` (~394) |
| State file location & format | `state_path` → `masks/_mask_jobs.json`; `load_state`/`save_state` (~238) |
| **Windows-safe atomic write** (retries the temp→final rename) | `mask_common.py` `_atomic_replace` (used by `save_state`). Retries `os.replace` on `[WinError 5/32]` (AV / Search indexer / OneDrive holding a transient handle on the destination), then falls back to a non-atomic copy. Tune attempts/backoff there. |
| Cross-process locking (used everywhere state is mutated) | `state_lock` (~255), 10s timeout, 60s stale-lock recovery |
| Output/prompt/log path layout for masks | `mask_output_path`, `prompt_file_path`, `log_file_path` (~222) |

### Runware API call (mask engine)
| Change | Location |
|--------|----------|
| The actual HTTP task payload (model, steps=4, CFGScale=4, acceleration, dims, negative prompt) | `mask_runner.py` `_mask_worker` `task = {...}` (~260) |
| Negative prompt text | `mask_runner.py` `NEGATIVE_PROMPT` (~112) |
| Model id / API URL defaults | `mask_common.py` `DEFAULT_MODEL="runware:400@4"`, `DEFAULT_API_URL` (~52) |
| HTTP POST + error handling | `post_json` (~179) |
| Result parsing / download (imageURL / dataURI / base64) | `extract_result` (~198), `download_result` (~212) |
| Request dimension rules (multiple of 16, clamp 128–1280/2048) | `mask_common.py` `runware_dimensions_for_source` (~446) |
| API timeout | env `MASK_API_TIMEOUT` (default 600s) read in `_mask_worker` |

### SEQ mode (shared "process the next unprocessed raw" convention)
| Change | Location |
|--------|----------|
| The low-level resolver (natural sort, pick first raw with no `{stem}_backup.bak`) | `mask_common.py` `next_seq_raw` (~542), `raws_dir` (~531), `is_seq_token` (~566) |
| **The pin resolver both pipelines call** (edit advances+pins, mask follows) | `mask_common.py` `seq_target_raw(advance=...)`, `read_seq_pin`, `write_seq_pin`, `seq_pin_path` |
| Photo side SEQ handling | `photo_server.py` `process_photo` SEQ block; `photoedit.py` `main` SEQ block (~2230) — both call `seq_target_raw(advance=True)` |
| Mask side SEQ handling | `mask_server.py` `mask` and `mask_builder.py` `main` — both call `seq_target_raw(advance=False)` |
| The `_backup.bak` marker is produced by `write_xmp` (photo) — SEQ depends on this side effect. |

> **SHARED SEQ PIN — edit and mask must hit the same frame.** The editor
> writes `{stem}_backup.bak`, and `next_seq_raw` *skips* any raw with a `.bak`.
> If the mask side also called `next_seq_raw` it would jump to the **next**
> frame and mask the wrong image. Fixed with a single shared pointer file
> `./raws/.seq_pin` (one per `raws_dir()`, reached identically by both
> pipelines):
> - **Editors** (`photoedit`, `photo_server`) call `seq_target_raw(advance=True)`:
>   pick the next un-backed-up raw, **pin it**, edit it.
> - **Maskers** (`mask_server`, `mask_builder`) call `seq_target_raw(advance=False)`:
>   **follow the pin** (same frame, despite its `.bak`). No pin yet ⇒ fall back
>   to `next_seq_raw` and pin, so they still converge.
>
> So `SEQ edit → DSC_0039`, then `SEQ_edited mask → DSC_0039`; next
> `SEQ edit → DSC_0040`, `SEQ_edited mask → DSC_0040`. Re-masking the same
> frame stays put. **If you change `next_seq_raw`, `raws_dir`, or the `.bak`
> naming, re-check the pin still resolves to one shared file.**

### Detached UI windows (Tkinter)
| Change | Location |
|--------|----------|
| Photo render window (gold/black glow, 5 steps) | `batonpass_runner.py` `BatonpassWindow` (~497), steps in `STEPS` (~70), colors `C_*` (~50) |
| Mask window (rainbow palette, 6 steps, "mask N of M") | `mask_runner.py` `RifinireWindow` (~543), `STEPS` (~98), `STEP_PALETTE` (~80) |
| Glow text rendering trick (stacked offset draws) | `_glow_text` in both runners |
| Headless fallback (no Tk) | `_headless_run` in both runners; auto-used if `tkinter` import fails |
| Progress step→percent mapping | `_set_step`/`_STEP_IDX` in both windows |

### MCP server plumbing / transport
| Change | Location |
|--------|----------|
| Photo MCP tool signature & returned JSON | `photo_server.py` `process_photo` (~395) |
| stdio vs SSE, host/port/token CLI | `photo_server.py` `main` (~704) |
| SSE token auth middleware (guards only `GET /sse`) | `_build_token_middleware` (~657) |
| uvx/site-packages compatibility shim | `_add_compat_site_packages` (~65) |
| Mask MCP tool signature & returned JSON | `mask_server.py` `mask` (~128) |
| Remote tunnel launch (ngrok) | `photo_remotemcp.py` `main` (~284) |

### Configuration (environment variables)
| Var | Used by | Effect |
|-----|---------|--------|
| `BATONPASS_RAW_DIR` / `BATONPASS_PREVIEW_DIR` / `BATONPASS_OUT_DIR` | `photo_server.py` | Override raws/select/edits dirs |
| `PHOTOEDIT_RAW_DIR` / `PHOTOEDIT_PREVIEW_DIR` / `PHOTOEDIT_OUT_DIR` / `PHOTOEDIT_XMP_DIR` | `photoedit.py` | Same, for direct CLI use |
| `BATONPASS_SOFTGLOW_SCALE` | `photo_server.py` → runner | Orton blur resolution (perf) |
| `BATONPASS_EXIF_TIMEOUT` | `photoedit.py` | exiftool subprocess timeout |
| `RUNWARE_API_KEY` / `RUNWARE_API_TOKEN` | `mask_common.read_runware_key` | Paid key (else `runware.key` file) |
| `RUNWARE_MODEL` / `RUNWARE_API_URL` | mask side | Model / endpoint |
| `MASK_MAX_MCP` (6) / `MASK_MAX_HUMAN` (12) | mask side | Per-stem caps |
| `MASK_API_TIMEOUT` (600) | `mask_runner.py` | Runware HTTP timeout |
| `MASK_BASE_DIR` | `mask_common.base_dir_from` | Working folder |
| `EDIT_DB_PATH` | `mask_common.find_edit_db` | Explicit edit.db location |
| `MASK_RACE_PROBABILITY` (0.001) / `MASK_RACE_DISABLE` | `mask_common` | The engineered race injection (see §5) |

---

## 4. Canonical folder layout (relative to the script dir / base dir)

```
<base>/
├── raws/                      # source RAW files (+ {stem}_backup.bak markers for SEQ)
│   └── DSC04278.nef, DSC04278_backup.bak ...
├── select/                    # preview JPEGs the model was shown (baseline truth)
├── edits/                     # photo output root (BATONPASS_OUT_DIR)
│   ├── recipes/  {stem}.pp3
│   ├── intermediate/ {stem}.tif   (deleted unless --KI)
│   ├── output/   {stem}_edited.jpg   (preview)
│   ├── {stem}_edited.png             (final PNG64/PNG24)
│   └── runner.log
├── masks/                     # mask output root
│   ├── {stem}_maskN.png
│   ├── prompts/ {stem}_maskN.txt
│   ├── logs/    {stem}_maskN.log
│   └── _mask_jobs.json        (+ .lock during writes)
├── runware.key                # paid key (gitignore!)
├── template.xmp               # optional ACR template; absent ⇒ XMP step skipped
└── edit.db                    # optional sqlite; mask submissions mirrored here
```

**Edit-mask handoff:** a mask prompt whose stem ends in `_edited`/`_edit`
makes `resolve_source` look in `edits/output/` first, then fall back to
`select/` with the clean stem. That is how "mask the photo I just edited" works.
If the edited file isn't there yet, `mask_builder` adds a
"Photo editing has not finished, falling back to preview." note.

---

## 5. Non-obvious behaviours / gotchas (read before editing)

1. **Two ImageMagick code paths** (see §2A note). Keep `photoedit._orton_args`
   and `batonpass_runner._build_orton_args` in sync.

2. **`process_photo` hot-reloads `photoedit`** every call. Good for live edits,
   but it means module-level state in `photoedit.py` is reset each call — don't
   add caches there expecting persistence across MCP calls.

3. **Engineered race condition** (`mask_common.EngineeredRaceCondition`,
   `_maybe_engineered_race`, ~1/1000): an *intentional* synthetic transient
   raised inside `read_image_size` to keep `mask_runner._resilient_read_image_size`'s
   retry path warm. It prints *"mask race conditions are working too well!
   retrying in 500ms"*. To disable in tests set `MASK_RACE_DISABLE=1`. Don't
   "fix" it as a bug.

4. **Secrets discipline:** `read_runware_key` is preflighted by servers but the
   key is **never** put in JSON/logs; the detached runner re-reads it from disk.
   Keep it that way. SSE token is masked in logs via `_mask_secret`.

5. **Detached process flags matter:** servers spawn runners with
   `stdin=DEVNULL`, `close_fds=True`, and on Windows
   `DETACHED_PROCESS|CREATE_NEW_PROCESS_GROUP` (POSIX: `start_new_session`).
   This is what prevents the MCP stdio deadlock and lets the window outlive the
   server. Don't change without understanding `photo_server.py` "Why in-process?".

6. **WB safety overrides can silently ignore the user.** `compile_warmth`
   returns Camera WB (ignoring requested temp/tint) for NEF/NRW and for DNGs
   without a ColorMatrix, appending a `warnings` entry. If a user complains
   "my warmth did nothing," this is why — look here first.

7. **Mask numbering reuses error slots AND stale in-flight slots.**
   `allocate_job` reuses a mask index whose job errored with no output, **and**
   (since 2026-06-01) any `submitted`/`running` slot older than `MASK_SLOT_TTL`
   (default 900 s) with no PNG on disk — these are assumed dead detached runners.
   Finished masks (`complete`/`reported` or a PNG on disk) and *fresh* in-flight
   jobs within TTL are still permanently reserved (protects money + work). This
   is what prevents a failed burst of N submissions from permanently bricking a
   stem with "limit reached: N submitted". See `_job_is_stale`.

7b. **SEQ has an `SEQ_edited` alias (mask side only).** `parse_seq_token`
   returns `(is_seq, want_edited)`. `SEQ_edited`/`SEQ_edit` → mask the edited
   render of the next sequential frame (`resolve_seq_mask_source` keys the job
   under `{stem}_edited` and uses edit-mode source resolution, falling back to
   the select preview). Bare `SEQ` still masks the raw. The **photo** pipeline
   only recognises bare `SEQ` — do not assume symmetry (see FIXES §5 audit).

8. **`render()` in `photoedit.py` is only used by the CLI path.** The MCP path
   never calls it — it spawns `batonpass_runner._render_worker` instead. If you
   "fix rendering" in `render()` only, the MCP server won't change.

9. **`run_mask_job` (sync CLI) funnels through the same `_mask_worker`** as the
   GUI by faking an argparse Namespace and draining the queue. So the Runware
   payload is defined once. Good — keep that single source of truth.

10. **Line endings:** `write_pp3` deliberately writes `\r\n`. RawTherapee PP3
    parsing expects it; don't normalize to `\n`.

11. **edit.db is mask-side only and best-effort.** `record_mask_to_db` swallows
    all errors so the DB never blocks a render. `photoedit` deliberately does
    not write to it.

12. **State writes are Windows-hardened.** `save_state` writes a `.tmp` then
    calls `_atomic_replace`, which **retries** the `os.replace` on
    `[WinError 5]/[WinError 32]`. Those come from another process (Defender
    real-time scan, Windows Search indexer, OneDrive/Dropbox sync) momentarily
    holding a handle on `masks/_mask_jobs.json`. `state_lock` can't prevent this
    (it only coordinates *our* processes), so the retry is the fix. Don't revert
    `save_state` to a bare `tmp.replace(path)`.

13. **SEQ uses a shared pin, not bare `next_seq_raw`, across the two pipelines.**
    See the SEQ-mode box above. Editors advance+pin; maskers follow. Calling
    `next_seq_raw` directly from a masker reintroduces the off-by-one frame drift.

---

## 6. Common change recipes (worked examples)

- **"Add a new editable control `bloom`."**
  1. Add entry to `CONTROL_DOC` in `photoedit.py` with `kind`, `range`,
     `aliases`. 2. Add it to `empty_recipe`. 3. Decide engine: if RT → wire into
     `write_pp3` + `RT_BASE_PP3`; if IM → add to `_tone_args`/`_orton_args`
     **and** the runner's `_*_from_args`, and pass it through
     `photo_server._spawn_runner`. 4. Optionally map to a `crs:` attr in
     `write_xmp`. 5. Surface it in `_colour_summary` so it shows in JSON.

- **"Change the Runware model or sampling steps."**
  Edit `DEFAULT_MODEL` in `mask_common.py` (or set `RUNWARE_MODEL`) and the
  `task` dict in `mask_runner._mask_worker`.

- **"Raise the mask cap to 10 for MCP."**
  Set `MASK_MAX_MCP=10` env, or change `DEFAULT_MCP_LIMIT` in `mask_common.py`.
  Both the server's surfaced `limit` and `allocate_job` read it.

- **"Make exposure less aggressive automatically."**
  `compile_exposure` in `photoedit.py` — adjust the `+0.60` cap / boundaries
  or the final `clamp(..., -1.25, 2.40)`.

- **"Stop ignoring warmth on DNGs."**
  `compile_warmth` in `photoedit.py` — the `has_color_matrix` guard (~1265).

- **"Change MCP JSON returned to ChatGPT."**
  Photo: `photo_server.process_photo` response builders (`res = {...}`, both the
  skip path ~520 and the normal path ~600) and `photoedit.build_response`.
  Mask: `mask_server._response`.

---

## 7. Quick symbol locator (grep targets)

```
parse_edit_text / CONTROL_DOC / STYLE_PHRASES        → photoedit.py   (parsing)
compile_*  (exposure/highlights/shadows/blacks/warmth)→ photoedit.py   (param math)
compile_params_to_recipe / empty_recipe              → photoedit.py   (recipe assembly)
write_pp3 / RT_BASE_PP3 / rt_curve_from_recipe       → photoedit.py   (RawTherapee)
write_xmp / _XMP_DIRECT_MAP / _find_xmp_template     → photoedit.py   (ACR sidecar)
_orton_args / _tone_args / build_im_command          → photoedit.py   (ImageMagick, CLI)
render / process_one / main                          → photoedit.py   (CLI render)
process_photo / _run_dry_run_inprocess / _spawn_runner→ photo_server.py
_render_worker / _build_orton_args / BatonpassWindow → batonpass_runner.py
allocate_job / mark_job / state_lock / resolve_source→ mask_common.py
next_seq_raw / runware_dimensions_for_source         → mask_common.py
mask / spawn_runner / _response                      → mask_server.py
_mask_worker / post_json / RifinireWindow            → mask_runner.py
discover_ngrok_url / print_banner                    → photo_remotemcp.py
```
