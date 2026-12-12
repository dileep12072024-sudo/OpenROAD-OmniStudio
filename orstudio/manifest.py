"""Reproducible signed run manifests for OpenROAD-OmniStudio & Colab runners."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import platform as py_platform
import shutil
import subprocess
from datetime import datetime, timezone
from typing import Any

from . import __version__


def _cmd_version(cmd: list[str]) -> str | None:
    if not shutil.which(cmd[0]):
        return None
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True, timeout=3)
        return out.strip().splitlines()[0][:120]
    except Exception:
        return "installed"


def _canonical_json(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def create_signed_manifest(
    run_id: str,
    spec: dict[str, Any],
    metrics: dict[str, Any],
    signing_key: str,
    runner_kind: str = "analytical_simulator",
    container_digest: str | None = None,
    resource_limits: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a verifiable HMAC-SHA256 signed run manifest covering config, metrics, tools, and limits."""
    body: dict[str, Any] = {
        "schema": "orstudio-manifest-v1",
        "run_id": run_id,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "omnistudio_version": __version__,
        "runner_kind": runner_kind,
        "design_name": spec.get("design_name"),
        "platform": spec.get("platform"),
        "spec_sha256": hashlib.sha256(_canonical_json(spec)).hexdigest(),
        "metrics_sha256": hashlib.sha256(_canonical_json(metrics)).hexdigest(),
        "container_digest": container_digest or "local-sandbox",
        "resource_limits": resource_limits or {"network": "none", "cap_drop": "ALL", "pids_limit": 512, "memory": "4g", "cpus": 2},
        "environment": {
            "os": py_platform.platform(),
            "python": py_platform.python_version(),
            "openroad_version": _cmd_version(["openroad", "-version"]),
            "yosys_version": _cmd_version(["yosys", "-V"]),
        },
    }
    sig = hmac.new(signing_key.encode("utf-8"), _canonical_json(body), hashlib.sha256).hexdigest()
    return {"manifest": body, "hmac_sha256": sig}


def verify_signed_manifest(signed: dict[str, Any], signing_key: str) -> bool:
    """Verify HMAC-SHA256 signature of a run manifest in constant time."""
    body = signed.get("manifest")
    sig = str(signed.get("hmac_sha256") or "")
    if not isinstance(body, dict) or not sig:
        return False
    expected = hmac.new(signing_key.encode("utf-8"), _canonical_json(body), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)
