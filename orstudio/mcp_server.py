"""MCP Server for OpenROAD-OmniStudio (supports mcp 2.x MCPServer and 1.x FastMCP)."""

from __future__ import annotations

import json
from typing import Any

from .models import DesignSpec, FlowStage
from .tools import ORToolRegistry

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore


def _compact(data: dict[str, Any]) -> str:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


def create_mcp_server() -> tuple[MCPServer, ORToolRegistry]:
    registry = ORToolRegistry()
    mcp = MCPServer(
        "openroad-omnistudio",
        instructions="AI-native OpenROAD RTL-to-GDS workbench, sandbox builder, and static security auditor.",
    )

    @mcp.tool()
    def or_doctor() -> str:
        """Inspect OpenROAD, Yosys, Docker/Podman, and cloudflared availability."""
        return _compact(registry.invoke("or_doctor"))

    @mcp.tool()
    def or_validate_design(spec: DesignSpec) -> str:
        """Validate typed DesignSpec inputs against safety and ORFS constraints."""
        return _compact(registry.invoke("or_validate_design", spec.model_dump()))

    @mcp.tool()
    def or_security_audit(path: str) -> str:
        """Audit an ORFS/design directory for shell injection, X11 exposure, and flow traps."""
        return _compact(registry.invoke("or_security_audit", {"path": path}))

    @mcp.tool()
    def or_generate_orfs_bundle(spec: DesignSpec) -> str:
        """Compile DesignSpec into config.mk, constraints.sdc, and fastroute_omni.tcl."""
        return _compact(registry.invoke("or_generate_orfs_bundle", spec.model_dump()))

    @mcp.tool()
    def or_run_flow(spec: DesignSpec, stages: list[FlowStage] | None = None, prefer_native: bool = True, workdir: str | None = None) -> str:
        """Execute OpenROAD flow stages cleanly."""
        args: dict[str, Any] = {"spec": spec.model_dump(), "prefer_native": prefer_native, "workdir": workdir}
        if stages is not None:
            args["stages"] = [s.value for s in stages]
        return _compact(registry.invoke("or_run_flow", args))

    @mcp.tool()
    def or_diagnose_timing(spec: DesignSpec, metrics: dict[str, Any] | None = None) -> str:
        """Diagnose setup/hold slack conflicts."""
        return _compact(registry.invoke("or_diagnose_timing", {"spec": spec.model_dump(), "metrics": metrics or {}}))

    @mcp.tool()
    def or_diagnose_routing(spec: DesignSpec, metrics: dict[str, Any] | None = None) -> str:
        """Diagnose routing congestion and FASTROUTE_TCL overrides."""
        return _compact(registry.invoke("or_diagnose_routing", {"spec": spec.model_dump(), "metrics": metrics or {}}))

    @mcp.tool()
    def or_compare_runs(baseline: dict[str, Any], candidate: dict[str, Any]) -> str:
        """Compare QoR metrics between two flow runs."""
        return _compact(registry.invoke("or_compare_runs", {"baseline": baseline, "candidate": candidate}))

    @mcp.tool()
    def or_sandbox_preview(workspace: str, image: str = "openroad/orfs:latest", inner_cmd: list[str] | None = None) -> str:
        """Preview hardened --network=none container command."""
        return _compact(registry.invoke("or_sandbox_preview", {"workspace": workspace, "image": image, "inner_cmd": inner_cmd or ["make", "synth"]}))

    return mcp, registry
