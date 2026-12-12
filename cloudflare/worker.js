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

    // POST /v1/runners — mint persistent Colab/Kaggle runner pair
    if (request.method === "POST" && url.pathname === "/v1/runners") {
      const runnerId = randomHex(6);
      const runnerToken = randomHex(20);
      const rec = {
        runner_id: runnerId,
        runner_token: runnerToken,
        env_label: null,
        cpus: 0,
        ram_gb: 0,
        last_seen: 0,
        pending_job_id: null,
      };
      await env.ORSTUDIO_KV.put(`runner:${runnerId}`, JSON.stringify(rec), { expirationTtl: 86400 });
      return json({ ok: true, runner_id: runnerId, runner_token: runnerToken, runner_key: `${runnerId}.${runnerToken}` });
    }

    // /v1/runners/:id[/poll]
    if (parts[0] === "v1" && parts[1] === "runners" && parts[2]) {
      const runnerId = parts[2];
      const action = parts[3] || "";
      const rraw = await env.ORSTUDIO_KV.get(`runner:${runnerId}`);
      if (!rraw) return json({ ok: false, error: "runner_not_found" }, 404);
      const runner = JSON.parse(rraw);

      if (action === "poll" && request.method === "POST") {
        const auth = (request.headers.get("Authorization") || "").replace(/^Bearer\s+/i, "");
        if (!timingSafeEqualStr(auth, runner.runner_token)) return json({ ok: false, error: "unauthorized" }, 401);
        const body = await request.json().catch(() => ({}));
        const hbPrev = await env.ORSTUDIO_KV.get(`runner_hb:${runnerId}`, "json").catch(() => null);
        const hbNext = {
          env_label: body.env_label || hbPrev?.env_label || "Cloud Runner",
          cpus: Number(body.cpus || hbPrev?.cpus || 0),
          ram_gb: Number(body.ram_gb || hbPrev?.ram_gb || 0),
          status_msg: body.status_msg ? String(body.status_msg).slice(0, 120) : (hbPrev?.status_msg || null),
          log_tail: typeof body.log_tail === "string" && body.log_tail.length ? body.log_tail.slice(-16000) : (hbPrev?.log_tail || ""),
          last_seen: Date.now(),
        };
        await env.ORSTUDIO_KV.put(`runner_hb:${runnerId}`, JSON.stringify(hbNext), { expirationTtl: 86400 });

        let jobOut = null;
        if (!body.heartbeat_only) {
          const queue = (await env.ORSTUDIO_KV.get(`runner_queue:${runnerId}`, "json").catch(() => null)) || [];
          const pendingIds = Array.isArray(queue) ? queue : [];
          if (pendingIds.length > 0) {
            const jid = pendingIds.shift();
            await env.ORSTUDIO_KV.put(`runner_queue:${runnerId}`, JSON.stringify(pendingIds), { expirationTtl: 86400 });
            const jraw = await env.ORSTUDIO_KV.get(`job:${jid}`);
            if (jraw) {
              const job = JSON.parse(jraw);
              job.claim_token = null;
              job.upload_token = randomHex(24);
              job.status = job.completed_stages?.length ? "resumed" : "claimed";
              await env.ORSTUDIO_KV.put(`job:${jid}`, JSON.stringify(job), { expirationTtl: 86400 });
              jobOut = {
                job_id: jid,
                upload_token: job.upload_token,
                resume_token: job.resume_token,
                spec: job.spec,
                completed_stages: job.completed_stages || [],
                has_checkpoint: Boolean(job.has_checkpoint),
              };
            }
          }
        }
        return json({ ok: true, has_job: Boolean(jobOut), job: jobOut });
      }

      if (!action && request.method === "GET") {
        const hb = await env.ORSTUDIO_KV.get(`runner_hb:${runnerId}`, "json").catch(() => null);
        const lastSeen = Number(hb?.last_seen || runner.last_seen || 0);
        const online = lastSeen > 0 && (Date.now() - lastSeen) < 25000;
        return json({
          ok: true,
          runner_id: runner.runner_id,
          online,
          env_label: hb?.env_label || runner.env_label || null,
          cpus: hb?.cpus || runner.cpus || 0,
          ram_gb: hb?.ram_gb || runner.ram_gb || 0,
          status_msg: hb?.status_msg || runner.status_msg || null,
          log_tail: hb?.log_tail || "",
          last_seen: lastSeen,
        });
      }
    }

    // POST /v1/jobs
    if (request.method === "POST" && url.pathname === "/v1/jobs") {
      if (env.ORSTUDIO_TOKEN) {
        const auth = (request.headers.get("Authorization") || "").replace(/^Bearer\s+/i, "");
        if (!timingSafeEqualStr(auth, env.ORSTUDIO_TOKEN)) return json({ ok: false, error: "unauthorized" }, 401);
      }
      const body = await request.json();
      const spec = body.spec || body;
      const ttl = Math.max(60, Math.min(86400, Number(body.ttl_seconds || 86400)));
      const jobId = randomHex(8);
      const claimToken = randomHex(24);
      const resumeToken = randomHex(24);
      const record = {
        job_id: jobId,
        spec,
        claim_token: claimToken,
        upload_token: null,
        resume_token: resumeToken,
        status: "pending",
        current_stage: null,
        completed_stages: [],
        image_names: [],
        has_checkpoint: false,
        expires_at: Date.now() + ttl * 1000,
        result: null,
        has_artifact_zip: false,
      };
      await env.ORSTUDIO_KV.put(`job:${jobId}`, JSON.stringify(record), { expirationTtl: ttl + 300 });

      let dispatched = false;
      if (body.runner_id && body.runner_token) {
        const rraw = await env.ORSTUDIO_KV.get(`runner:${body.runner_id}`);
        if (rraw) {
          const runner = JSON.parse(rraw);
          if (timingSafeEqualStr(String(body.runner_token), runner.runner_token)) {
            const queue = (await env.ORSTUDIO_KV.get(`runner_queue:${body.runner_id}`, "json").catch(() => null)) || [];
            const nextQueue = Array.isArray(queue) ? [...queue, jobId] : [jobId];
            await env.ORSTUDIO_KV.put(`runner_queue:${body.runner_id}`, JSON.stringify(nextQueue), { expirationTtl: 86400 });
            dispatched = true;
          }
        }
      }

      return json({
        ok: true,
        job_id: jobId,
        job_token: claimToken,
        resume_token: resumeToken,
        ttl_seconds: ttl,
        status: "pending",
        dispatched,
      });
    }

    // /v1/jobs/:id[/claim|/resume|/progress|/report|/artifact.zip|/checkpoint.tar.gz|/images/:name]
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
        await env.ORSTUDIO_KV.put(`job:${jobId}`, JSON.stringify(job), { expirationTtl: 86400 });
        return json({
          ok: true,
          job_id: jobId,
          upload_token: job.upload_token,
          resume_token: job.resume_token,
          spec: job.spec,
          completed_stages: job.completed_stages || [],
          has_checkpoint: Boolean(job.has_checkpoint),
        });
      }

      if (action === "resume" && request.method === "POST") {
        const auth = (request.headers.get("Authorization") || "").replace(/^Bearer\s+/i, "");
        if (!job.resume_token || Date.now() > job.expires_at || !timingSafeEqualStr(auth, job.resume_token)) {
          return json({ ok: false, error: "invalid_resume_token" }, 401);
        }
        job.upload_token = randomHex(24);
        if (job.status === "pending") job.claim_token = null;
        if (job.status !== "completed") job.status = "resumed";
        await env.ORSTUDIO_KV.put(`job:${jobId}`, JSON.stringify(job), { expirationTtl: 86400 });
        return json({
          ok: true,
          job_id: jobId,
          upload_token: job.upload_token,
          spec: job.spec,
          completed_stages: job.completed_stages || [],
          has_checkpoint: Boolean(job.has_checkpoint),
        });
      }

      const saveImages = async (imgMap) => {
        if (!imgMap || typeof imgMap !== "object") return;
        const names = new Set(job.image_names || []);
        for (const [fname, b64] of Object.entries(imgMap)) {
          if (!/^[A-Za-z0-9_.-]+\.webp$/.test(fname) || typeof b64 !== "string") continue;
          const bin = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
          if (bin.byteLength <= 4 * 1024 * 1024) {
            await env.ORSTUDIO_KV.put(`image:${jobId}:${fname}`, bin, { expirationTtl: 86400 });
            names.add(fname);
          }
        }
        job.image_names = Array.from(names).sort();
      };

      if (action === "progress" && request.method === "POST") {
        const auth = (request.headers.get("Authorization") || "").replace(/^Bearer\s+/i, "");
        if (!job.upload_token || Date.now() > job.expires_at || !timingSafeEqualStr(auth, job.upload_token)) {
          return json({ ok: false, error: "invalid_or_revoked_upload_token" }, 401);
        }
        const payload = await request.json();
        job.status = "in_progress";
        if (payload.current_stage) {
          job.current_stage = String(payload.current_stage);
          const done = new Set(job.completed_stages || []);
          done.add(job.current_stage);
          job.completed_stages = Array.from(done);
        }
        if (payload.checkpoint_b64) {
          const cbin = Uint8Array.from(atob(payload.checkpoint_b64), (c) => c.charCodeAt(0));
          if (cbin.byteLength <= 22 * 1024 * 1024) {
            await env.ORSTUDIO_KV.put(`checkpoint:${jobId}`, cbin, { expirationTtl: 86400 });
            job.has_checkpoint = true;
          }
          delete payload.checkpoint_b64;
        }
        if (payload.report_images) {
          await saveImages(payload.report_images);
          delete payload.report_images;
        }
        job.result = { ...(job.result || {}), ...payload };
        await env.ORSTUDIO_KV.put(`job:${jobId}`, JSON.stringify(job), { expirationTtl: 86400 });
        return json({
          ok: true,
          job_id: jobId,
          status: job.status,
          completed_stages: job.completed_stages,
          image_names: job.image_names,
          has_checkpoint: job.has_checkpoint,
        });
      }

      if (action === "report" && request.method === "POST") {
        const auth = (request.headers.get("Authorization") || "").replace(/^Bearer\s+/i, "");
        if (!job.upload_token || Date.now() > job.expires_at || !timingSafeEqualStr(auth, job.upload_token)) {
          return json({ ok: false, error: "invalid_or_revoked_upload_token" }, 401);
        }
        const payload = await request.json();
        job.upload_token = null;
        job.status = "completed";
        if (payload.report_images) {
          await saveImages(payload.report_images);
          delete payload.report_images;
        }
        if (payload.artifact_bundle_b64) {
          const bin = Uint8Array.from(atob(payload.artifact_bundle_b64), (c) => c.charCodeAt(0));
          if (env.ORSTUDIO_R2) {
            await env.ORSTUDIO_R2.put(`artifacts/${jobId}.zip`, bin);
            job.has_artifact_zip = true;
          } else if (bin.byteLength <= 24 * 1024 * 1024) {
            await env.ORSTUDIO_KV.put(`artifact:${jobId}`, bin, { expirationTtl: 86400 });
            job.has_artifact_zip = true;
          }
        }
        delete payload.artifact_bundle_b64;
        delete payload.checkpoint_b64;
        job.result = payload;
        await env.ORSTUDIO_KV.put(`job:${jobId}`, JSON.stringify(job), { expirationTtl: 86400 });
        return json({
          ok: true,
          job_id: jobId,
          status: "completed",
          has_artifact_zip: job.has_artifact_zip,
          image_names: job.image_names,
        });
      }

      if (action === "checkpoint.tar.gz" && request.method === "GET") {
        if (!job.has_checkpoint) return json({ ok: false, error: "checkpoint_not_found" }, 404);
        const body = await env.ORSTUDIO_KV.get(`checkpoint:${jobId}`, { type: "arrayBuffer" });
        if (!body) return json({ ok: false, error: "checkpoint_not_found" }, 404);
        return new Response(body, { headers: { "Content-Type": "application/gzip", ...CORS } });
      }

      if (action === "images" && parts[4] && request.method === "GET") {
        const fname = parts[4];
        if (!/^[A-Za-z0-9_.-]+\.webp$/.test(fname)) return json({ ok: false, error: "invalid_image" }, 400);
        const body = await env.ORSTUDIO_KV.get(`image:${jobId}:${fname}`, { type: "arrayBuffer" });
        if (!body) return json({ ok: false, error: "image_not_found" }, 404);
        return new Response(body, {
          headers: { "Content-Type": "image/webp", "Cache-Control": "public, max-age=3600", ...CORS },
        });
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
        const safeDesign = String(job.spec?.design_name || "design").replace(/[^A-Za-z0-9_.-]/g, "_");
        return new Response(body, {
          headers: {
            "Content-Type": "application/zip",
            "Content-Disposition": `attachment; filename="${safeDesign}_${jobId}.zip"`,
            ...CORS,
          },
        });
      }

      if (!action && request.method === "GET") {
        return json({
          ok: true,
          job_id: job.job_id,
          status: job.status,
          current_stage: job.current_stage,
          completed_stages: job.completed_stages || [],
          image_names: job.image_names || [],
          has_checkpoint: Boolean(job.has_checkpoint),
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
