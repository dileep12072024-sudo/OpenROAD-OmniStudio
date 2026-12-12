"""Hardened container command builder implementing strong isolation locks and unique session tokens."""

from __future__ import annotations

import os
import secrets
import shutil
from pathlib import Path

from .models import SandboxOptions


def generate_session_token() -> str:
    """Cryptographically strong per-session token for Web GUI / remote compute authentication."""
    return secrets.token_hex(24)


def detect_container_engine() -> str | None:
    """Detect docker or podman cleanly without failing outside containers."""
    for eng in ("docker", "podman"):
        if shutil.which(eng):
            return eng
    return None


def build_sandbox_command(opts: SandboxOptions, inner_cmd: list[str], engine: str = "docker") -> list[str]:
    """Build a hardened, non-privileged, injection-safe container invocation.

    Fixes ORFS docker_shell weaknesses:
    - No `--privileged` and no `--network host` (`--network none` default)
    - Explicit `--cap-drop=ALL` + `--security-opt=no-new-privileges`
    - Bounded `--pids-limit`, `--memory`, `--cpus`
    - No host X11 / FamilyWild cookie mount unless `enable_x11=True`
    - Passes `inner_cmd` safely via positional `-- "$@"` (zero $CMD_STR interpolation)
    """
    if not inner_cmd:
        raise ValueError("inner_cmd must not be empty.")

    ws = str(Path(opts.workspace).resolve())
    cmd: list[str] = [
        engine,
        "run",
        "--rm",
        "--init",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        f"--pids-limit={opts.pids_limit}",
        f"--memory={opts.memory_limit}",
        f"--cpus={opts.cpus}",
    ]

    if os.name != "nt" and hasattr(os, "getuid"):
        cmd.extend(["--user", f"{os.getuid()}:{os.getgid()}"])

    if opts.network_mode == "none":
        cmd.append("--network=none")
    elif opts.web_port is not None:
        # Restrict Web GUI port binding strictly to localhost loopback
        cmd.extend(["-p", f"127.0.0.1:{opts.web_port}:{opts.web_port}"])

    cmd.extend([
        "-e", "FLOW_HOME=/OpenROAD-flow-scripts/flow",
        "-e", "WORK_HOME=/work",
        "-e", "HOME=/tmp/orstudio-home",
        "-v", f"{ws}:/work:rw",
        opts.image,
        "bash",
        "-euo",
        "pipefail",
        "-c",
        'mkdir -p /tmp/orstudio-home && cd "${FLOW_HOME:-/work}" && exec "$@"',
        "--",
        *inner_cmd,
    ])
    return cmd
