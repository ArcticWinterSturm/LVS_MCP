#!/usr/bin/env python3
"""Shared helpers for the Batonpass detached mask MCP."""
from __future__ import annotations

import base64
import contextlib
import datetime as _dt
import json
import mimetypes
import os
import random
import re
# import shlex  # replaced with split for robustness
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}
RAW_EXTS_SEQ = {".raw", ".nef", ".arw", ".dng", ".cr2", ".cr3", ".raf", ".nrw"}

# ─────────────────────────────────────────────────────────────────────────────
# Engineered race conditions
#
# Several places in the mask pipeline can race against the live filesystem
# (preview JPEG still being written by another stage, lock files being
# released, etc.). The runner already retries those cases, but the race
# windows are too small to exercise in CI. To keep that retry path warm we
# intentionally raise an EngineeredRaceCondition once in a thousand reads;
# the runner catches it, prints "mask race conditions are working too well!
# retrying in 500ms" and retries. End-users effectively never see this; the
# runner does.
# ─────────────────────────────────────────────────────────────────────────────

class EngineeredRaceCondition(RuntimeError):
    """Synthetic transient error used to keep the retry path exercised."""

RACE_PROBABILITY = float(os.environ.get("MASK_RACE_PROBABILITY", "0.001"))
_RACE_DISABLE = os.environ.get("MASK_RACE_DISABLE", "").strip() not in ("", "0", "false", "False")
_race_rng = random.Random()


def _maybe_engineered_race(label: str) -> None:
    """Possibly raise EngineeredRaceCondition. 1‑in‑1000 by default."""
    if _RACE_DISABLE:
        return
    if RACE_PROBABILITY <= 0:
        return
    if _race_rng.random() < RACE_PROBABILITY:
        raise EngineeredRaceCondition(
            f"engineered race: {label} hit a stale handle window"
        )

DEFAULT_MODEL = os.environ.get("RUNWARE_MODEL", "runware:400@4")  # FLUX.2 [klein] 4B AIR ID
DEFAULT_API_URL = os.environ.get("RUNWARE_API_URL", "https://api.runware.ai/v1")
DEFAULT_MCP_LIMIT = int(os.environ.get("MASK_MAX_MCP", "6"))
DEFAULT_HUMAN_LIMIT = int(os.environ.get("MASK_MAX_HUMAN", "12"))

# A reserved mask slot ("submitted"/"running" with no PNG on disk) is only
# binding for this many seconds. After that the runner is assumed dead (spawn
# failed, crashed, machine slept) and the slot becomes reclaimable so a fresh
# request can reuse the number instead of permanently bricking the stem.
# Generous default: Runware jobs are short, but a slow CDN download + verify
# can take a while. Override with MASK_SLOT_TTL.
DEFAULT_SLOT_TTL = float(os.environ.get("MASK_SLOT_TTL", "900"))  # 15 min


def now() -> float:
    return time.time()


def iso(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts or now()))


def _parse_iso(ts: Optional[str]) -> Optional[float]:
    """Best-effort parse of an iso() timestamp back to epoch seconds.

    Returns None if the value is missing or unparseable, so callers can decide
    how to treat a job with no usable timestamp.
    """
    if not ts:
        return None
    try:
        return _dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except Exception:
        # Tolerate timestamps written without a tz offset.
        try:
            return _dt.datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").timestamp()
        except Exception:
            return None


def _job_is_stale(job: Dict[str, Any], ttl: float) -> bool:
    """A reserved (no-output) slot is stale once it has been pending past ttl.

    Only ever applies to in-flight jobs ('submitted'/'running') that have not
    produced their PNG. Completed/reported jobs and jobs with an output file are
    never stale. Jobs with no parseable timestamp are treated as stale (they
    predate this field or the file was hand-edited) so they can be reclaimed.
    """
    if ttl <= 0:
        return False
    if job.get("status") not in ("submitted", "running"):
        return False
    if Path(job.get("output", "")).exists():
        return False
    started = _parse_iso(job.get("started_at")) or _parse_iso(job.get("submitted_at"))
    if started is None:
        return True
    return (now() - started) > ttl


def normalize_stem(s: str) -> str:
    p = Path(s.strip())
    return p.stem if p.suffix else s.strip()


def clean_path(value: Any) -> Path:
    """Normalize client/config-supplied paths before validation."""
    return Path(os.path.normpath(str(value))).expanduser()


def parse_mask_prompt(text: str) -> Tuple[str, str]:
    """Prompt format: FIRST_TOKEN_IS_DSC remainder-is-mask-prompt."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("Empty prompt. Use: DSC04278 mask instructions...")
    parts = raw.split(None, 1)
    if len(parts) < 2:
        raise ValueError("Need basename plus prompt. Use: DSC04278 mask instructions...")
    return normalize_stem(parts[0]), parts[1].strip()


def base_dir_from(value: Optional[str] = None, default_dir: Optional[Path] = None) -> Path:
    """
    Resolve the working folder containing select/ and masks/.

    Important: default is the caller/script directory, not cwd. This makes:
        python /some/project/mask_builder.py "DSC123 prompt"
    resolve /some/project/select even when launched from /home/user.
    """
    if value:
        return clean_path(value).resolve()
    env = os.environ.get("MASK_BASE_DIR")
    if env:
        return clean_path(env).resolve()
    if default_dir is not None:
        return clean_path(default_dir).resolve()
    return Path(__file__).resolve().parent


def read_runware_key(base_dir: Optional[Path] = None, script_dir: Optional[Path] = None) -> str:
    """
    Load the paid Runware key without exposing it to MCP clients.

    Lookup order:
      1. RUNWARE_API_KEY / RUNWARE_API_TOKEN environment variable
      2. <base_dir>/runware.key
      3. <script_dir>/runware.key
      4. directory containing this helper / runware.key

    The file should contain only the key, or a simple line like:
        RUNWARE_API_KEY=...
    """
    env = os.environ.get("RUNWARE_API_KEY") or os.environ.get("RUNWARE_API_TOKEN")
    if env and env.strip():
        return env.strip()

    candidates: list[Path] = []
    for d in [base_dir, script_dir, Path(__file__).resolve().parent]:
        if d is not None:
            p = Path(d).expanduser().resolve() / "runware.key"
            if p not in candidates:
                candidates.append(p)

    for path in candidates:
        if not path.exists():
            continue
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    line = line.split("=", 1)[1].strip()
                line = line.strip().strip('"').strip("'")
                if line:
                    return line
        except Exception:
            continue
    raise RuntimeError("Runware key not found: create runware.key beside the mask Python files")


def masks_dir(base_dir: Path) -> Path:
    return base_dir / "masks"


def state_path(base_dir: Path) -> Path:
    return masks_dir(base_dir) / "_mask_jobs.json"


def resolve_source(base_dir: Path, stem: str) -> Path:
    """Resolve source image.

    Edit mode (stem ends with _edited / _edit / edited / edit):
      1. Look in (base_dir)/edits/output/ or (script_dir)/edits/output/ for a file matching the stem.
      2. If found → return it.
      3. If not found → fall back to select/ using the *clean* stem (without edit suffix).
    Normal stems behave exactly as before.
    """
    base_dir = clean_path(base_dir)
    target = normalize_stem(stem).lower()
    is_edit_mode = any(target.endswith(s) for s in ("_edit", "_edited", "edit", "edited"))

    # Clean stem for fallback and edited matching
    clean_target = target
    for suffix in ("_edited", "_edit", "edited", "edit"):
        if clean_target.endswith(suffix):
            clean_target = clean_target[: -len(suffix)]
            break

    # --- Edit mode: try edits/output first ---
    if is_edit_mode:
        edits_dir = base_dir / "edits" / "output"
        if not edits_dir.exists():
            script_dir = Path(__file__).resolve().parent
            edits_dir = script_dir / "edits" / "output"

        if edits_dir.exists():
            # Prioritize exact stem or clean stem match
            exact_edits = [
                p for p in edits_dir.rglob("*")
                if p.is_file() and p.suffix.lower() in IMAGE_EXTS
                and p.stem.lower() in (target, clean_target)
            ]
            if exact_edits:
                return sorted(exact_edits, key=lambda p: (len(p.name), str(p).lower()))[0].resolve()

            # Fall back to substring match
            contains_edits = [
                p for p in edits_dir.rglob("*")
                if p.is_file() and p.suffix.lower() in IMAGE_EXTS
                and (target in p.stem.lower() or clean_target in p.stem.lower())
            ]
            if contains_edits:
                return sorted(contains_edits, key=lambda p: (len(p.name), str(p).lower()))[0].resolve()

        # Fall through to select/ using the clean stem
        target = clean_target

    # --- Normal select/ lookup (or edit fallback) ---
    select = base_dir / "select"
    if not select.exists():
        raise FileNotFoundError(f"select directory not found: {select}")

    files = [p for p in select.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
    exact = [p for p in files if p.stem.lower() == target]
    if exact:
        return sorted(exact, key=lambda p: (len(p.name), str(p).lower()))[0].resolve()

    contains = [p for p in files if target in p.stem.lower()]
    if contains:
        return sorted(contains, key=lambda p: (len(p.name), str(p).lower()))[0].resolve()

    raise FileNotFoundError(f"Could not resolve {stem!r} under {select}")


def mask_output_path(base_dir: Path, stem: str, index: int) -> Path:
    return masks_dir(base_dir) / f"{normalize_stem(stem)}_mask{index}.png"


def prompt_file_path(base_dir: Path, stem: str, index: int) -> Path:
    d = masks_dir(base_dir) / "prompts"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{normalize_stem(stem)}_mask{index}.txt"


def log_file_path(base_dir: Path, stem: str, index: int) -> Path:
    d = masks_dir(base_dir) / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{normalize_stem(stem)}_mask{index}.log"


def load_state(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"version": 1, "files": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"version": 1, "files": {}}


def _atomic_replace(tmp: Path, dest: Path,
                    attempts: int = 8, base_delay: float = 0.05) -> None:
    """os.replace(tmp -> dest) with Windows-safe retry.

    On Windows the atomic rename (MoveFileEx REPLACE_EXISTING) raises
    PermissionError / "[WinError 5] Access is denied" if ANOTHER process is
    holding even a momentary handle on `dest`: antivirus real-time scanning,
    the Windows Search indexer, or OneDrive/Dropbox syncing the folder. This is
    exactly the intermittent "[WinError 5] ... _mask_jobs.json.tmp -> ...json"
    we saw. The contents are fine; the rename just needs to be retried once the
    other handle is released.

    We retry the replace a few times with exponential backoff. As a last
    resort we fall back to a non-atomic copy-over so the write still lands.
    """
    last_exc: Optional[Exception] = None
    for i in range(attempts):
        try:
            os.replace(str(tmp), str(dest))
            return
        except PermissionError as e:          # WinError 5 / 32 (sharing) live here
            last_exc = e
            time.sleep(base_delay * (2 ** i))
        except OSError as e:
            # WinError 32 (file in use) also surfaces as OSError on some builds.
            if getattr(e, "winerror", None) in (5, 32):
                last_exc = e
                time.sleep(base_delay * (2 ** i))
            else:
                raise
    # Last resort: non-atomic overwrite. Still better than losing the write.
    try:
        dest.write_bytes(tmp.read_bytes())
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return
    except Exception:
        pass
    raise last_exc if last_exc else OSError(f"could not replace {dest}")


def save_state(path: Path, state: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    _atomic_replace(tmp, path)


@contextlib.contextmanager
def state_lock(path: Path, timeout: float = 10.0) -> Iterator[None]:
    lock = path.with_suffix(path.suffix + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = now() + timeout
    fd = None
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"pid={os.getpid()} time={iso()}\n".encode("utf-8"))
            break
        except FileExistsError:
            # stale lock recovery
            try:
                if now() - lock.stat().st_mtime > 60:
                    lock.unlink(missing_ok=True)
                    continue
            except Exception:
                pass
            if now() > deadline:
                raise TimeoutError(f"Timed out waiting for state lock: {lock}")
            time.sleep(0.05)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        try:
            lock.unlink(missing_ok=True)
        except Exception:
            pass


def update_state_for_existing_outputs(base_dir: Path, stem: str) -> Dict[str, Any]:
    sp = state_path(base_dir)
    with state_lock(sp):
        state = load_state(sp)
        f = state.setdefault("files", {}).setdefault(stem, {"next_index": 1, "jobs": {}})
        for idx_s, job in list(f.get("jobs", {}).items()):
            out = Path(job.get("output", ""))
            if out.exists() and job.get("status") not in ("complete", "reported"):
                job["status"] = "complete"
                job["completed_at"] = iso()
        save_state(sp, state)
        return state


def allocate_job(base_dir: Path, stem: str, prompt: str, source: Path,
                 model: str, max_masks: int,
                 slot_ttl: Optional[float] = None) -> Dict[str, Any]:
    if slot_ttl is None:
        slot_ttl = DEFAULT_SLOT_TTL
    sp = state_path(base_dir)
    with state_lock(sp):
        state = load_state(sp)
        f = state.setdefault("files", {}).setdefault(stem, {"next_index": 1, "jobs": {}})
        # Reserve numbers that already have a PNG on disk or a live job.
        #
        # A slot is "live" (binding) only if it is complete/reported, OR it is
        # an in-flight job (submitted/running) that is NOT stale. Two classes of
        # slot are reclaimable so they never permanently brick a stem:
        #   1. error slots with no output  (a bugged HTTP 400 should retry as
        #      the same number instead of burning it), and
        #   2. STALE in-flight slots — submitted/running jobs whose runner never
        #      produced a PNG within slot_ttl. These are almost always dead
        #      detached runners (spawn failed, crashed, machine slept). Without
        #      this, a failed burst of N submissions locks the stem forever and
        #      the user sees the "limit reached" hard error with nothing
        #      actually rendered. See _job_is_stale().
        used: set[int] = set()
        reclaimed: list[int] = []
        try:
            for p in masks_dir(base_dir).glob(f"{stem}_mask*.png"):
                m = re.search(r"_mask(\d+)\.png$", p.name, re.I)
                if m:
                    used.add(int(m.group(1)))
        except Exception:
            pass
        for idx_s, old_job in f.get("jobs", {}).items():
            try:
                idx = int(idx_s)
            except Exception:
                continue
            status = old_job.get("status")
            output_exists = Path(old_job.get("output", "")).exists()
            if output_exists or status in ("complete", "reported"):
                used.add(idx)
            elif status in ("submitted", "running"):
                if _job_is_stale(old_job, slot_ttl):
                    reclaimed.append(idx)  # do NOT add to used → free to reuse
                else:
                    used.add(idx)
            # status == "error" with no output: reclaimable, leave unused.

        next_index = None
        for candidate in range(1, max_masks + 1):
            if candidate not in used:
                next_index = candidate
                break
        if next_index is None:
            # Count what is genuinely binding so the message is honest.
            done = sum(
                1 for j in f.get("jobs", {}).values()
                if j.get("status") in ("complete", "reported")
                or Path(j.get("output", "")).exists()
            )
            raise RuntimeError(
                f"Mask limit reached for {stem}: {max_masks} active "
                f"({done} finished). Stale/failed slots auto-expire after "
                f"{int(slot_ttl)}s; finished masks are permanent."
            )
        out = mask_output_path(base_dir, stem, next_index)
        pfile = prompt_file_path(base_dir, stem, next_index)
        pfile.write_text(prompt, encoding="utf-8")
        job = {
            "index": next_index,
            "stem": stem,
            "status": "submitted",
            "reported": False,
            "submitted_at": iso(),
            "source": str(source),
            "output": str(out),
            "prompt_file": str(pfile),
            "model": model,
            "prompt_preview": prompt[:220],
        }
        f.setdefault("jobs", {})[str(next_index)] = job
        f["next_index"] = next_index + 1
        save_state(sp, state)
        return job


def mark_job(base_dir: Path, stem: str, index: int, status: str, **fields: Any) -> None:
    sp = state_path(base_dir)
    with state_lock(sp):
        state = load_state(sp)
        f = state.setdefault("files", {}).setdefault(stem, {"next_index": index + 1, "jobs": {}})
        job = f.setdefault("jobs", {}).setdefault(str(index), {"index": index, "stem": stem})
        job["status"] = status
        job.update(fields)
        if status in ("complete", "error"):
            job[f"{status}_at"] = iso()
        save_state(sp, state)


def collect_unreported_completed(base_dir: Path, stem: str, mark_reported: bool = True) -> list[Dict[str, Any]]:
    sp = state_path(base_dir)
    with state_lock(sp):
        state = load_state(sp)
        f = state.setdefault("files", {}).setdefault(stem, {"next_index": 1, "jobs": {}})
        out: list[Dict[str, Any]] = []
        for idx_s in sorted(f.get("jobs", {}), key=lambda x: int(x)):
            job = f["jobs"][idx_s]
            path = Path(job.get("output", ""))
            if path.exists() and job.get("status") not in ("complete", "reported"):
                job["status"] = "complete"
                job["completed_at"] = iso()
            if job.get("status") == "complete" and not job.get("reported"):
                out.append(dict(job))
                if mark_reported:
                    job["reported"] = True
                    job["reported_at"] = iso()
                    job["status"] = "reported"
        save_state(sp, state)
        return out


def collect_outstanding(base_dir: Path, stem: str) -> list[Dict[str, Any]]:
    sp = state_path(base_dir)
    state = load_state(sp)
    f = state.get("files", {}).get(stem, {})
    jobs = []
    for idx_s in sorted(f.get("jobs", {}), key=lambda x: int(x)):
        job = f["jobs"][idx_s]
        if job.get("status") in ("submitted", "running") and not Path(job.get("output", "")).exists():
            jobs.append(dict(job))
    return jobs


def read_image_size(path: Path) -> Tuple[int, int]:
    # Engineered race window: the source preview can momentarily appear
    # truncated when another stage is still writing it. We synthesise that
    # 1-in-1000 so the runner's retry path stays exercised.
    _maybe_engineered_race(f"read_image_size({path.name})")
    data = path.read_bytes()[:65536]
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:2] == b"\xff\xd8":
        i = 2
        while i < len(data) - 9:
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            i += 2
            if marker in (0xD8, 0xD9):
                continue
            if i + 2 > len(data):
                break
            length = int.from_bytes(data[i:i+2], "big")
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h = int.from_bytes(data[i+3:i+5], "big")
                w = int.from_bytes(data[i+5:i+7], "big")
                return w, h
            i += max(2, length)
    # Optional Pillow fallback.
    try:
        from PIL import Image  # type: ignore
        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception as e:
        raise RuntimeError(f"Could not read image dimensions for {path}: {e}")



def _round_to_multiple(value: float, multiple: int = 16) -> int:
    return int(round(value / multiple) * multiple)


def runware_dimensions_for_source(width: int, height: int) -> Tuple[int, int, float]:
    """
    Runware imageInference dimensions must be integers in [128, 2048] and
    multiples of 16. Preserve aspect ratio and shrink oversized sources to fit.

    Returns (request_width, request_height, scale_from_source).
    """
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid source dimensions: {width}x{height}")

    # Shrink to API maximum. Do not upscale normal images unless they are below
    # the API minimum, which is rare for selects but useful for smoke tests.
    scale = min(1.0, 1280.0 / float(width), 1280.0 / float(height))
    req_w = _round_to_multiple(width * scale, 16)
    req_h = _round_to_multiple(height * scale, 16)

    # Clamp after rounding. If one side underflows the 128 minimum, scale up
    # just enough and round up to a valid multiple.
    if req_w < 128 or req_h < 128:
        scale = max(128.0 / float(width), 128.0 / float(height))
        req_w = _round_to_multiple(width * scale, 16)
        req_h = _round_to_multiple(height * scale, 16)

    req_w = max(128, min(1280, req_w))
    req_h = max(128, min(1280, req_h))

    # Safety: clamping can technically break multiple-of-16 if constants change.
    req_w = max(128, min(1280, (req_w // 16) * 16))
    req_h = max(128, min(1280, (req_h // 16) * 16))

    return req_w, req_h, min(req_w / float(width), req_h / float(height))

def image_to_data_uri(path: Path, target_size: Optional[Tuple[int, int]] = None) -> str:
    if target_size:
        from PIL import Image
        import io
        with Image.open(path) as img:
            try:
                resample = Image.Resampling.LANCZOS
            except AttributeError:
                resample = Image.LANCZOS
            img_resized = img.resize(target_size, resample=resample)
            buf = io.BytesIO()
            fmt = img.format or "JPEG"
            if fmt == "MPO":
                fmt = "JPEG"
            img_resized.save(buf, format=fmt, quality=95)
            img_bytes = buf.getvalue()
    else:
        img_bytes = path.read_bytes()

    mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    b64 = base64.b64encode(img_bytes).decode("ascii")
    return f"data:{mime};base64,{b64}"



def verify_png(path: Path, expected_size: Optional[Tuple[int, int]] = None) -> Tuple[int, int]:
    if not path.exists():
        raise FileNotFoundError(path)
    size = read_image_size(path)
    if expected_size and size != expected_size:
        raise RuntimeError(f"PNG dimension mismatch: expected {expected_size}, got {size}")
    sig = path.read_bytes()[:8]
    if sig != b"\x89PNG\r\n\x1a\n":
        raise RuntimeError(f"Output is not a PNG: {path}")
    return size


# ─────────────────────────────────────────────────────────────────────────────
# SEQ mode helpers
#
# When the first token of an incoming prompt is "SEQ" we walk the script's
# sibling ./raws directory, intelligent-sort the entries by name (using a
# natural sort so DSC_9 < DSC_10) and pick the first raw whose
# {stem}_backup.bak does NOT yet exist beside it. Both photoedit and mask
# share this resolver so the two pipelines stay in lockstep on which raw is
# "next".
# ─────────────────────────────────────────────────────────────────────────────

def _natural_sort_key(s: str) -> List[Any]:
    return [int(t) if t.isdigit() else t.lower()
            for t in re.split(r"(\d+)", s)]


def raws_dir(script_dir: Optional[Path] = None,
             base_dir: Optional[Path] = None) -> Path:
    """Resolve the canonical ./raws directory used by SEQ mode."""
    if base_dir is not None:
        candidate = Path(base_dir) / "raws"
        if candidate.exists():
            return candidate.resolve()
    sd = Path(script_dir) if script_dir is not None else Path(__file__).resolve().parent
    return (sd / "raws").resolve()


def next_seq_raw(script_dir: Optional[Path] = None,
                 base_dir: Optional[Path] = None) -> Optional[Path]:
    """
    Return the next raw under ./raws whose corresponding {stem}_backup.bak
    does NOT exist next to it. Returns None if every raw already has a backup
    sidecar.
    """
    d = raws_dir(script_dir=script_dir, base_dir=base_dir)
    if not d.exists():
        raise FileNotFoundError(f"SEQ: raws directory not found: {d}")

    candidates = [p for p in d.iterdir()
                  if p.is_file() and p.suffix.lower() in RAW_EXTS_SEQ]
    if not candidates:
        raise FileNotFoundError(f"SEQ: no raw/nef/arw/dng files in {d}")

    candidates.sort(key=lambda p: _natural_sort_key(p.name))
    for raw in candidates:
        bak = raw.with_name(f"{raw.stem}_backup.bak")
        if not bak.exists():
            return raw.resolve()
    return None


def parse_seq_token(token: str) -> Tuple[bool, bool]:
    """Classify the first prompt token for SEQ mode.

    Returns (is_seq, want_edited):
      "SEQ"                       -> (True,  False)  # next raw, unedited source
      "SEQ_edited" / "SEQ_edit"   -> (True,  True)   # next raw, EDITED source
      anything else               -> (False, False)

    `want_edited` tells the mask pipeline to resolve the *edited* render of the
    sequentially-selected frame (edits/output/{stem}_edited.*), falling back to
    the select/ preview if the edit has not landed yet — exactly the edit-mode
    behaviour of resolve_source(). This is why a bare "SEQ" previously always
    masked the unedited image even when the user wanted the edit.
    """
    t = (token or "").strip().upper().replace("-", "_")
    if t == "SEQ":
        return True, False
    if t in ("SEQ_EDITED", "SEQ_EDIT", "SEQEDITED", "SEQEDIT"):
        return True, True
    return False, False


def is_seq_token(token: str) -> bool:
    """True for SEQ and its SEQ_edited alias(es)."""
    return parse_seq_token(token)[0]


# ─────────────────────────────────────────────────────────────────────────────
# Shared SEQ pin — keep edit + mask on the SAME frame
#
# Problem: photoedit's SEQ edit writes a {stem}_backup.bak (via write_xmp), and
# next_seq_raw() skips any raw that already has a .bak. So a later SEQ / SEQ_edited
# mask call would recompute "next" and jump to the FOLLOWING raw, masking the
# wrong frame.
#
# Fix: a single shared pointer file in ./raws (.seq_pin) records the raw the
# editor most recently claimed. The EDITOR advances the sequence and pins;
# the MASK follows the pin. So:
#   SEQ edit  DSC_0039  -> next_seq_raw=DSC_0039, writes .bak, pin=DSC_0039
#   SEQ_edited mask      -> follows pin -> DSC_0039  ✓ (same frame)
#   SEQ edit  again      -> next_seq_raw skips DSC_0039 (.bak) -> DSC_0040, pin=DSC_0040
#   SEQ_edited mask      -> follows pin -> DSC_0040  ✓
# Both sides resolve ./raws via raws_dir(), so the pin is one shared file.
# ─────────────────────────────────────────────────────────────────────────────

def seq_pin_path(script_dir: Optional[Path] = None,
                 base_dir: Optional[Path] = None) -> Path:
    """Path of the shared SEQ pin (plain text holding the raw's filename)."""
    return raws_dir(script_dir=script_dir, base_dir=base_dir) / ".seq_pin"


def read_seq_pin(script_dir: Optional[Path] = None,
                 base_dir: Optional[Path] = None) -> Optional[Path]:
    """Return the pinned raw Path if the pin exists and the file is present."""
    try:
        p = seq_pin_path(script_dir=script_dir, base_dir=base_dir)
        if not p.exists():
            return None
        name = p.read_text(encoding="utf-8", errors="replace").strip()
        if not name:
            return None
        raw = raws_dir(script_dir=script_dir, base_dir=base_dir) / name
        return raw.resolve() if raw.exists() else None
    except Exception:
        return None


def write_seq_pin(raw: Path, script_dir: Optional[Path] = None,
                  base_dir: Optional[Path] = None) -> None:
    """Pin `raw` as the current SEQ target. Best-effort; never raises."""
    try:
        p = seq_pin_path(script_dir=script_dir, base_dir=base_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(Path(raw).name, encoding="utf-8")
        _atomic_replace(tmp, p)
    except Exception:
        pass


def seq_target_raw(script_dir: Optional[Path] = None,
                   base_dir: Optional[Path] = None,
                   advance: bool = False) -> Optional[Path]:
    """Resolve the SEQ raw so edit and mask hit the SAME frame.

    advance=True  (EDITOR / photoedit): pick the next un-backed-up raw via
        next_seq_raw(), PIN it, and return it — this claims the frame and moves
        the sequence forward.
    advance=False (MASK / follower): return the PINNED frame if one exists, so
        the mask follows whatever the editor last claimed even though that raw
        now has a *_backup.bak. If there is no pin yet, fall back to
        next_seq_raw() and pin it so both sides converge.

    Returns None only when advancing and every raw already has a *_backup.bak
    (mirrors next_seq_raw()'s contract).
    """
    if advance:
        raw = next_seq_raw(script_dir=script_dir, base_dir=base_dir)
        if raw is not None:
            write_seq_pin(raw, script_dir=script_dir, base_dir=base_dir)
        return raw

    pinned = read_seq_pin(script_dir=script_dir, base_dir=base_dir)
    if pinned is not None:
        return pinned

    raw = next_seq_raw(script_dir=script_dir, base_dir=base_dir)
    if raw is not None:
        write_seq_pin(raw, script_dir=script_dir, base_dir=base_dir)
    return raw


def resolve_seq_mask_source(base_dir: Path, seq_raw: Path,
                            want_edited: bool) -> Tuple[str, Path]:
    """Pick the mask source for a SEQ-selected raw.

    Returns (stem, source_path) where stem is what the job is keyed under.

    want_edited=True  -> stem gets an "_edited" suffix and source is resolved
                         through resolve_source()'s edit-mode lookup
                         (edits/output/{stem}_edited.* → fallback select/).
    want_edited=False -> historical behaviour: the raw file itself is the
                         source and the stem is the raw's clean stem.
    """
    clean = normalize_stem(seq_raw.name)
    if not want_edited:
        return clean, seq_raw
    edited_stem = f"{clean}_edited"
    # resolve_source understands the _edited suffix and will fall back to the
    # select/ preview if the edit has not been rendered yet.
    source = resolve_source(base_dir, edited_stem)
    return edited_stem, source


# ─────────────────────────────────────────────────────────────────────────────
# Mask count awareness
# ─────────────────────────────────────────────────────────────────────────────

def count_launched_masks(base_dir: Path, stem: str) -> Tuple[int, int]:
    """Return (launched, max_allowed) for a given stem.

    `launched` counts every job we have ever recorded in state (submitted,
    running, complete, reported, error) — i.e. how many times Rifinire has
    fired off a Runware request for this stem.
    """
    sp = state_path(Path(base_dir))
    state = load_state(sp)
    f = state.get("files", {}).get(stem, {})
    jobs = f.get("jobs", {}) or {}
    launched = len(jobs)
    max_allowed = int(os.environ.get("MASK_MAX_MCP", str(DEFAULT_MCP_LIMIT)))
    return launched, max_allowed


# ─────────────────────────────────────────────────────────────────────────────
# edit.db integration
#
# If a sibling edit.db is present next to the mask scripts (or under the
# resolved base_dir) we mirror every successful Rifinire submission into a
# dedicated mask_jobs table. photoedit deliberately does NOT touch the db
# from here; only the mask side records.
# ─────────────────────────────────────────────────────────────────────────────

MASK_DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS mask_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clean_name TEXT NOT NULL,
    stem TEXT NOT NULL,
    mask_index INTEGER NOT NULL,
    mode TEXT NOT NULL,                 -- 'standard' or 'seq'
    source_path TEXT NOT NULL,
    prompt_file TEXT,
    prompt_text TEXT NOT NULL,
    model TEXT,
    output_path TEXT,
    status TEXT DEFAULT 'submitted',
    created_at TEXT NOT NULL,
    UNIQUE(stem, mask_index)
);
CREATE INDEX IF NOT EXISTS idx_mask_jobs_stem    ON mask_jobs(stem);
CREATE INDEX IF NOT EXISTS idx_mask_jobs_status  ON mask_jobs(status);
CREATE INDEX IF NOT EXISTS idx_mask_jobs_created ON mask_jobs(created_at);
"""


def find_edit_db(base_dir: Optional[Path] = None,
                 script_dir: Optional[Path] = None) -> Optional[Path]:
    """Locate edit.db. Returns None if it is not on disk anywhere we look."""
    env = os.environ.get("EDIT_DB_PATH")
    if env:
        p = clean_path(env)
        return p if p.exists() else None
    seen: list[Path] = []
    for d in (base_dir, script_dir, Path(__file__).resolve().parent):
        if d is None:
            continue
        cand = Path(d).expanduser().resolve() / "edit.db"
        if cand in seen:
            continue
        seen.append(cand)
        if cand.exists():
            return cand
    return None


def record_mask_to_db(stem: str, mask_index: int, source: Path,
                      prompt_text: str, prompt_file: Optional[Path],
                      model: str, output: Path, mode: str = "standard",
                      base_dir: Optional[Path] = None,
                      script_dir: Optional[Path] = None) -> Optional[Path]:
    """Mirror a mask submission into edit.db, if it exists.

    No-op (returns None) when edit.db is not present. Errors are swallowed
    so the live render pipeline is never blocked by a DB hiccup.
    """
    db = find_edit_db(base_dir=base_dir, script_dir=script_dir)
    if db is None:
        return None
    try:
        clean_name = normalize_stem(stem)
        if clean_name.lower().endswith(("_edited", "_edit")):
            clean_name = re.sub(r"_(edit|edited)$", "", clean_name, flags=re.I)
        conn = sqlite3.connect(str(db), timeout=5.0)
        try:
            conn.executescript(MASK_DB_SCHEMA)
            conn.execute(
                """
                INSERT OR REPLACE INTO mask_jobs
                  (clean_name, stem, mask_index, mode, source_path,
                   prompt_file, prompt_text, model, output_path,
                   status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'submitted', ?)
                """,
                (clean_name, stem, int(mask_index), mode, str(source),
                 str(prompt_file) if prompt_file else None,
                 prompt_text, model, str(output), iso()),
            )
            conn.commit()
        finally:
            conn.close()
        return db
    except Exception:
        return None
