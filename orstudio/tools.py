"""Unified 9-tool registry for OpenROAD-OmniStudio across MCP, REST, WebSocket, OpenAI, and CLI."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, Field

from .auditor import audit_directory
from .compiler import generate_orfs_bundle, run_flow
from .models import DesignSpec, RunDiffRequest, RunRequest, SandboxOptions
from .sandbox import build_sandbox_command, detect_container_engine, generate_session_token


class _EmptyArgs(BaseModel):
    pass


class _AuditArgs(BaseModel):
    path: str = Field(description="Path to ORFS directory or user design workspace to audit.")


class _RunArgs(RunRequest):
    workdir: str | None = Field(default=None, description="Optional directory to emit generated config.mk / SDC files.")


class _DiagnoseArgs(BaseModel):
    spec: DesignSpec
    metrics: dict[str, Any] = Field(default_factory=dict)


class _SandboxPreviewArgs(SandboxOptions):
    inner_cmd: list[str] = Field(default_factory=lambda: ["make", "synth"])


class ORToolRegistry:
    """Single source of truth for OpenROAD-OmniStudio AI Agent tools."""

    def __init__(self) -> None:
        self._specs: dict[str, tuple[str, type[BaseModel], Callable[[Any], dict[str, Any]]]] = {}
        self._register_all()

    def _add(self, name: str, desc: str, model_cls: type[BaseModel], fn: Callable[[Any], dict[str, Any]]) -> None:
        self._specs[name] = (desc, model_cls, fn)

    def _register_all(self) -> None:
        self._add("or_doctor", "Inspect local OpenROAD, Yosys, Docker/Podman, and cloudflared availability.", _EmptyArgs, lambda _: self._doctor())
        self._add("or_validate_design", "Validate DesignSpec parameters and check ORFS pitfalls before synthesis.", DesignSpec, lambda a: {"ok": True, "action": "or_validate_design", "spec": a.model_dump(), "warnings": self._design_warnings(a)})
        self._add("or_security_audit", "Scan ORFS scripts, Tcl, SDC, and config.mk for shell injection, X11 leaks, and flow bugs.", _AuditArgs, lambda a: audit_directory(Path(a.path)))
        self._add("or_generate_orfs_bundle", "Compile typed DesignSpec into clean config.mk, constraints.sdc, and fastroute_omni.tcl.", DesignSpec, lambda a: {"ok": True, "action": "or_generate_orfs_bundle", "files": generate_orfs_bundle(a)})
        self._add("or_run_flow", "Execute OpenROAD RTL-to-GDS stages (native OpenROAD if present, else analytical simulator).", _RunArgs, lambda a: run_flow(a.spec, a.stages, a.prefer_native, Path(a.workdir) if a.workdir else None))
        self._add("or_diagnose_timing", "Diagnose setup/hold Slack bottlenecks (including rsz hold-vs-setup rollback #12584) and suggest fixes.", _DiagnoseArgs, lambda a: self._diagnose_timing(a.spec, a.metrics))
        self._add("or_diagnose_routing", "Diagnose routing congestion and ORFS #4900 FASTROUTE_TCL overrides with actionable Tcl.", _DiagnoseArgs, lambda a: self._diagnose_routing(a.spec, a.metrics))
        self._add("or_compare_runs", "Compare QoR metrics between two flow runs (WNS, area, power, congestion, DRC).", RunDiffRequest, lambda a: self._compare_runs(a.baseline, a.candidate))
        self._add("or_sandbox_preview", "Generate a hardened non-privileged --network=none container command replacing ORFS docker_shell.", _SandboxPreviewArgs, lambda a: {"ok": True, "action": "or_sandbox_preview", "command": build_sandbox_command(a, a.inner_cmd, engine=detect_container_engine() or "docker")})

    @staticmethod
    def _doctor() -> dict[str, Any]:
        return {
            "ok": True,
            "tools": {
                "openroad": shutil.which("openroad") is not None,
                "yosys": shutil.which("yosys") is not None,
                "docker": shutil.which("docker") is not None,
                "podman": shutil.which("podman") is not None,
                "cloudflared": shutil.which("cloudflared") is not None,
            },
            "container_engine": detect_container_engine(),
            "session_token_example": generate_session_token(),
        }

    @staticmethod
    def _design_warnings(spec: DesignSpec) -> list[str]:
        warnings: list[str] = []
        if spec.place_density > 0.85:
            warnings.append("High PLACE_DENSITY (>0.85) risks detailed-routing congestion.")
        if spec.routing_layer_adjustment > 0.45:
            warnings.append("Aggressive routing_layer_adjustment (>0.45) limits track capacity; OmniStudio wires FASTROUTE_TCL explicitly to avoid ORFS #4900.")
        if spec.clock_period_ns < 2.0 and spec.platform.value == "sky130hd":
            warnings.append("Tight clock period (<2ns) on sky130hd may require lower core_utilization or ASAP7.")
        return warnings

    @staticmethod
    def _diagnose_timing(spec: DesignSpec, metrics: dict[str, Any]) -> dict[str, Any]:
        wns = metrics.get("wns_ns")
        if wns is None:
            wns = run_flow(spec, [], prefer_native=False)["metrics"]["wns_ns"]
        advice: list[str] = []
        if wns < 0:
            advice.append(f"Setup violation (WNS={wns}ns): relax clock_period_ns from {spec.clock_period_ns}ns toward {round(spec.clock_period_ns - wns + 0.4, 2)}ns or add pipeline registers.")
            advice.append("Watch ORFS/OpenROAD #12584: ensure hold repair does not veto slack gains unnecessarily; balance setup_slack_margin_ns.")
        else:
            advice.append(f"Timing clean (WNS=+{wns}ns). Safe margin available for higher clock frequency or lower core utilization.")
        return {"ok": True, "action": "or_diagnose_timing", "wns_ns": wns, "recommendations": advice}

    @staticmethod
    def _diagnose_routing(spec: DesignSpec, metrics: dict[str, Any]) -> dict[str, Any]:
        cong = metrics.get("congestion_pct")
        if cong is None:
            cong = run_flow(spec, [], prefer_native=False)["metrics"]["congestion_pct"]
        advice: list[str] = [
            f"Explicit fastroute_omni.tcl enforces set_global_routing_layer_adjustment * {spec.routing_layer_adjustment:.2f} (prevents silent #4900 override).",
        ]
        if cong > 75.0:
            advice.append(f"Congestion high ({cong}%): reduce place_density below {max(0.40, round(spec.place_density - 0.12, 2))} or core_utilization.")
        else:
            advice.append(f"Routing headroom healthy ({cong}% estimated congestion).")
        return {"ok": True, "action": "or_diagnose_routing", "congestion_pct": cong, "recommendations": advice}

    @staticmethod
    def _compare_runs(baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
        keys = ("wns_ns", "tns_ns", "die_area_um2", "total_power_mw", "congestion_pct", "drc_violations")
        deltas: dict[str, Any] = {}
        for k in keys:
            b, c = baseline.get(k), candidate.get(k)
            if isinstance(b, (int, float)) and isinstance(c, (int, float)):
                deltas[k] = round(c - b, 4)
        return {"ok": True, "action": "or_compare_runs", "deltas": deltas}

    def list_tool_names(self) -> list[str]:
        return list(self._specs.keys())

    def invoke(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        if name not in self._specs:
            return {"ok": False, "action": name, "error": "unknown_tool", "summary": f"Unknown tool '{name}'."}
        _, model_cls, handler = self._specs[name]
        try:
            parsed = model_cls.model_validate(arguments or {})
            return handler(parsed)
        except Exception as exc:
            return {"ok": False, "action": name, "error": type(exc).__name__, "summary": str(exc)}

    def export_openai_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": model_cls.model_json_schema(),
                },
            }
            for name, (desc, model_cls, _) in self._specs.items()
        ]
