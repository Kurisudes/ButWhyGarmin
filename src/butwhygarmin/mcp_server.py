"""
mcp_server.py

Optional Model Context Protocol (MCP) server exposing ButWhyGarmin's shared
domain tools (`butwhygarmin.tools`) over stdio or Streamable HTTP.

This lets external MCP clients (Antigravity, Claude Desktop, Cursor, etc.)
query your local Garmin SQLite database and manage Coach Memory without
duplicating any business logic.

Requires the optional `mcp` package:
    pip install -e ".[mcp]"

Run (stdio, default for local MCP clients):
    python -m butwhygarmin.mcp_server

Run (Streamable HTTP, e.g. on a NAS over Tailscale):
    python -m butwhygarmin.mcp_server --transport streamable-http --host 127.0.0.1 --port 8766
"""

import argparse
import sys

from dotenv import load_dotenv

from butwhygarmin import db_setup
from butwhygarmin.tools import ToolSession


def create_mcp_server(db_path: str = db_setup.DB_PATH):
    """Build an MCP server wrapping the shared `ToolSession` (supports mcp 2.x and 1.x)."""
    try:
        from mcp.server.mcpserver import MCPServer as ServerCls
    except ImportError:
        try:
            from mcp.server.fastmcp import FastMCP as ServerCls
        except ImportError as exc:
            raise RuntimeError(
                "The optional `mcp` package is required to run the MCP server. "
                'Install it with: pip install -e ".[mcp]"'
            ) from exc

    db_setup.init_db(db_path)
    mcp = ServerCls("ButWhyGarmin")

    @mcp.tool()
    def get_garmin_metrics(
        days: int = 7,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> str:
        """Query daily Garmin wellness metrics (HR, HRV, sleep, Body Battery, stress, steps, calories, VO2 Max)."""
        return ToolSession(db_path).get_garmin_metrics(days=days, start_date=start_date, end_date=end_date)

    @mcp.tool()
    def get_activities(
        limit: int = 10,
        sport: str | None = None,
        days: int | None = None,
    ) -> str:
        """Query logged Garmin workouts/activities with optional sport and day lookback filters."""
        return ToolSession(db_path).get_activities(limit=limit, sport=sport, days=days)

    @mcp.tool()
    def get_race_predictions_and_prs() -> str:
        """Query Garmin rolling race predictions (5K/10K/Half/Marathon) and personal records."""
        return ToolSession(db_path).get_race_predictions_and_prs()

    @mcp.tool()
    def get_upcoming_events(include_past: bool = False) -> str:
        """Query scheduled races and calendar events synced from Garmin Connect."""
        return ToolSession(db_path).get_upcoming_events(include_past=include_past)

    @mcp.tool()
    def get_device_info() -> str:
        """Query the synced Garmin watch model and supported capabilities."""
        return ToolSession(db_path).get_device_info()

    @mcp.tool()
    def list_memories() -> str:
        """List all active saved personal memories with their IDs and categories."""
        return ToolSession(db_path).list_memories()

    @mcp.tool()
    def save_memory(
        fact: str,
        category: str = "general",
        expires_in_days: int | None = None,
    ) -> str:
        """Save a durable personal fact, goal, injury, schedule, or preference."""
        return ToolSession(db_path, memory_source="auto").save_memory(
            fact=fact, category=category, expires_in_days=expires_in_days
        )

    @mcp.tool()
    def update_memory(
        memory_id: int,
        fact: str,
        category: str | None = None,
        expires_in_days: int | None = None,
    ) -> str:
        """Update an existing personal memory by ID."""
        return ToolSession(db_path, memory_source="auto").update_memory(
            memory_id=memory_id, fact=fact, category=category, expires_in_days=expires_in_days
        )

    @mcp.tool()
    def delete_memory(memory_id: int) -> str:
        """Delete an existing personal memory by ID."""
        return ToolSession(db_path).delete_memory(memory_id=memory_id)

    return mcp


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Run the ButWhyGarmin MCP server.")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="MCP transport protocol (default: stdio)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host (for streamable-http)")
    parser.add_argument("--port", type=int, default=8766, help="HTTP port (for streamable-http)")
    args = parser.parse_args(argv)

    server = create_mcp_server()
    if args.transport == "streamable-http":
        server.run(transport=args.transport, host=args.host, port=args.port)
    else:
        server.run(transport=args.transport)
    return 0


if __name__ == "__main__":
    sys.exit(main())
