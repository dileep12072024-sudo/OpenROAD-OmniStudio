#!/usr/bin/env python3
"""OpenROAD-OmniStudio Persistent Cloud Runner (Colab / Kaggle / Linux).

Connect once in a blank Google Colab (https://colab.new) or Kaggle notebook:
    !curl -fsSL https://openroad-omnistudio.dileep12072024.workers.dev/runner.py -o r.py && python3 r.py "<RUNNER_KEY>"
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_API_BASE = "https://openroad-omnistudio.dileep12072024.workers.dev"
UA = {"User-Agent": "OpenROAD-OmniStudio-Runner/1.0"}
_RUNNER_STATUS = {"msg": "Connecting..."}


def detect_env() -> tuple[str, Path, bool]:
    is_kaggle = Path("/kaggle/working").exists()
    is_colab = Path("/content").exists() and not is_kaggle
    label = "Kaggle" if is_kaggle else ("Google Colab" if is_colab else "Linux Runner")
    work_root = Path("/kaggle/working" if is_kaggle else ("/content" if is_colab else "/tmp"))
    return label, work_root, is_colab


def get_hw_summary() -> tuple[int, float]:
    cpus = os.cpu_count() or 2
    ram_gb = 0.0
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                kb = int(line.split()[1])
                ram_gb = round(kb / (1024 * 1024), 1)
                break
    except Exception:
        pass
    return cpus, ram_gb


def ensure_orfs_and_pkg(orfs_root: Path) -> None:
    if not (orfs_root / "rootfs/OpenROAD-flow-scripts/flow/Makefile").exists():
        print("[setup] Installing isolated OpenROAD-flow-scripts toolchain (first run only)...", flush=True)
        subprocess.run(
            ["bash", "-c", "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq skopeo umoci bubblewrap zstd >/dev/null"],
            check=True,
        )
        orfs_root.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "bash",
                "-c",
                f"skopeo copy --override-os linux --override-arch amd64 docker://openroad/orfs:latest oci:{orfs_root}/oci:latest && umoci unpack --rootless --image {orfs_root}/oci:latest {orfs_root} && rm -rf {orfs_root}/oci",
            ],
            check=True,
        )
    try:
        import orstudio  # noqa: F401
    except ImportError:
        print("[setup] Installing orstudio runtime helper...", flush=True)
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "git+https://github.com/dileep12072024-sudo/OpenROAD-OmniStudio.git"],
            check=True,
        )


def req_json(url: str, payload: dict | None = None, token: str | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json", **UA}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_job(base: str, job_payload: dict, work_root: Path, orfs_root: Path, env_label: str) -> None:
    from orstudio.compiler import (
        _bwrap_supports_unshare_net,
        build_bwrap_orfs_command,
        extract_orfs_raw_outputs,
        generate_orfs_bundle,
        package_artifact_zip,
        package_checkpoint_tar,
        parse_orfs_metrics,
        restore_checkpoint_tar,
    )
    from orstudio.models import DesignSpec, FlowStage

    job_id = job_payload["job_id"]
    upload_token = job_payload["upload_token"]
    spec_obj = DesignSpec.model_validate(job_payload["spec"])
    done_stages = set(job_payload.get("completed_stages") or [])

    workdir = work_root / "orstudio_jobs" / job_id
    workdir.mkdir(parents=True, exist_ok=True)
    for rel_name, content in generate_orfs_bundle(spec_obj).items():
        out = workdir / rel_name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(content, encoding="utf-8")

    if job_payload.get("has_checkpoint"):
        print(f"[job {job_id}] Restoring saved stage checkpoint...", flush=True)
        req_ck = urllib.request.Request(f"{base}/v1/jobs/{job_id}/checkpoint.tar.gz", headers=UA)
        with urllib.request.urlopen(req_ck, timeout=60) as rc:
            restore_checkpoint_tar(workdir, base64.b64encode(rc.read()).decode("ascii"))

    print(f"[job {job_id}] Starting {spec_obj.design_name} on {spec_obj.platform.value}...", flush=True)
    rootfs = orfs_root / "rootfs"
    use_net_ns = _bwrap_supports_unshare_net()
    all_stages = list(FlowStage)

    for idx, st in enumerate(all_stages, 1):
        if st.value in done_stages:
            print(f"  [{idx}/6] {st.value}: already completed in checkpoint", flush=True)
            continue
        _RUNNER_STATUS["msg"] = f"Running {st.value} ({idx}/6)..."
        print(f"  [{idx}/6] Running {st.value}...", flush=True)
        cmd = build_bwrap_orfs_command(rootfs, workdir, make_target=st.value, unshare_net=use_net_ns)
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=900)
        if proc.returncode != 0:
            err_tail = proc.stdout[-1200:]
            print(err_tail, flush=True)
            req_json(
                f"{base}/v1/jobs/{job_id}/progress",
                {"current_stage": f"failed:{st.value}", "error": err_tail},
                token=upload_token,
            )
            return

        done_stages.add(st.value)
        metrics_now = parse_orfs_metrics(workdir, spec_obj)
        raw_now = extract_orfs_raw_outputs(workdir, spec_obj, all_stages)
        ckpt = package_checkpoint_tar(workdir) if st != FlowStage.FINISH else None
        req_json(
            f"{base}/v1/jobs/{job_id}/progress",
            {
                "current_stage": st.value,
                "metrics": metrics_now,
                "stages": raw_now["stages"],
                "report_images": raw_now["report_images"] if st == FlowStage.FINISH else {},
                "raw_reports": raw_now["raw_reports"],
                "checkpoint_b64": ckpt,
            },
            token=upload_token,
        )

    final_metrics = parse_orfs_metrics(workdir, spec_obj)
    final_raw = extract_orfs_raw_outputs(workdir, spec_obj, all_stages)
    zip_b64 = package_artifact_zip(workdir, spec_obj)
    runner_kind = "kaggle_bwrap_orfs" if env_label == "Kaggle" else "google_colab_bwrap_orfs"
    req_json(
        f"{base}/v1/jobs/{job_id}/report",
        {
            "runner_kind": runner_kind,
            "container_digest": "openroad/orfs:latest",
            "metrics": final_metrics,
            "stages": final_raw["stages"],
            "report_images": final_raw["report_images"],
            "raw_reports": final_raw["raw_reports"],
            "artifact_bundle_b64": zip_b64,
        },
        token=upload_token,
    )
    print(f"[job {job_id}] Completed! Layout renders, timing reports & GDSII sent to browser.", flush=True)
    shutil.rmtree(workdir, ignore_errors=True)


def main() -> None:
    pos_args = [a for a in sys.argv[1:] if not a.startswith("--")]
    once = "--once" in sys.argv[1:]
    raw_key = pos_args[0].strip() if len(pos_args) > 0 else os.environ.get("RUNNER_KEY", "").strip()
    if not raw_key or "." not in raw_key:
        raw_key = input("Paste Runner Key from OpenROAD-OmniStudio: ").strip()
    if "." not in raw_key:
        print("Invalid Runner Key. Expected <runner_id>.<runner_token>.", file=sys.stderr)
        sys.exit(2)

    runner_id, runner_token = raw_key.split(".", 1)
    base = (pos_args[1] if len(pos_args) > 1 else os.environ.get("API_BASE", DEFAULT_API_BASE)).rstrip("/")
    env_label, work_root, _ = detect_env()
    cpus, ram_gb = get_hw_summary()
    orfs_root = Path("/opt/orfs_bundle")

    print(f"[runner] Connected ({env_label} · {cpus} CPU · {ram_gb} GB RAM) -> {base}", flush=True)

    stop_hb = threading.Event()

    def heartbeat_loop() -> None:
        while not stop_hb.wait(10.0):
            try:
                req_json(
                    f"{base}/v1/runners/{runner_id}/poll",
                    {
                        "env_label": env_label,
                        "cpus": cpus,
                        "ram_gb": ram_gb,
                        "status_msg": _RUNNER_STATUS["msg"],
                        "heartbeat_only": True,
                    },
                    token=runner_token,
                )
            except Exception:
                pass

    queued_job = None
    _RUNNER_STATUS["msg"] = "Installing OpenROAD toolchain (first run ~90s)..."
    try:
        first_res = req_json(
            f"{base}/v1/runners/{runner_id}/poll",
            {"env_label": env_label, "cpus": cpus, "ram_gb": ram_gb, "status_msg": _RUNNER_STATUS["msg"]},
            token=runner_token,
        )
        if first_res.get("has_job") and first_res.get("job"):
            queued_job = first_res["job"]
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            print("[runner] Unauthorized runner key.", file=sys.stderr)
            sys.exit(1)
    except Exception:
        pass

    threading.Thread(target=heartbeat_loop, daemon=True).start()

    try:
        ensure_orfs_and_pkg(orfs_root)
        _RUNNER_STATUS["msg"] = "Ready — listening for runs"
        print("[runner] Ready — listening for runs from your browser (keep this cell running)", flush=True)

        if queued_job is not None:
            run_job(base, queued_job, work_root, orfs_root, env_label)
            _RUNNER_STATUS["msg"] = "Ready — listening for runs"
            if once:
                return

        wait_deadline = time.monotonic() + 60.0
        while True:
            try:
                res = req_json(
                    f"{base}/v1/runners/{runner_id}/poll",
                    {"env_label": env_label, "cpus": cpus, "ram_gb": ram_gb, "status_msg": _RUNNER_STATUS["msg"]},
                    token=runner_token,
                )
                if res.get("has_job") and res.get("job"):
                    run_job(base, res["job"], work_root, orfs_root, env_label)
                    _RUNNER_STATUS["msg"] = "Ready — listening for runs"
                    if once:
                        break
            except urllib.error.HTTPError as exc:
                if exc.code == 401:
                    print("[runner] Unauthorized runner key.", file=sys.stderr)
                    sys.exit(1)
                print(f"[runner] HTTP {exc.code}; retrying...", flush=True)
            except Exception as exc:
                print(f"[runner] Poll notice: {exc}", flush=True)
            if once and time.monotonic() >= wait_deadline:
                break
            time.sleep(2.5)
    finally:
        stop_hb.set()


if __name__ == "__main__":
    main()
