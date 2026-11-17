"""Command-line entry point: ``msox2014a-mcp`` / ``python -m msox2014a_mcp``."""

from __future__ import annotations

import argparse
import logging
import os
import sys


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="msox2014a-mcp", description="MCP server for the MSO-X 2014A oscilloscope")
    p.add_argument("--transport", choices=["stdio", "http", "sse"], default="stdio")
    p.add_argument("--stdio", action="store_true", help="shorthand for --transport stdio")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=10940)
    p.add_argument("--resource", help="VISA resource to auto-connect (sets MSOX_RESOURCE); 'SIM' for simulator")
    p.add_argument("--simulate", action="store_true", help="shorthand for --resource SIM")
    p.add_argument("--log-level", default=os.environ.get("MSOX_LOG_LEVEL", "WARNING"))
    args = p.parse_args(argv)

    # stdout is the MCP channel in stdio mode - log to stderr only.
    logging.basicConfig(level=args.log_level.upper(), stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.simulate:
        os.environ["MSOX_RESOURCE"] = "SIM"
    elif args.resource:
        os.environ["MSOX_RESOURCE"] = args.resource

    from .server import mcp

    if args.stdio or args.transport == "stdio":
        mcp.run(transport="stdio", show_banner=False)
    else:
        mcp.run(transport=args.transport, host=args.host, port=args.port, show_banner=False)


if __name__ == "__main__":
    main()
