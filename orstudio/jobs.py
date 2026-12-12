"""Short-lived one-use session job tokens for Browser UI -> User Colab Runner -> API."""

from __future__ import annotations

import base64
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from .manifest import create_signed_manifest
from .models import DesignSpec


@dataclass
class ColabJob:
    job_id: str
    spec: DesignSpec
    claim_token: str | None
    report_token: str | None
    signing_key: str
    expires_at: float
    status: str = "pending"  # pending -> claimed -> completed | expired | revoked
    result: dict[str, Any] | None = None
    manifest: dict[str, Any] | None = None
    artifact_zip: bytes | None = None
    created_at: float = field(default_factory=time.time)


class JobManager:
    """Manages short-lived, single-use job tokens for untrusted user Colab runners."""

    def __init__(self, ttl_seconds: int = 900) -> None:
        self._ttl = ttl_seconds
        self._jobs: dict[str, ColabJob] = {}

    def create_job(self, spec: DesignSpec, ttl_seconds: int | None = None) -> dict[str, Any]:
        ttl = ttl_seconds if ttl_seconds is not None else self._ttl
        job_id = secrets.token_hex(8)
        claim_token = secrets.token_urlsafe(24)
        signing_key = secrets.token_hex(24)
        expires_at = time.time() + ttl
        self._jobs[job_id] = ColabJob(
            job_id=job_id,
            spec=spec,
            claim_token=claim_token,
            report_token=None,
            signing_key=signing_key,
            expires_at=expires_at,
        )
        return {
            "ok": True,
            "job_id": job_id,
            "job_token": claim_token,
            "expires_at": expires_at,
            "ttl_seconds": ttl,
            "status": "pending",
        }

    def claim_job(self, job_id: str, supplied_token: str) -> tuple[int, dict[str, Any]]:
        job = self._jobs.get(job_id)
        if not job:
            return 404, {"ok": False, "error": "job_not_found"}
        if time.time() > job.expires_at:
            job.status = "expired"
            job.claim_token = None
            job.report_token = None
            return 401, {"ok": False, "error": "job_expired"}
        if not job.claim_token or not secrets.compare_digest(supplied_token, job.claim_token):
            return 401, {"ok": False, "error": "invalid_or_already_claimed_token"}

        # Atomic single-use invalidation of claim_token; mint scoped one-use upload token
        job.claim_token = None
        job.report_token = secrets.token_urlsafe(24)
        job.status = "claimed"
        return 200, {
            "ok": True,
            "job_id": job.job_id,
            "upload_token": job.report_token,
            "spec": job.spec.model_dump(),
        }

    def submit_report(self, job_id: str, supplied_token: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        job = self._jobs.get(job_id)
        if not job:
            return 404, {"ok": False, "error": "job_not_found"}
        if time.time() > job.expires_at:
            job.status = "expired"
            job.report_token = None
            return 401, {"ok": False, "error": "job_expired"}
        if not job.report_token or not secrets.compare_digest(supplied_token, job.report_token):
            return 401, {"ok": False, "error": "invalid_or_revoked_upload_token"}

        # Revoke upload token immediately upon report receipt (single-use complete)
        job.report_token = None
        job.status = "completed"
        clean_payload = dict(payload)
        raw_b64 = clean_payload.pop("artifact_bundle_b64", None)
        if isinstance(raw_b64, str) and raw_b64:
            try:
                raw_zip = base64.b64decode(raw_b64.encode("ascii"), validate=True)
                if len(raw_zip) <= 24 * 1024 * 1024:
                    job.artifact_zip = raw_zip
            except Exception:
                pass
        metrics = clean_payload.get("metrics") if isinstance(clean_payload.get("metrics"), dict) else {}
        runner_kind = str(clean_payload.get("runner_kind") or "user_colab_openroad")
        container_digest = str(clean_payload.get("container_digest") or "pinned-colab-runner")
        job.result = clean_payload
        job.manifest = create_signed_manifest(
            run_id=job.job_id,
            spec=job.spec.model_dump(),
            metrics=metrics,
            signing_key=job.signing_key,
            runner_kind=runner_kind,
            container_digest=container_digest,
        )
        return 200, {
            "ok": True,
            "job_id": job.job_id,
            "status": job.status,
            "has_artifact_zip": job.artifact_zip is not None,
            "manifest": job.manifest,
        }

    def get_public_status(self, job_id: str) -> tuple[int, dict[str, Any]]:
        job = self._jobs.get(job_id)
        if not job:
            return 404, {"ok": False, "error": "job_not_found"}
        if job.status in {"pending", "claimed"} and time.time() > job.expires_at:
            job.status = "expired"
            job.claim_token = None
            job.report_token = None
        return 200, {
            "ok": True,
            "job_id": job.job_id,
            "status": job.status,
            "design_name": job.spec.design_name,
            "platform": job.spec.platform.value,
            "has_artifact_zip": job.artifact_zip is not None,
            "result": job.result,
            "manifest": job.manifest,
        }

    def get_artifact_zip(self, job_id: str) -> tuple[bytes | None, str]:
        job = self._jobs.get(job_id)
        if not job or not job.artifact_zip:
            return None, ""
        return job.artifact_zip, f"{job.spec.design_name}_{job.job_id}_artifacts.zip"
