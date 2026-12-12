/**
 * OpenROAD-OmniStudio Cloudflare Worker Job Broker
 * Handles short-lived one-use Colab job tokens and artifact downloads at the edge
 * (requires KV binding `ORSTUDIO_KV` and optional R2 binding `ORSTUDIO_R2`).
 */

function randomHex(bytes = 24) {
  const buf = new Uint8Array(bytes);
  crypto.getRandomValues(buf);
  return Array.from(buf, (b) => b.toString(16).padStart(2, "0")).join("");
}

function timingSafeEqualStr(a, b) {
  if (!a || !b || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Authorization, Content-Type, X-Orstudio-Token",
};

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json", ...CORS },
  });
}

export default {
  async fetch(request, env) {
    if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });
    const url = new URL(request.url);
    const parts = url.pathname.split("/").filter(Boolean);

    if (url.pathname === "/health") {
      return json({ ok: true, runtime: "cloudflare_worker", auth_required: Boolean(env.ORSTUDIO_TOKEN) });
    }

    // POST /v1/jobs
    if (request.method === "POST" && url.pathname === "/v1/jobs") {
      if (env.ORSTUDIO_TOKEN) {
        const auth = (request.headers.get("Authorization") || "").replace(/^Bearer\s+/i, "");
        if (!timingSafeEqualStr(auth, env.ORSTUDIO_TOKEN)) return json({ ok: false, error: "unauthorized" }, 401);
      }
      const body = await request.json();
      const spec = body.spec || body;
      const ttl = Math.max(60, Math.min(3600, Number(body.ttl_seconds || 900)));
      const jobId = randomHex(8);
      const claimToken = randomHex(24);
      const record = {
        job_id: jobId,
        spec,
        claim_token: claimToken,
        upload_token: null,
        status: "pending",
        expires_at: Date.now() + ttl * 1000,
        result: null,
        has_artifact_zip: false,
      };
      await env.ORSTUDIO_KV.put(`job:${jobId}`, JSON.stringify(record), { expirationTtl: ttl + 300 });
      return json({ ok: true, job_id: jobId, job_token: claimToken, ttl_seconds: ttl, status: "pending" });
    }

    // /v1/jobs/:id[/claim|/report|/artifact.zip]
    if (parts[0] === "v1" && parts[1] === "jobs" && parts[2]) {
      const jobId = parts[2];
      const action = parts[3] || "";
      const raw = await env.ORSTUDIO_KV.get(`job:${jobId}`);
      if (!raw) return json({ ok: false, error: "job_not_found" }, 404);
      const job = JSON.parse(raw);

      if (action === "claim" && request.method === "POST") {
        const auth = (request.headers.get("Authorization") || "").replace(/^Bearer\s+/i, "");
        if (!job.claim_token || Date.now() > job.expires_at || !timingSafeEqualStr(auth, job.claim_token)) {
          return json({ ok: false, error: "invalid_or_already_claimed_token" }, 401);
        }
        job.claim_token = null;
        job.upload_token = randomHex(24);
        job.status = "claimed";
        await env.ORSTUDIO_KV.put(`job:${jobId}`, JSON.stringify(job), { expirationTtl: 1800 });
        return json({ ok: true, job_id: jobId, upload_token: job.upload_token, spec: job.spec });
      }

      if (action === "report" && request.method === "POST") {
        const auth = (request.headers.get("Authorization") || "").replace(/^Bearer\s+/i, "");
        if (!job.upload_token || Date.now() > job.expires_at || !timingSafeEqualStr(auth, job.upload_token)) {
          return json({ ok: false, error: "invalid_or_revoked_upload_token" }, 401);
        }
        const payload = await request.json();
        job.upload_token = null;
        job.status = "completed";
        if (payload.artifact_bundle_b64) {
          const bin = Uint8Array.from(atob(payload.artifact_bundle_b64), (c) => c.charCodeAt(0));
          if (env.ORSTUDIO_R2) {
            await env.ORSTUDIO_R2.put(`artifacts/${jobId}.zip`, bin);
            job.has_artifact_zip = true;
          } else if (bin.byteLength <= 24 * 1024 * 1024) {
            await env.ORSTUDIO_KV.put(`artifact:${jobId}`, bin, { expirationTtl: 3600 });
            job.has_artifact_zip = true;
          }
        }
        delete payload.artifact_bundle_b64;
        job.result = payload;
        await env.ORSTUDIO_KV.put(`job:${jobId}`, JSON.stringify(job), { expirationTtl: 3600 });
        return json({ ok: true, job_id: jobId, status: "completed", has_artifact_zip: job.has_artifact_zip });
      }

      if (action === "artifact.zip" && request.method === "GET") {
        if (!job.has_artifact_zip) return json({ ok: false, error: "artifact_not_found" }, 404);
        let body = null;
        if (env.ORSTUDIO_R2) {
          const obj = await env.ORSTUDIO_R2.get(`artifacts/${jobId}.zip`);
          if (obj) body = obj.body;
        } else {
          body = await env.ORSTUDIO_KV.get(`artifact:${jobId}`, { type: "arrayBuffer" });
        }
        if (!body) return json({ ok: false, error: "artifact_not_found" }, 404);
        return new Response(body, {
          headers: {
            "Content-Type": "application/zip",
            "Content-Disposition": `attachment; filename="${job.spec?.design_name || "design"}_${jobId}.zip"`,
            ...CORS,
          },
        });
      }

      if (!action && request.method === "GET") {
        return json({
          ok: true,
          job_id: job.job_id,
          status: job.status,
          design_name: job.spec?.design_name,
          platform: job.spec?.platform,
          has_artifact_zip: job.has_artifact_zip,
          result: job.result,
        });
      }
    }

    if (!url.pathname.startsWith("/v1/") && url.pathname !== "/health" && env.ASSETS) {
      return env.ASSETS.fetch(request);
    }

    return json({ ok: false, error: "not_found" }, 404);
  },
};
