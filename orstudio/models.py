"""Typed Pydantic schemas for OpenROAD-OmniStudio."""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class PlatformId(str, Enum):
    SKY130HD = "sky130hd"
    SKY130HS = "sky130hs"
    NANGATE45 = "nangate45"
    ASAP7 = "asap7"
    IHP_SG13G2 = "ihp-sg13g2"
    GF180 = "gf180"


class FlowStage(str, Enum):
    SYNTH = "synth"
    FLOORPLAN = "floorplan"
    PLACE = "place"
    CTS = "cts"
    ROUTE = "route"
    FINISH = "finish"


_SAFE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


class DesignSpec(BaseModel):
    """Typed replacement for error-prone GNU Make config.mk variables."""

    design_name: str = Field(default="systolic_4x4", description="Top Verilog module name.")
    platform: PlatformId = Field(default=PlatformId.SKY130HD)
    verilog_files: list[str] = Field(default_factory=lambda: ["rtl/top.v"])
    clock_port: str = Field(default="clk")
    clock_period_ns: float = Field(default=10.0, gt=0.05, le=10000.0)
    core_utilization: int = Field(default=45, ge=5, le=95)
    aspect_ratio: float = Field(default=1.0, ge=0.25, le=4.0)
    core_margin: float = Field(default=2.0, ge=0.0, le=500.0)
    place_density: float = Field(default=0.60, ge=0.1, le=0.98)
    routing_layer_adjustment: float = Field(default=0.20, ge=0.0, le=0.90)
    hold_slack_margin_ns: float = Field(default=0.05, ge=0.0, le=5.0)
    setup_slack_margin_ns: float = Field(default=0.0, ge=0.0, le=5.0)
    verilog_source: str | None = Field(default=None, description="Optional inline RTL for browser/MCP quick synthesis.")

    @field_validator("design_name", "clock_port")
    @classmethod
    def _validate_identifier(cls, val: str) -> str:
        if not _SAFE_NAME_RE.match(val):
            raise ValueError(f"Unsafe identifier '{val}'. Must match ^[A-Za-z_][A-Za-z0-9_]{{0,63}}$.")
        return val

    @field_validator("verilog_files")
    @classmethod
    def _validate_paths(cls, vals: list[str]) -> list[str]:
        bad_tokens = (";", "`", "$(", "|", "&", "\n", "\r", "..")
        for p in vals:
            if not p or any(tok in p for tok in bad_tokens):
                raise ValueError(f"Unsafe Verilog path '{p}'.")
        return vals


class AuditFinding(BaseModel):
    severity: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"]
    rule_id: str
    title: str
    file: str
    line: int | None = None
    evidence: str
    remediation: str


class SandboxOptions(BaseModel):
    image: str = Field(default="openroad/orfs:latest")
    workspace: str
    network_mode: Literal["none", "loopback"] = "none"
    web_port: int | None = Field(default=None, ge=1024, le=65535)
    pids_limit: int = Field(default=512, ge=32, le=8192)
    memory_limit: str = Field(default="4g")
    cpus: float = Field(default=2.0, gt=0.1, le=64.0)
    enable_x11: bool = False  # Off by default: avoids FamilyWild X11 cookie exposure


class RunRequest(BaseModel):
    spec: DesignSpec
    stages: list[FlowStage] = Field(
        default_factory=lambda: [
            FlowStage.SYNTH,
            FlowStage.FLOORPLAN,
            FlowStage.PLACE,
            FlowStage.CTS,
            FlowStage.ROUTE,
            FlowStage.FINISH,
        ]
    )
    prefer_native: bool = True


class RunDiffRequest(BaseModel):
    baseline: dict[str, Any]
    candidate: dict[str, Any]
