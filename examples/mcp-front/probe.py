#!/usr/bin/env python3
"""Hourly read-only probe of the deployed connector path, run from the HOME box.

Checks the two things a user would notice breaking: discovery (which also proves the
certificate is valid) and one `stats` tool call through the whole chain — Caddy, the OAuth
proxy, the SSH tunnel, the home MCP server (spec §9.8). Exits 1 on any failure. Prints
nothing on success and the JSON result on failure, so a cron job with no MAILTO redirect
mails only when there is something to look at.

    ./probe.py --base-url https://mcp.example.net --token-file ~/.ai-memory/probe-token
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import httpx2

STATS_CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "stats", "arguments": {}}}


def _jsonrpc_payload(response) -> dict:
    """The JSON-RPC object, from either a plain JSON body or an SSE `data:` frame.

    The MCP streamable-HTTP transport answers a tool call with `content-type:
    text/event-stream`, not a bare JSON body -- which is why the Accept header below
    offers both. Calling .json() on the SSE form raises JSONDecodeError on a perfectly
    healthy chain, so the probe must parse whichever actually arrived.
    """
    if "text/event-stream" not in response.headers.get("content-type", ""):
        return response.json()
    for line in response.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    raise RuntimeError("event-stream response carried no data frame")


def _timed(fn):
    start = time.monotonic()
    try:
        fn()
        status = "ok"
    except Exception as e:  # noqa: BLE001 — the probe reports, it never raises
        status = f"err: {e.__class__.__name__}: {e}"
    return status, round((time.monotonic() - start) * 1000, 1)


def probe(base_url: str, token: "str | None", *, timeout: float = 10.0) -> dict:
    base = base_url.rstrip("/")

    def _prm():
        with httpx2.Client(timeout=timeout, follow_redirects=False) as client:
            response = client.get(f"{base}/.well-known/oauth-protected-resource/mcp")
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}")
        if not response.json().get("resource"):
            raise RuntimeError("no resource in protected-resource metadata")

    def _stats():
        if not token:
            raise RuntimeError("no access token supplied")
        headers = {"Authorization": f"Bearer {token}",
                   "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        with httpx2.Client(timeout=timeout, follow_redirects=False) as client:
            response = client.post(f"{base}/mcp", json=STATS_CALL, headers=headers)
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}")
        # A stateless MCP server answers a failed tool call with HTTP 200 and a JSON-RPC
        # error (or no "result"), e.g. when Neo4j is down on the home box -- the exact
        # failure an hourly probe most needs to catch. Status 200 alone is not "ok".
        payload = _jsonrpc_payload(response)
        if "error" in payload:
            raise RuntimeError(f"jsonrpc error: {payload['error']}")
        if "result" not in payload:
            raise RuntimeError("no result in jsonrpc response")

    prm, prm_ms = _timed(_prm)
    stats, stats_ms = _timed(_stats)
    return {"prm": prm, "stats": stats, "latency_ms": {"prm": prm_ms, "stats": stats_ms}}


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description="probe the deployed MCP connector path")
    parser.add_argument("--base-url", required=True, help="e.g. https://mcp.example.net")
    parser.add_argument("--token-file", help="file holding a memory:read access token")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    token = Path(args.token_file).read_text(encoding="utf-8").strip() if args.token_file else None
    result = probe(args.base_url, token)
    ok = result["prm"] == "ok" and result["stats"] == "ok"
    if not ok:
        print(json.dumps(result, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
