"""Static security & configuration footgun auditor for OpenROAD / ORFS designs and launchers."""

from __future__ import annotations

import re
from pathlib import Path

from .models import AuditFinding


def audit_directory(target_dir: Path) -> dict[str, object]:
    """Scan a directory of ORFS scripts, Makefiles, Tcl, and SDC files for security and flow traps."""
    findings: list[AuditFinding] = []
    files_scanned = 0
    if not target_dir.exists():
        return {"ok": False, "error": f"Path not found: {target_dir}", "findings": []}

    skip_dirs = {".git", "__pycache__", "node_modules", ".venv"}
    for path in sorted(target_dir.rglob("*")):
        if not path.is_file() or any(part in skip_dirs for part in path.parts):
            continue
        if path.suffix not in {".mk", ".tcl", ".sdc", ".sh", ""} and path.name not in {"Makefile", "docker_shell"}:
            continue
        if path.stat().st_size > 1_000_000:
            continue
        files_scanned += 1
        rel = str(path.relative_to(target_dir))
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue

        text = "\n".join(lines)
        for lineno, line in enumerate(lines, start=1):
            if line.strip().startswith("#"):
                continue
            # 1. Shell command string interpolation inside container wrappers
            if re.search(r"bash\s+-c\s+.*(\$CMD_STR|\$\{CMD_ARGS\[\*\]\})", line) or re.search(r'CMD_STR="\$\{CMD_ARGS\[\*\]\}"', line):
                findings.append(
                    AuditFinding(
                        severity="HIGH",
                        rule_id="ORFS-SEC-001",
                        title="Unquoted shell command string interpolation in container wrapper",
                        file=rel,
                        line=lineno,
                        evidence=line.strip(),
                        remediation='Pass commands via positional arguments (`bash -c \'...\' -- "$@"`) instead of flattening CMD_ARGS into $CMD_STR.',
                    )
                )
            # 2. Container host-network / privileged escape surfaces
            if re.search(r"--network\s+host\b|--net=host\b", line):
                findings.append(
                    AuditFinding(
                        severity="HIGH",
                        rule_id="ORFS-SEC-002",
                        title="Container uses --network host (bypasses network isolation)",
                        file=rel,
                        line=lineno,
                        evidence=line.strip(),
                        remediation="Use `--network=none` for RTL-to-GDS compute or bind explicit loopback ports (`127.0.0.1:<port>`) only for Web GUI.",
                    )
                )
            if "--privileged" in line:
                findings.append(
                    AuditFinding(
                        severity="CRITICAL",
                        rule_id="ORFS-SEC-003",
                        title="Container requests --privileged mode",
                        file=rel,
                        line=lineno,
                        evidence=line.strip(),
                        remediation="Drop `--privileged`; rootless userns-keep-id and EDA workloads need zero host kernel capabilities (`--cap-drop=ALL`).",
                    )
                )
            if re.search(r"sed\s+-e\s+['\"]s/\^\.\.\.\./ffff/['\"]", line):
                findings.append(
                    AuditFinding(
                        severity="HIGH",
                        rule_id="ORFS-SEC-004",
                        title="Wildcard X11 cookie (FamilyWild 0xffff) exposed into container",
                        file=rel,
                        line=lineno,
                        evidence=line.strip(),
                        remediation="Prefer headless execution or token-protected `openroad/web`; make X11 forwarding strictly opt-in (`--x11`).",
                    )
                )
            if "--pids-limit" in line and "-1" in line:
                findings.append(
                    AuditFinding(
                        severity="MEDIUM",
                        rule_id="ORFS-SEC-005",
                        title="Unlimited container PID limit (--pids-limit -1)",
                        file=rel,
                        line=lineno,
                        evidence=line.strip(),
                        remediation="Set a bounded default (e.g., `--pids-limit 512`) to stop runaway fork loops while allowing parallel threads.",
                    )
                )
            # 3. Tcl / Make untrusted code execution in design configs
            if path.suffix in {".tcl", ".sdc"} and re.search(r"(^|[\s;\[])exec\s+", line) and not line.strip().startswith("#"):
                findings.append(
                    AuditFinding(
                        severity="HIGH",
                        rule_id="ORFS-SEC-006",
                        title="OS command execution (`exec`) inside Tcl/SDC design script",
                        file=rel,
                        line=lineno,
                        evidence=line.strip(),
                        remediation="Inspect third-party Tcl/SDC files before running; execute untrusted designs only in `--network=none` sandbox.",
                    )
                )
            if path.suffix in {".mk", ""} and "$(shell " in line and not line.strip().startswith("#"):
                findings.append(
                    AuditFinding(
                        severity="MEDIUM",
                        rule_id="ORFS-SEC-007",
                        title="Makefile $(shell ...) subcommand evaluation in design config",
                        file=rel,
                        line=lineno,
                        evidence=line.strip(),
                        remediation="Avoid $(shell ...) inside untrusted config.mk files; use declarative YAML via OpenROAD-OmniStudio.",
                    )
                )

        # 4. Known ORFS flow correctness traps (#4940, #4900)
        if path.name == "config.mk":
            if "PLATFORM" not in text:
                findings.append(
                    AuditFinding(
                        severity="MEDIUM",
                        rule_id="ORFS-UX-4940",
                        title="config.mk omits explicit PLATFORM variable (fails under docker_shell #4940)",
                        file=rel,
                        line=1,
                        evidence="Missing `export PLATFORM = ...`",
                        remediation="Set `export PLATFORM` explicitly or generate via `orstudio` typed DesignSpec.",
                    )
                )
            if "ROUTING_LAYER_ADJUSTMENT" in text and "FASTROUTE_TCL" in text:
                findings.append(
                    AuditFinding(
                        severity="MEDIUM",
                        rule_id="ORFS-QOR-4900",
                        title="ROUTING_LAYER_ADJUSTMENT paired with custom FASTROUTE_TCL (ignored #4900)",
                        file=rel,
                        line=1,
                        evidence="Both ROUTING_LAYER_ADJUSTMENT and FASTROUTE_TCL defined",
                        remediation="Apply layer adjustments directly inside FASTROUTE_TCL or let OmniStudio synthesize the fastroute script.",
                    )
                )

    summary_counts: dict[str, int] = {}
    for f in findings:
        summary_counts[f.severity] = summary_counts.get(f.severity, 0) + 1

    return {
        "ok": True,
        "target": str(target_dir),
        "files_scanned": files_scanned,
        "finding_count": len(findings),
        "severity_counts": summary_counts,
        "findings": [f.model_dump() for f in findings],
    }
