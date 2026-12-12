from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from orstudio.api_server import create_app
from orstudio.auditor import audit_directory
from orstudio.compiler import generate_orfs_bundle, run_flow
from orstudio.mcp_server import create_mcp_server
from orstudio.models import DesignSpec, FlowStage, PlatformId, SandboxOptions
from orstudio.sandbox import build_sandbox_command, generate_session_token
from orstudio.tools import ORToolRegistry


class TestOpenROADOmniStudio(unittest.TestCase):
    def test_design_spec_rejects_shell_injection(self) -> None:
        with self.assertRaises(ValueError):
            DesignSpec(design_name="top; rm -rf /")
        with self.assertRaises(ValueError):
            DesignSpec(verilog_files=["../secret.v"])

    def test_bundle_generation_prevents_4940_and_4900(self) -> None:
        spec = DesignSpec(
            design_name="systolic_4x4",
            platform=PlatformId.SKY130HD,
            clock_period_ns=8.0,
            routing_layer_adjustment=0.25,
        )
        bundle = generate_orfs_bundle(spec)
        self.assertIn("export PLATFORM = sky130hd", bundle["config.mk"])
        self.assertIn("export FASTROUTE_TCL = $(WORK_HOME)/fastroute_omni.tcl", bundle["config.mk"])
        self.assertIn("set_global_routing_layer_adjustment * 0.25", bundle["fastroute_omni.tcl"])
        self.assertIn("-period 8.000", bundle["constraints.sdc"])

    def test_auditor_catches_insecure_docker_shell_and_orfs_traps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            (tdir / "docker_shell").write_text(
                'CMD_STR="${CMD_ARGS[*]}"\n'
                "docker run --network host --pids-limit -1 img bash -c \"$CMD_STR\"\n"
                "xauth nlist :0 | sed -e 's/^..../ffff/'\n",
                encoding="utf-8",
            )
            (tdir / "config.mk").write_text(
                "export DESIGN_NAME = broken\n"
                "export ROUTING_LAYER_ADJUSTMENT = 0.25\n"
                "export FASTROUTE_TCL = foo.tcl\n",
                encoding="utf-8",
            )
            res = audit_directory(tdir)
            self.assertTrue(res["ok"])
            rules = {f["rule_id"] for f in res["findings"]}
            self.assertIn("ORFS-SEC-001", rules)
            self.assertIn("ORFS-SEC-002", rules)
            self.assertIn("ORFS-SEC-004", rules)
            self.assertIn("ORFS-SEC-005", rules)
            self.assertIn("ORFS-UX-4940", rules)
            self.assertIn("ORFS-QOR-4900", rules)

    def test_hardened_sandbox_command_uses_strong_locks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            opts = SandboxOptions(workspace=tmp, network_mode="none", pids_limit=256)
            cmd = build_sandbox_command(opts, ["make", "DESIGN_CONFIG=x;id"], engine="docker")
            self.assertIn("--cap-drop=ALL", cmd)
            self.assertIn("--security-opt=no-new-privileges", cmd)
            self.assertIn("--network=none", cmd)
            self.assertNotIn("--privileged", cmd)
            self.assertEqual(cmd[-2:], ["make", "DESIGN_CONFIG=x;id"])

    def test_api_token_lock_and_endpoints(self) -> None:
        tok = generate_session_token()
        app = create_app(mount_mcp=True, auth_token=tok)
        with TestClient(app, base_url="http://127.0.0.1:8780") as client:
            self.assertEqual(client.get("/").status_code, 200)
            self.assertIn("OpenROAD-OmniStudio", client.get("/studio").text)
            self.assertEqual(client.get("/health").json()["auth_required"], True)

            # Without token -> 401
            unauth = client.post("/v1/tools/or_run_flow", json={"spec": {"design_name": "alu"}})
            self.assertEqual(unauth.status_code, 401)

            # With valid token -> 200
            authed = client.post(
                "/v1/tools/or_run_flow",
                headers={"Authorization": f"Bearer {tok}"},
                json={"spec": {"design_name": "alu", "platform": "sky130hd"}},
            )
            self.assertEqual(authed.status_code, 200)
            data = authed.json()
            self.assertTrue(data["ok"])
            self.assertIn("wns_ns", data["metrics"])

            # OpenAI tool schemas
            schemas = client.get("/v1/tools/openai").json()["tools"]
            self.assertEqual(len(schemas), 9)

    def test_mcp_and_run_diff(self) -> None:
        mcp, reg = create_mcp_server()
        self.assertIsNotNone(mcp)
        self.assertEqual(len(reg.list_tool_names()), 9)
        r1 = run_flow(DesignSpec(clock_period_ns=10.0), [FlowStage.SYNTH, FlowStage.FINISH], prefer_native=False)
        r2 = run_flow(DesignSpec(clock_period_ns=12.0), [FlowStage.SYNTH, FlowStage.FINISH], prefer_native=False)
        diff = reg.invoke("or_compare_runs", {"baseline": r1["metrics"], "candidate": r2["metrics"]})
        self.assertTrue(diff["ok"])
        self.assertAlmostEqual(diff["deltas"]["wns_ns"], 2.0, places=3)

    def test_one_use_colab_job_tokens_and_signed_manifest(self) -> None:
        from orstudio.manifest import verify_signed_manifest

        app = create_app(mount_mcp=False, auth_token="studio-admin-secret")
        with TestClient(app, base_url="http://127.0.0.1:8780") as client:
            created = client.post(
                "/v1/jobs",
                headers={"Authorization": "Bearer studio-admin-secret"},
                json={"spec": {"design_name": "alu_32", "platform": "nangate45"}, "ttl_seconds": 300},
            )
            self.assertEqual(created.status_code, 200)
            cjson = created.json()
            jid, jtok = cjson["job_id"], cjson["job_token"]

            # Claim once -> succeeds and mints upload_token
            claimed = client.post(f"/v1/jobs/{jid}/claim", headers={"Authorization": f"Bearer {jtok}"})
            self.assertEqual(claimed.status_code, 200)
            utok = claimed.json()["upload_token"]

            # Replay same claim token -> rejected (one-use lock)
            replay = client.post(f"/v1/jobs/{jid}/claim", headers={"Authorization": f"Bearer {jtok}"})
            self.assertEqual(replay.status_code, 401)
            rtok = claimed.json()["resume_token"]

            # Stage progress + checkpoint + raw OpenROAD WebP image
            from orstudio.compiler import package_artifact_zip, package_checkpoint_tar, restore_checkpoint_tar
            work_sample = Path(tempfile.gettempdir()) / "orstudio_zip_test"
            (work_sample / "results").mkdir(parents=True, exist_ok=True)
            (work_sample / "results" / "3_place.odb").write_bytes(b"ODB_CHK")
            (work_sample / "6_final.gds").write_bytes(b"GDS_PLACEHOLDER")
            ckpt_b64 = package_checkpoint_tar(work_sample)
            fake_webp = base64.b64encode(b"RIFF....WEBP").decode("ascii")
            prog = client.post(
                f"/v1/jobs/{jid}/progress",
                headers={"Authorization": f"Bearer {utok}"},
                json={"current_stage": "place", "checkpoint_b64": ckpt_b64, "report_images": {"final_all.webp": fake_webp}},
            )
            self.assertEqual(prog.status_code, 200)
            self.assertEqual(prog.json()["completed_stages"], ["place"])
            self.assertEqual(client.get(f"/v1/jobs/{jid}/images/final_all.webp").content, b"RIFF....WEBP")
            self.assertEqual(client.get(f"/v1/jobs/{jid}/checkpoint.tar.gz").status_code, 200)

            # Simulate 90-min Colab reset: resume mints fresh upload_token preserving completed stages
            resumed = client.post(f"/v1/jobs/{jid}/resume", headers={"Authorization": f"Bearer {rtok}"})
            self.assertEqual(resumed.status_code, 200)
            self.assertEqual(resumed.json()["completed_stages"], ["place"])
            utok = resumed.json()["upload_token"]

            # Verify safe checkpoint restore helper
            restore_dir = Path(tempfile.gettempdir()) / "orstudio_ckpt_restore"
            restore_checkpoint_tar(restore_dir, ckpt_b64)
            self.assertEqual((restore_dir / "results" / "3_place.odb").read_bytes(), b"ODB_CHK")

            # Submit report -> returns signed manifest and revokes upload token
            z_b64 = package_artifact_zip(work_sample, DesignSpec(design_name="alu_32"))
            rep = client.post(
                f"/v1/jobs/{jid}/report",
                headers={"Authorization": f"Bearer {utok}"},
                json={"runner_kind": "user_colab", "metrics": {"wns_ns": 1.25}, "artifact_bundle_b64": z_b64},
            )
            self.assertEqual(rep.status_code, 200)
            self.assertTrue(rep.json()["has_artifact_zip"])
            manifest = rep.json()["manifest"]
            self.assertIn("hmac_sha256", manifest)
            self.assertEqual(manifest["manifest"]["design_name"], "alu_32")

            # Download real artifact zip endpoint
            dl = client.get(f"/v1/jobs/{jid}/artifact.zip")
            self.assertEqual(dl.status_code, 200)
            self.assertEqual(dl.headers["content-type"], "application/zip")
            self.assertIn(b"6_final.gds", dl.content)

            # Replay upload token -> rejected (revoked)
            rep2 = client.post(
                f"/v1/jobs/{jid}/report",
                headers={"Authorization": f"Bearer {utok}"},
                json={"metrics": {"wns_ns": 9.9}},
            )
            self.assertEqual(rep2.status_code, 401)

            # Tamper detection on manifest helper
            self.assertFalse(verify_signed_manifest(manifest, "wrong-key"))

    def test_bwrap_orfs_command_and_metrics_parser(self) -> None:
        from orstudio.compiler import build_bwrap_orfs_command, parse_orfs_metrics

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            rootfs = tdir / "rootfs"
            work = tdir / "work"
            work.mkdir()
            cmd = build_bwrap_orfs_command(rootfs, work, make_target="synth")
            self.assertIn("--unshare-net", cmd)
            self.assertIn("--ro-bind", cmd)
            self.assertIn("WORK_HOME=/tmp/work DESIGN_CONFIG=/tmp/work/config.mk synth", cmd[-1])

            logs = work / "logs" / "nangate45" / "alu" / "base"
            logs.mkdir(parents=True)
            (logs / "6_report.json").write_text(
                json.dumps({
                    "finish__timing__setup__ws": 0.42,
                    "finish__timing__setup__tns": 0.0,
                    "finish__design__instance__count__stdcell": 512,
                    "finish__design__die__area": 1800.5,
                    "finish__power__total": 0.0042,
                }),
                encoding="utf-8",
            )
            parsed = parse_orfs_metrics(work, DesignSpec(design_name="alu", platform=PlatformId.NANGATE45))
            self.assertEqual(parsed["stdcells"], 512)
            self.assertEqual(parsed["wns_ns"], 0.42)
            self.assertEqual(parsed["total_power_mw"], 4.2)

    def test_asap7_picosecond_scaling_and_verbatim_outputs(self) -> None:
        from orstudio.compiler import extract_orfs_raw_outputs, generate_orfs_bundle, parse_orfs_metrics

        spec = DesignSpec(
            design_name="exynos2600_npu_tile",
            platform=PlatformId.ASAP7,
            clock_period_ns=1.0,
        )
        bundle = generate_orfs_bundle(spec)
        self.assertIn("-period 1000.000", bundle["constraints.sdc"])
        self.assertIn("set_clock_uncertainty -setup 150.000", bundle["constraints.sdc"])
        self.assertIn("set_clock_uncertainty -hold 100.000", bundle["constraints.sdc"])

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            logs = work / "logs" / "asap7" / "exynos2600_npu_tile" / "base"
            rpts = work / "reports" / "asap7" / "exynos2600_npu_tile" / "base"
            logs.mkdir(parents=True)
            rpts.mkdir(parents=True)

            (logs / "6_report.json").write_text(
                json.dumps({
                    "finish__timing__setup__ws": 285.0,
                    "finish__timing__setup__tns": -12.0,
                    "finish__timing__hold__ws": 3.0,
                    "finish__design__instance__count__stdcell": 1507,
                    "finish__design__die__area": 570.97,
                    "finish__power__total": 0.000474,
                }),
                encoding="utf-8",
            )
            (logs / "6_1_fill.log").write_text("[INFO OR-0001] Verbatim log line\n", encoding="utf-8")
            (rpts / "6_finish.rpt").write_text("Startpoint: valid_s1\nEndpoint: tile_out\n", encoding="utf-8")

            parsed = parse_orfs_metrics(work, spec)
            self.assertEqual(parsed["wns_ns"], 0.285)
            self.assertEqual(parsed["tns_ns"], -0.012)
            self.assertEqual(parsed["hold_wns_ns"], 0.003)
            self.assertEqual(parsed["fmax_mhz"], 1398.6)
            self.assertEqual(parsed["total_power_mw"], 0.474)
            self.assertEqual(parsed["raw_orfs_metrics"]["finish__timing__setup__ws"], 285.0)

            raw = extract_orfs_raw_outputs(work, spec, [FlowStage.FINISH])
            self.assertEqual(raw["stages"][0]["wns_ns"], 0.285)
            self.assertIn("6_finish.rpt", raw["raw_reports"])
            self.assertIn("logs/6_1_fill.log", raw["raw_reports"])
            self.assertIn("metrics_all.json", raw["raw_reports"])


if __name__ == "__main__":
    unittest.main()
