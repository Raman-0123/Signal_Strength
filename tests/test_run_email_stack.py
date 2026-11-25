from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import run_email_stack as stack  # noqa: E402


def test_parse_tunnel_url_extracts_trycloudflare_link():
    line = "2026-11-05 INF |  https://brave-forest-1234.trycloudflare.com  |"
    assert stack.parse_tunnel_url(line) == "https://brave-forest-1234.trycloudflare.com"
    assert stack.parse_tunnel_url("no url here") is None


def test_bootstrap_env_creates_file_with_fernet_key_and_local_redirect(tmp_path: Path):
    example = tmp_path / ".env.example"
    example.write_text("GOOGLE_CLIENT_ID=\nTOKEN_ENCRYPTION_KEY=\n")
    env = tmp_path / ".env"

    values = stack.bootstrap_env(env, example)

    assert env.exists()
    assert values["TOKEN_ENCRYPTION_KEY"]  # generated
    assert values["GOOGLE_OAUTH_REDIRECT_URI"].endswith("/oauth/gmail/callback")
    # Fernet key is valid and round-trips.
    from cryptography.fernet import Fernet

    Fernet(values["TOKEN_ENCRYPTION_KEY"].encode())


def test_bootstrap_env_preserves_existing_user_values(tmp_path: Path):
    example = tmp_path / ".env.example"
    example.write_text("GOOGLE_CLIENT_ID=\nTOKEN_ENCRYPTION_KEY=\n")
    env = tmp_path / ".env"
    env.write_text("GOOGLE_CLIENT_ID=my-id\nTOKEN_ENCRYPTION_KEY=kept-key\n")

    values = stack.bootstrap_env(env, example)

    assert values["GOOGLE_CLIENT_ID"] == "my-id"
    assert values["TOKEN_ENCRYPTION_KEY"] == "kept-key"
