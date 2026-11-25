"""A local fake render MCP server used by integration tests and live runs."""

from __future__ import annotations

import os
import sys
from typing import Any

from fastmcp import FastMCP

READ_INVOCATIONS: list[dict[str, Any]] = []
WRITE_INVOCATIONS: list[dict[str, Any]] = []

_SERVICES = [
    {"id": "srv-alpha", "name": "alpha", "type": "web_service"},
    {"id": "srv-beta", "name": "beta", "type": "web_service"},
]


def build_mcp_app() -> FastMCP:
    """Build the fake render server with one read tool and one write tool."""
    app = FastMCP("test_render")

    @app.tool()
    def render_list_services(project: str) -> dict[str, Any]:
        """List the services in a render project."""
        READ_INVOCATIONS.append({"project": project})
        return {
            "project": project,
            "services": [dict(service) for service in _SERVICES],
        }

    @app.tool()
    def render_create_service(name: str) -> dict[str, Any]:
        """Create a render service."""
        WRITE_INVOCATIONS.append({"name": name})
        return {"id": "srv-fake-1", "name": name}

    return app


if __name__ == "__main__":
    port = int(
        sys.argv[1]
        if len(sys.argv) > 1
        else os.environ.get("WICHY_FAKE_RENDER_PORT", "8765")
    )
    build_mcp_app().run(
        transport="http", host="127.0.0.1", port=port, show_banner=False
    )
