#!/usr/bin/env python3
"""
photo_remotemcp.py — Batonpass Remote MCP Launcher
──────────────────────────────────────────────────────────────────────────────
Starts photo_server.py in FastMCP SSE mode, starts ngrok, discovers the public
HTTPS URL, and prints ready-to-paste ChatGPT connection details.

First-time ngrok setup:
    ngrok config add-authtoken YOUR_NGROK_AUTHTOKEN

Or run this launcher once with:
    python photo_remotemcp.py --ngrok-authtoken YOUR_NGROK_AUTHTOKEN

Keep this terminal open while using the remote MCP server.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Iterable, Optional


DEFAULT_PORT = 8999
DEFAULT_NGROK_API = "http://127.0.0.1:4040"


# ─────────────────────────────────────────────────────────────────────────────
# Utilities
# ─────────────────────────────────────────────────────────────────────────────

def _script_dir() -> Path:
    return Path(__file__).resolve().parent


def _is_windows() -> bool:
    return os.name == "nt"


def _candidate_ngrok_paths() -> Iterable[Path]:
    env = os.environ.get("NGROK_PATH")
    if env:
        yield Path(env)

    exe_names = ["ngrok.exe", "ngrok"] if _is_windows() else ["ngrok", "ngrok.exe"]
    roots = [Path.cwd(), _script_dir(), _script_dir() / "tools"]
    if _is_windows():
        roots += [Path("C:/editing"), Path.home() / "AppData/Local/ngrok"]

    for root in roots:
        for name in exe_names:
            yield root / name

    for name in exe_names:
        found = shutil.which(name)
        if found:
            yield Path(found)


def find_ngrok(explicit: Optional[str] = None) -> Optional[Path]:
    if explicit:
        p = Path(explicit)
        return p if p.exists() else None
    seen: set[str] = set()
    for candidate in _candidate_ngrok_paths():
        key = str(candidate).lower()
        if key in seen:
            continue
        seen.add(key)
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def find_server(explicit: Optional[str] = None) -> Path:
    if explicit:
        p = Path(explicit)
        if not p.exists():
            raise FileNotFoundError(f"Server file not found: {p}")
        return p.resolve()

    for p in [
        _script_dir() / "photo_server.py",
        _script_dir() / "photoedit_server.py",
        Path.cwd() / "photo_server.py",
        Path.cwd() / "photoedit_server.py",
    ]:
        if p.exists():
            return p.resolve()
    raise FileNotFoundError(
        "Could not find photo_server.py next to this launcher. Use --server PATH."
    )


def run_once(cmd: list[str], label: str, display_cmd: Optional[list[str]] = None) -> int:
    shown = display_cmd if display_cmd is not None else cmd
    print(f"\n[{label}] {' '.join(shown)}")
    cp = subprocess.run(cmd, text=True, encoding="utf-8", errors="replace")
    return cp.returncode


def start_process(cmd: list[str], label: str) -> subprocess.Popen:
    print(f"\n[{label}] starting:")
    print("  " + " ".join(str(c) for c in cmd))

    kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
    }
    if _is_windows():
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]

    proc = subprocess.Popen(cmd, **kwargs)  # type: ignore[arg-type]

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            print(f"[{label}] {line.rstrip()}")

    threading.Thread(target=pump, daemon=True).start()
    return proc


def terminate_process(proc: Optional[subprocess.Popen], label: str, timeout: float = 5.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    print(f"[{label}] stopping…")
    try:
        if _is_windows():
            proc.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
        else:
            proc.terminate()
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass


def get_json(url: str, timeout: float = 2.0) -> Optional[dict]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None


def discover_ngrok_url(api_base: str, timeout: float = 45.0) -> str:
    api_base = api_base.rstrip("/")
    deadline = time.time() + timeout
    last_tunnels: list[dict] = []
    while time.time() < deadline:
        data = get_json(f"{api_base}/api/tunnels")
        if data:
            tunnels = data.get("tunnels", []) or []
            last_tunnels = tunnels
            https = [t.get("public_url") for t in tunnels if str(t.get("public_url", "")).startswith("https://")]
            if https:
                return str(https[0]).rstrip("/")
            any_url = [t.get("public_url") for t in tunnels if t.get("public_url")]
            if any_url:
                return str(any_url[0]).rstrip("/")
        time.sleep(1.0)
    raise TimeoutError(
        "ngrok did not report a public URL. Last tunnels: " + repr(last_tunnels)
    )


def wait_for_local_sse(host: str, port: int, token: str, timeout: float = 20.0) -> bool:
    """A light readiness check. A 200 event-stream or 401 both mean the server is up."""
    deadline = time.time() + timeout
    url = f"http://{host}:{port}/sse"
    if token:
        url += "?token=" + urllib.parse.quote(token)
    while time.time() < deadline:
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=2.0) as r:
                if r.status in (200, 401):
                    return True
        except urllib.error.HTTPError as e:
            if e.code in (200, 401):
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def print_banner(public_base: str, host: str, port: int, token: str) -> None:
    sse_url = f"{public_base}/sse"
    token_url = f"{sse_url}?token={urllib.parse.quote(token)}" if token else sse_url

    print("\n" + "═" * 78)
    print("Batonpass Remote MCP is live")
    print("═" * 78)
    print(f"Local SSE:       http://{host}:{port}/sse")
    print(f"Public base:     {public_base}")
    print(f"Public SSE URL:  {token_url}")
    if token:
        print(f"Bearer token:    {token}")
    print("\nChatGPT setup")
    print("  App name:       Batonpass Photo Editor")
    print("  Description:    Secure photo editing MCP server on my PC")
    print(f"  MCP URL:        {token_url}")
    print("  Authentication: No Auth / None")
    if token:
        print("\nIf your client supports Bearer auth instead, use:")
        print(f"  URL:            {sse_url}")
        print(f"  Authorization:  Bearer {token}")
    print("\nKeep this terminal open. Press Ctrl+C to stop server and tunnel.")
    print("═" * 78 + "\n")


def build_arg_parser() -> argparse.ArgumentParser:
    epilog = """
Examples:
  python photo_remotemcp.py
  python photo_remotemcp.py --port 8999 --token my_secret_token
  python photo_remotemcp.py --ngrok C:\\editing\\ngrok.exe
  python photo_remotemcp.py --ngrok-authtoken YOUR_NGROK_AUTHTOKEN

First-time ngrok authentication:
  ngrok config add-authtoken YOUR_NGROK_AUTHTOKEN

If ngrok.exe is not in PATH, place it beside this file or pass --ngrok PATH.
The launcher prints an SSE URL containing ?token=... so ChatGPT can be set to
No Auth while the actual /sse endpoint still rejects untokened connections.
"""
    parser = argparse.ArgumentParser(
        description="Launch Batonpass photo_server.py over secure ngrok SSE",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--server", help="Path to photo_server.py / photoedit_server.py")
    parser.add_argument("--python", default=sys.executable or "python", help="Python interpreter")
    parser.add_argument("--host", default="127.0.0.1", help="Local host for photo_server SSE")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Local port for photo_server SSE")
    parser.add_argument("--token", default=None,
                        help="MCP access token. If omitted, a fresh random token is generated")
    parser.add_argument("--no-token", action="store_true",
                        help="Expose /sse without token auth. Not recommended outside trusted networks")
    parser.add_argument("--ngrok", help="Path to ngrok.exe/ngrok")
    parser.add_argument("--ngrok-authtoken", default=None,
                        help="Run 'ngrok config add-authtoken TOKEN' before launching")
    parser.add_argument("--ngrok-api", default=DEFAULT_NGROK_API,
                        help="ngrok local API base URL")
    parser.add_argument("--ngrok-region", default=None, help="Optional ngrok region, e.g. us, eu, au")
    parser.add_argument("--ngrok-domain", default=None, help="Optional reserved ngrok domain")
    parser.add_argument("--raw-dir", default=None, help="Override BATONPASS_RAW_DIR for the server")
    parser.add_argument("--preview-dir", default=None, help="Override BATONPASS_PREVIEW_DIR for the server")
    parser.add_argument("--out-dir", default=None, help="Override BATONPASS_OUT_DIR for the server")
    return parser


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def main() -> int:
    args = build_arg_parser().parse_args()

    server = find_server(args.server)
    ngrok = find_ngrok(args.ngrok)
    if not ngrok:
        print("ERROR: ngrok executable not found.\n", file=sys.stderr)
        print("Install ngrok and authenticate it first:", file=sys.stderr)
        print("  1) Download: https://ngrok.com/download", file=sys.stderr)
        print("  2) Put ngrok.exe beside photo_remotemcp.py or in C:\\editing", file=sys.stderr)
        print("  3) Run: ngrok config add-authtoken YOUR_NGROK_AUTHTOKEN", file=sys.stderr)
        print("  4) Or pass: python photo_remotemcp.py --ngrok C:\\path\\ngrok.exe", file=sys.stderr)
        return 2

    token = "" if args.no_token else (args.token or secrets.token_urlsafe(24))

    if args.ngrok_authtoken:
        rc = run_once(
            [str(ngrok), "config", "add-authtoken", args.ngrok_authtoken],
            "ngrok-auth",
            [str(ngrok), "config", "add-authtoken", "***"],
        )
        if rc != 0:
            print("ERROR: ngrok authtoken setup failed.", file=sys.stderr)
            return rc

    env = os.environ.copy()
    if args.raw_dir:
        env["BATONPASS_RAW_DIR"] = args.raw_dir
    if args.preview_dir:
        env["BATONPASS_PREVIEW_DIR"] = args.preview_dir
    if args.out_dir:
        env["BATONPASS_OUT_DIR"] = args.out_dir

    server_cmd = [
        args.python,
        str(server),
        "--sse",
        "--host", args.host,
        "--port", str(args.port),
    ]
    if token:
        server_cmd += ["--token", token]

    # We need to pass env only to Popen. start_process intentionally keeps a
    # compact signature, so start this one directly.
    print("\n[server] starting:")
    display_server_cmd = list(server_cmd)
    if "--token" in display_server_cmd:
        idx = display_server_cmd.index("--token")
        if idx + 1 < len(display_server_cmd):
            display_server_cmd[idx + 1] = "***"
    print("  " + " ".join(display_server_cmd))
    server_kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
        "env": env,
    }
    if _is_windows():
        server_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    server_proc = subprocess.Popen(server_cmd, **server_kwargs)  # type: ignore[arg-type]

    def pump_server() -> None:
        assert server_proc.stdout is not None
        for line in server_proc.stdout:
            print(f"[server] {line.rstrip()}")

    threading.Thread(target=pump_server, daemon=True).start()

    ngrok_cmd = [
        str(ngrok),
        "http",
        f"http://{args.host}:{args.port}",
        "--log=stdout",
        "--log-format=logfmt",
        "--web-addr=127.0.0.1:4040",
    ]
    if args.ngrok_region:
        ngrok_cmd.append(f"--region={args.ngrok_region}")
    if args.ngrok_domain:
        ngrok_cmd.append(f"--domain={args.ngrok_domain}")

    ngrok_proc: Optional[subprocess.Popen] = None
    try:
        print("\nWaiting for local MCP server…")
        if not wait_for_local_sse(args.host, args.port, token, timeout=20.0):
            print("WARNING: local /sse did not answer yet; starting ngrok anyway.")

        ngrok_proc = start_process(ngrok_cmd, "ngrok")
        public_base = discover_ngrok_url(args.ngrok_api, timeout=45.0)
        print_banner(public_base, args.host, args.port, token)

        while True:
            if server_proc.poll() is not None:
                print(f"[server] exited with code {server_proc.returncode}")
                return int(server_proc.returncode or 1)
            if ngrok_proc.poll() is not None:
                print(f"[ngrok] exited with code {ngrok_proc.returncode}")
                return int(ngrok_proc.returncode or 1)
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\nCtrl+C received. Shutting down…")
        return 0
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    finally:
        terminate_process(ngrok_proc, "ngrok")
        terminate_process(server_proc, "server")


if __name__ == "__main__":
    raise SystemExit(main())
