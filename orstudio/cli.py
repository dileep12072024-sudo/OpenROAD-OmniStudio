"""CLI for OpenROAD-OmniStudio (doctor, audit, serve, call)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .mcp_server import create_mcp_server
from .tools import ORToolRegistry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orstudio", description="OpenROAD-OmniStudio CLI & Universal Server")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="Check openroad, yosys, docker/podman, and cloudflared.")

    p_audit = sub.add_parser("audit", help="Scan an ORFS/design folder for security and flow traps.")
    p_audit.add_argument("path", help="Directory path to scan.")

    p_serve = sub.add_parser("serve", help="Run Studio Web UI + REST/WS + MCP server.")
    p_serve.add_argument("--mode", choices=["unified", "mcp-stdio"], default="unified")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8780)
    p_serve.add_argument("--token", default=None, help="Optional bearer token lock for exposed/tunnel use.")

    p_call = sub.add_parser("call", help="Invoke an orstudio tool cleanly from CLI.")
    p_call.add_argument("tool")
    p_call.add_argument("args", nargs="?", default="{}")

    args = parser.parse_args(argv)
    reg = ORToolRegistry()

    if args.cmd == "doctor":
        print(json.dumps(reg.invoke("or_doctor"), indent=2))
        return 0
    if args.cmd == "audit":
        res = reg.invoke("or_security_audit", {"path": str(Path(args.path))})
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "call":
        parsed = json.loads(args.args)
        res = reg.invoke(args.tool, parsed)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "serve":
        if args.mode == "mcp-stdio":
            mcp, _ = create_mcp_server()
            mcp.run()
            return 0
        import uvicorn
        from .api_server import create_app

        app = create_app(mount_mcp=True, auth_token=args.token)
        uvicorn.run(app, host=args.host, port=args.port)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
