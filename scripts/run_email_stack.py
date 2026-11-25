"""One command to run the whole email-campaign stack locally, for free.

Starts, supervises and tears down together:
  * FastAPI tracking + Gmail-OAuth server on :8000
  * the durable campaign worker (paced sending, reply/bounce sync)
  * the Streamlit UI on :8501
  * (optional, free) a cloudflared quick tunnel so open/click tracking pixels
    are reachable by real recipients without any paid service or account.

Gmail OAuth stays on http://127.0.0.1:8000 (Google allows localhost redirects),
so only the tracking URL (PUBLIC_API_URL) uses the public tunnel.

Usage:
    python scripts/run_email_stack.py            # with tunnel if cloudflared is installed
    python scripts/run_email_stack.py --no-tunnel

cloudflared is free: `brew install cloudflared` (macOS) or
https://github.com/cloudflare/cloudflared/releases
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"
API_PORT = 8000
TRYCLOUDFLARE_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def parse_env_text(text: str) -> dict[str, str]:
    """Minimal .env parser (KEY=VALUE, ignores blanks and # comments)."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


def format_env_text(values: dict[str, str]) -> str:
    return "".join(f"{key}={value}\n" for key, value in values.items())


def generate_fernet_key() -> str:
    from cryptography.fernet import Fernet

    return Fernet.generate_key().decode()


def bootstrap_env(
    env_path: Path = ENV_PATH,
    example_path: Path = ENV_EXAMPLE,
    *,
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """Ensure a usable .env exists and return its values.

    Creates it from .env.example on first run, fills a Fernet
    TOKEN_ENCRYPTION_KEY when missing, and pins the local OAuth redirect.
    Never overwrites values the user already set.
    """
    base = parse_env_text(example_path.read_text()) if example_path.exists() else {}
    current = parse_env_text(env_path.read_text()) if env_path.exists() else {}
    values = {**base, **current, **(overrides or {})}

    if not values.get("TOKEN_ENCRYPTION_KEY"):
        values["TOKEN_ENCRYPTION_KEY"] = generate_fernet_key()
    values.setdefault(
        "GOOGLE_OAUTH_REDIRECT_URI", f"http://127.0.0.1:{API_PORT}/oauth/gmail/callback"
    )
    values.setdefault("PUBLIC_API_URL", f"http://127.0.0.1:{API_PORT}")
    values.setdefault("PUBLIC_APP_URL", "http://localhost:8501/Email_Campaigns")

    if format_env_text(values) != (env_path.read_text() if env_path.exists() else ""):
        env_path.write_text(format_env_text(values))
    return values


def parse_tunnel_url(line: str) -> str | None:
    """Pull a https://<name>.trycloudflare.com URL out of cloudflared output."""
    match = TRYCLOUDFLARE_RE.search(line or "")
    return match.group(0) if match else None


def _stream_prefixed(name: str, stream, on_line=None) -> None:
    for raw in iter(stream.readline, ""):
        text = raw.rstrip("\n")
        print(f"[{name}] {text}", flush=True)
        if on_line is not None:
            on_line(text)
    try:
        stream.close()
    except Exception:
        pass


class Supervisor:
    """Start child processes, stream their logs, and stop them all together."""

    def __init__(self) -> None:
        self.procs: list[tuple[str, subprocess.Popen]] = []
        self._stopping = False

    def spawn(self, name: str, args: list[str], *, env: dict[str, str], on_line=None) -> subprocess.Popen:
        proc = subprocess.Popen(
            args,
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        self.procs.append((name, proc))
        threading.Thread(
            target=_stream_prefixed, args=(name, proc.stdout, on_line), daemon=True
        ).start()
        return proc

    def stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        print("\nShutting down the email stack…", flush=True)
        for _name, proc in reversed(self.procs):
            if proc.poll() is None:
                proc.terminate()
        deadline = time.time() + 10
        for _name, proc in reversed(self.procs):
            remaining = max(0, deadline - time.time())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()

    def any_exited(self) -> tuple[str, int] | None:
        for name, proc in self.procs:
            code = proc.poll()
            if code is not None:
                return name, code
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-tunnel", action="store_true", help="Skip the cloudflared tunnel (local-only tracking).")
    parser.add_argument("--poll-seconds", type=float, default=5.0, help="Worker poll interval.")
    args = parser.parse_args()

    values = bootstrap_env()
    missing = [k for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET") if not values.get(k)]
    if missing:
        print(
            f"Note: {', '.join(missing)} not set in .env — the stack will start, but you must add "
            "your Google OAuth web-client values before connecting Gmail.\n"
            "Create one at https://console.cloud.google.com → Credentials → OAuth client (Web), "
            f"authorized redirect URI {values['GOOGLE_OAUTH_REDIRECT_URI']}.",
            flush=True,
        )

    child_env = {**os.environ, **values}

    print("Applying database migrations…", flush=True)
    migrate = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(ROOT), env=child_env
    )
    if migrate.returncode != 0:
        print("alembic upgrade failed; aborting.", flush=True)
        return migrate.returncode

    supervisor = Supervisor()
    tunnel_ready = threading.Event()

    def _on_tunnel_line(text: str) -> None:
        url = parse_tunnel_url(text)
        if url and not tunnel_ready.is_set():
            # Tracking pixels/links must resolve from recipients' mail clients.
            child_env["PUBLIC_API_URL"] = url
            os.environ["PUBLIC_API_URL"] = url
            print(f"\n*** Public tracking URL: {url} (used for open/click pixels) ***\n", flush=True)
            tunnel_ready.set()

    cloudflared = shutil.which("cloudflared")
    if not args.no_tunnel and cloudflared:
        supervisor.spawn(
            "tunnel",
            [cloudflared, "tunnel", "--url", f"http://localhost:{API_PORT}"],
            env=child_env,
            on_line=_on_tunnel_line,
        )
        # Give cloudflared a few seconds to announce its URL before the worker
        # freezes tracking links at schedule time.
        tunnel_ready.wait(timeout=15)
    elif not args.no_tunnel:
        print(
            "cloudflared not found — tracking will use the local URL and only register opens "
            "on this machine. Install it free with `brew install cloudflared` for real tracking.",
            flush=True,
        )

    try:
        supervisor.spawn(
            "api",
            [sys.executable, "-m", "uvicorn", "speedy_scraper.campaign_api:app", "--port", str(API_PORT)],
            env=child_env,
        )
        supervisor.spawn(
            "worker",
            [sys.executable, "-m", "speedy_scraper.campaign_worker", "--poll-seconds", str(args.poll_seconds)],
            env=child_env,
        )
        supervisor.spawn(
            "ui",
            [sys.executable, "-m", "streamlit", "run", "app.py"],
            env=child_env,
        )
        print("\nEmail stack is up. Open http://localhost:8501/Email_Campaigns — Ctrl+C to stop.\n", flush=True)

        signal.signal(signal.SIGINT, lambda *_: supervisor.stop())
        signal.signal(signal.SIGTERM, lambda *_: supervisor.stop())
        while True:
            exited = supervisor.any_exited()
            if exited is not None:
                name, code = exited
                print(f"\n[{name}] exited with code {code}; stopping the rest.", flush=True)
                break
            time.sleep(1)
    finally:
        supervisor.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
