#!/usr/bin/env python3
"""Refresh the hourly probe's access token before it expires, run from the HOME box.

Access tokens from this OAuth layer live 8 hours (`ai_memory_front/store.py`
ACCESS_TTL_S); an hourly probe with nothing renewing that token goes red every day by
design (spec §9.8's probe is a liveness/full-chain check, not a token-lifecycle manager).
This script exchanges the stored refresh token for a new access/refresh pair and rewrites
both `--token-file` (probe.py reads it) and `--credentials-file` (this script's own state)
-- refresh tokens rotate on every use (`ai_memory_front/store.py`), so the old one is
single-use and the new one must be persisted or the next run fails for good. On any
failure, neither file is touched: a broken refresh must not clobber a still-valid access
token or lose a refresh token the server never actually consumed.

`--credentials-file` is a small JSON object obtained once, by hand, from the same
consent-flow token exchange that minted the original probe token (README.md §6):

    {"client_id": "...", "client_secret": null, "refresh_token": "...",
     "resource": "https://mcp.example.net/mcp"}

    ./refresh_probe_token.py --base-url https://mcp.example.net \
        --credentials-file ~/.ai-memory/probe-credentials.json \
        --token-file ~/.ai-memory/probe-token
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx2


def _write_private(path: Path, content: str) -> None:
    """Write `content` to `path` at mode 600, whether the file is new or already exists.

    `path.write_text()` alone creates a missing file at the process umask (0644 on most
    systems), which would leave a bearer credential world-readable; `os.open` with an
    explicit mode fixes that for a new file, and the trailing `chmod` also corrects a
    pre-existing file's mode in case an earlier run (or a manual edit) left it wrong.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
    finally:
        os.chmod(path, 0o600)


def refresh(base_url: str, client_id: str, client_secret: "str | None",
            refresh_token: str, resource: str, *, timeout: float = 10.0) -> dict:
    base = base_url.rstrip("/")
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": client_id, "resource": resource}
    if client_secret:
        data["client_secret"] = client_secret

    with httpx2.Client(timeout=timeout, follow_redirects=False) as client:
        response = client.post(f"{base}/token", data=data)
    payload = response.json()
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}: {payload.get('error', payload)}")
    if not payload.get("access_token") or not payload.get("refresh_token"):
        raise RuntimeError("token response missing access_token or refresh_token")
    return payload


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description="refresh the hourly probe's access token")
    parser.add_argument("--base-url", required=True, help="e.g. https://mcp.example.net")
    parser.add_argument("--credentials-file", required=True,
                        help="JSON: client_id, client_secret, refresh_token, resource")
    parser.add_argument("--token-file", required=True,
                        help="overwritten with the new access token, for probe.py --token-file")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    creds_path = Path(args.credentials_file)
    creds = json.loads(creds_path.read_text(encoding="utf-8"))

    try:
        payload = refresh(args.base_url, creds["client_id"], creds.get("client_secret"),
                          creds["refresh_token"], creds["resource"])
    except Exception as e:  # noqa: BLE001 -- report, don't crash a cron job
        print(f"err: {e.__class__.__name__}: {e}", file=sys.stderr)
        return 1

    creds["refresh_token"] = payload["refresh_token"]
    _write_private(creds_path, json.dumps(creds))
    _write_private(Path(args.token_file), payload["access_token"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
