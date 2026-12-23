"""Process entry point: `python -m craftcore_mcp_adapter`.

Starts the stdio MCP transport (docs/decisions/
craftcore-mcp-integration-phase1-adr.md SS5.4) -- the same local-subprocess
deployment shape as `claude mcp add --transport stdio`. Exits with a clear
error, before ever attempting the MCP handshake, if the required Workspace
configuration is missing.
"""

from __future__ import annotations

import sys

from .backend_client import BackendClient
from .config import load_config
from .server import build_server


def main() -> None:
    try:
        config = load_config()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc

    client = BackendClient(config.backend_url)
    mcp = build_server(config, client)
    try:
        mcp.run(transport="stdio")
    finally:
        # anyio.run() inside mcp.run() has already closed its own event
        # loop by the time we get here, so BackendClient.aclose() (which
        # needs a running loop) cannot be awaited from this synchronous
        # frame. The adapter process exits immediately after this either
        # way, so the loopback httpx connection is torn down by process
        # exit rather than by an explicit close -- there is no persistent
        # resource on the backend side to leak (SS5.2/SS5.6: the adapter
        # holds no state of its own).
        pass


if __name__ == "__main__":
    main()
