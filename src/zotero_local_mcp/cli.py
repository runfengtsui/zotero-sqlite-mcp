"""Command line entry point for zotero-sqlite-mcp."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

from zotero_local_mcp import __version__
from zotero_local_mcp.server import DATA_DIR, mcp


def _default_data_dir_help() -> str:
    return DATA_DIR


def cmd_serve(args: argparse.Namespace) -> int:
    """Run the MCP server over stdio."""
    mcp.run()
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    """Print a WorkBuddy MCP config entry using the installed command."""
    command = shutil.which("zotero-sqlite-mcp") or os.path.join(
        os.path.dirname(os.path.dirname(sys.executable)), "bin", "zotero-sqlite-mcp"
    )
    if not os.path.isfile(command) and not shutil.which(command):
        command = "zotero-sqlite-mcp"
    entry = {
        "mcpServers": {
            "zotero": {
                "command": command,
                "args": ["serve"],
                "env": {"ZOTERO_DATA_DIR": args.data_dir or _default_data_dir_help()},
            }
        }
    }
    print("Merge this entry into your MCP client config's mcpServers:")
    print(json.dumps(entry, indent=2, ensure_ascii=False))
    print("\nCommand resolved to:", command)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Print resolved paths and available PDF engines."""
    import importlib.util

    engines = []
    if importlib.util.find_spec("pdf_inspector"):
        engines.append("pdf-inspector")
    if importlib.util.find_spec("pymupdf"):
        engines.append("pymupdf")
    print(f"Zotero data dir: {DATA_DIR}")
    print(f"Database: {os.path.join(DATA_DIR, 'zotero.sqlite')}")
    print(f"Database exists: {os.path.isfile(os.path.join(DATA_DIR, 'zotero.sqlite'))}")
    print(f"PDF engines: {', '.join(engines) if engines else 'none'}")
    print(f"Version: {__version__}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zotero-sqlite-mcp",
        description="Read-only MCP server for your local Zotero library.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="Run the MCP server over stdio (default)")
    serve.set_defaults(func=cmd_serve)

    setup = sub.add_parser("setup", help="Print an MCP config entry for WorkBuddy")
    setup.add_argument("--data-dir", help="Zotero data directory to write into the config")
    setup.set_defaults(func=cmd_setup)

    status = sub.add_parser("status", help="Show resolved paths and available engines")
    status.set_defaults(func=cmd_status)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if not getattr(args, "command", None):
        args = parser.parse_args(["serve"] + sys.argv[1:])
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
