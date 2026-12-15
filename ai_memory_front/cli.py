"""`ai-memory-mcp-front` -- run the instance front door.

Binds loopback by default: Caddy terminates TLS and is the only thing that should reach
this process (spec §9.2). It refuses to start when the environment is incomplete rather
than serving a half-configured authorization server (spec §7).
"""
from __future__ import annotations

import argparse
import sys

import uvicorn

from ai_memory_front import build_logged_app
from ai_memory_front.config import ConfigError, load_settings
from ai_memory_front.logging import configure_logging


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-memory-mcp-front",
        description=("OAuth 2.1 front door for the memory-graph MCP server. Serves discovery, "
                     "/authorize, /token, /register, /consent and a bearer-verifying proxy for "
                     "/mcp. Holds no graph credentials."),
    )
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address; keep 127.0.0.1 and put Caddy in front (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="bind port (default: 8080)")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser


def main(argv: "list[str] | None" = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    configure_logging(args.log_level)
    try:
        settings = load_settings()
    except ConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    # access_log=False: uvicorn's own access log would print the query string, and an
    # /authorize URL carries a state_key. AccessLogMiddleware is the only access log here.
    config = uvicorn.Config(build_logged_app(settings), host=args.host, port=args.port,
                            log_level=args.log_level.lower(), access_log=False)
    uvicorn.Server(config).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
