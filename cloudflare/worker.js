/**
 * OpenROAD-OmniStudio Cloudflare Worker Job Broker
 * Handles persistent cloud runners, live terminal streams, one-use job tokens,
 * stage checkpoints, and OpenROAD outputs backed by Cloudflare D1 (`ORSTUDIO_DB`)
 * with transparent chunking for binary bundles and fallback to `ORSTUDIO_KV`.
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

function bytesToB64(bytes) {
  let bin = "";
  const step = 0x8000;
  for (let i = 0; i < bytes.length; i += step) {
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
  }
  return btoa(bin);
}

function b64ToBytes(b64) {
  const binStr = atob(b64);
  const out = new Uint8Array(binStr.length);
  for (let i = 0; i < binStr.length; i++) out[i] = binStr.charCodeAt(i);
  return out;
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

function createStore(env) {
  const db = env.ORSTUDIO_DB;
  const kv = env.ORSTUDIO_KV;
  const CHUNK_LEN = 400000;

  async function d1GetStr(key) {
    const now = Date.now();
    const row = await db.prepare("SELECT v, expires_at FROM kv_items WHERE k = ?").bind(key).first();
    if (!row || (row.expires_at > 0 && row.expires_at < now)) return null;
    if (row.v.startsWith("0:")) return row.v.slice(2);
    if (row.v.startsWith("1:")) {
      const count = Number(row.v.slice(2));
      if (!Number.isFinite(count) || count <= 0) return null;
      const keys = Array.from({ length: count }, (_, i) => `${key}#${i}`);
      const stmts = keys.map((ck) => db.prepare("SELECT v, expires_at FROM kv_items WHERE k = ?").bind(ck));
      const res = await db.batch(stmts);
      const parts = [];
      for (const r of res) {
        const cr = r.results?.[0];
        if (!cr || (cr.expires_at > 0 && cr.expires_at < now)) return null;
        parts.push(cr.v);
      }
      return parts.join("");
    }
    return row.v;
  }

  async function d1PutStr(key, str, ttlSeconds = 86400) {
    const exp = Date.now() + ttlSeconds * 1000;
    const stmts = [];
    if (str.length <= CHUNK_LEN) {
      stmts.push(
        db.prepare("INSERT OR REPLACE INTO kv_items (k, v, expires_at) VALUES (?, ?, ?)")
          .bind(key, `0:${str}`, exp)
      );
    } else {
      const chunks = [];
      for (let i = 0; i < str.length; i += CHUNK_LEN) {
        chunks.push(str.slice(i, i + CHUNK_LEN));
      }
      stmts.push(
        db.prepare("INSERT OR REPLACE INTO kv_items (k, v, expires_at) VALUES (?, ?, ?)")
          .bind(key, `1:${chunks.length}`, exp)
      );
      chunks.forEach((chunk, idx) => {
        stmts.push(
          db.prepare("INSERT OR REPLACE INTO kv_items (k, v, expires_at) VALUES (?, ?, ?)")
            .bind(`${key}#${idx}`, chunk, exp)
        );
      });
    }
    if (Math.random() < 0.02) {
      stmts.push(db.prepare("DELETE FROM kv_items WHERE expires_at > 0 AND expires_at < ?").bind(Date.now()));
    }
    await db.batch(stmts);
  }

  return {
    async getJson(key) {
      if (db) {
        const s = await d1GetStr(key);
        if (!s) return null;
        try { return JSON.parse(s); } catch { return null; }
      }
      if (kv) {
        const s = await kv.get(key);
        if (!s) return null;
        try { return JSON.parse(s); } catch { return null; }
      }
      return null;
    },
    async putJson(key, obj, ttlSeconds = 86400) {
      const s = JSON.stringify(obj);
      if (db) return d1PutStr(key, s, ttlSeconds);
      if (kv) return kv.put(key, s, { expirationTtl: ttlSeconds });
    },
    async getBytes(key) {
      if (db) {
        const b64 = await d1GetStr(key);
        return b64 ? b64ToBytes(b64) : null;
      }
      if (kv) {
        return kv.get(key, { type: "arrayBuffer" });
      }
      return null;
    },
    async putBytes(key, bytes, ttlSeconds = 86400) {
      if (db) return d1PutStr(key, bytesToB64(bytes), ttlSeconds);
      if (kv) return kv.put(key, bytes, { expirationTtl: ttlSeconds });
    },
  };
}

export default {
  async fetch(request, env) {
    try {
      if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });
      const url = new URL(request.url);
      const parts = url.pathname.split("/").filter(Boolean);
      const store = createStore(env);

      if (url.pathname === "/health") {
        return json({
          ok: true,
          runtime: "cloudflare_worker",
          storage: env.ORSTUDIO_DB ? "d1" : "kv",
          auth_required: Boolean(env.ORSTUDIO_TOKEN),
        });
      }

      // POST /v1/runners — mint persistent Colab/Kaggle runner pair
      if (request.method === "POST" && url.pathname === "/v1/runners") {
        const runnerId = randomHex(6);
        const runnerToken = randomHex(20);
        const rec = {
          runner_id: runnerId,
          runner_token: runnerToken,
        };
        await store.putJson(`runner:${runnerId}`, rec, 86400);
        return json({ ok: true, runner_id: runnerId, runner_token: runnerToken, runner_key: `${runnerId}.${runnerToken}` });
      }

      // /v1/runners/:id[/poll]
      if (parts[0] === "v1" && parts[1] === "runners" && parts[2]) {
        const runnerId = parts[2];
        const action = parts[3] || "";
        const runner = await store.getJson(`runner:${runnerId}`);
        if (!runner) return json({ ok: false, error: "runner_not_found" }, 404);

        if (action === "poll" && request.method === "POST") {
          const auth = (request.headers.get("Authorization") || "").replace(/^Bearer\s+/i, "");
          if (!timingSafeEqualStr(auth, runner.runner_token)) return json({ ok: false, error: "unauthorized" }, 401);
          const body = await request.json().catch(() => ({}));
          const hbPrev = await store.getJson(`runner_hb:${runnerId}`);
          const hbNext = {
            env_label: body.env_label || hbPrev?.env_label || "Cloud Runner",
            cpus: Number(body.cpus || hbPrev?.cpus || 0),
            ram_gb: Number(body.ram_gb || hbPrev?.ram_gb || 0),
            status_msg: body.status_msg ? String(body.status_msg).slice(0, 120) : (hbPrev?.status_msg || null),
            log_tail: typeof body.log_tail === "string" && body.log_tail.length ? body.log_tail.slice(-16000) : (hbPrev?.log_tail || ""),
            last_seen: Date.now(),
          };
          await store.putJson(`runner_hb:${runnerId}`, hbNext, 86400);

          let jobOut = null;
          if (!body.heartbeat_only) {
            const queue = (await store.getJson(`runner_queue:${runnerId}`)) || [];
            const pendingIds = Array.isArray(queue) ? queue : [];
            if (pendingIds.length > 0) {
              const jid = pendingIds.shift();
              await store.putJson(`runner_queue:${runnerId}`, pendingIds, 86400);
              const job = await store.getJson(`job:${jid}`);
              if (job) {
                job.claim_token = null;
                job.upload_token = randomHex(24);
                job.status = job.completed_stages?.length ? "resumed" : "claimed";
                await store.putJson(`job:${jid}`, job, 86400);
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
          const hb = await store.getJson(`runner_hb:${runnerId}`);
          const lastSeen = Number(hb?.last_seen || 0);
          const online = lastSeen > 0 && (Date.now() - lastSeen) < 25000;
          return json({
            ok: true,
            runner_id: runner.runner_id,
            online,
            env_label: hb?.env_label || null,
            cpus: hb?.cpus || 0,
            ram_gb: hb?.ram_gb || 0,
            status_msg: hb?.status_msg || null,
            log_tail: hb?.log_tail || "",
            last_seen: lastSeen,
          });
        }
      }

      // POST /v1/kaggle/launch — push ephemeral single-job worker kernel using user's Kaggle API token (never stored server-side)
      if (request.method === "POST" && url.pathname === "/v1/kaggle/launch") {
        const body = await request.json().catch(() => ({}));
        const username = String(body.username || "").trim();
        const apiKey = String(body.key || "").trim();
        const runnerId = String(body.runner_id || "").trim();
        const runnerToken = String(body.runner_token || "").trim();
        const rawSlug = String(body.slug || "openroad-omnistudio-worker").trim().toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-|-$/g, "");
        const slugName = rawSlug || "openroad-omnistudio-worker";

        if (!username || !apiKey) return json({ ok: false, error: "kaggle_credentials_required" }, 400);
        if (!/^[A-Za-z0-9_-]{1,64}$/.test(username)) return json({ ok: false, error: "invalid_kaggle_username" }, 400);
        if (!runnerId || !runnerToken) return json({ ok: false, error: "runner_credentials_required" }, 400);

        const runner = await store.getJson(`runner:${runnerId}`);
        if (!runner) return json({ ok: false, error: "runner_not_found" }, 404);
        if (!timingSafeEqualStr(runnerToken, runner.runner_token)) return json({ ok: false, error: "unauthorized" }, 401);

        const runnerKey = `${runnerId}.${runnerToken}`;
        const originUrl = url.origin.replace(/"/g, "");
        const scriptText = [
          "import subprocess, sys, urllib.request",
          `req = urllib.request.Request("${originUrl}/runner.py", headers={"User-Agent": "OpenROAD-OmniStudio-Runner/1.0"})`,
          'open("/tmp/r.py", "wb").write(urllib.request.urlopen(req, timeout=30).read())',
          `subprocess.run([sys.executable, "-u", "/tmp/r.py", "${runnerKey}", "${originUrl}", "--once"], check=True)`,
        ].join("\n");

        const shortTag = slugName.replace(/^(orstudio|openroad-omnistudio)-/, "").slice(0, 12) || "worker";
        const canonicalSlug = `openroad-omnistudio-${shortTag}`;
        const fullSlug = `${username}/${canonicalSlug}`;
        const authHeader = apiKey.startsWith("KGAT_") || apiKey.length > 32
          ? `Bearer ${apiKey}`
          : `Basic ${btoa(`${username}:${apiKey}`)}`;
        const kResp = await fetch("https://www.kaggle.com/api/v1/kernels/push", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "Authorization": authHeader,
            "User-Agent": "OpenROAD-OmniStudio-Broker/1.0",
          },
          body: JSON.stringify({
            slug: fullSlug,
            newTitle: `OpenROAD OmniStudio ${shortTag}`,
            text: scriptText,
            language: "python",
            kernelType: "script",
            isPrivate: true,
            enableGpu: false,
            enableInternet: true,
            datasetDataSources: [],
            competitionDataSources: [],
            kernelDataSources: [],
            categoryIds: [],
          }),
        });

        const kText = await kResp.text();
        let kJson = null;
        try { kJson = JSON.parse(kText); } catch {}
        if (!kResp.ok || kJson?.error) {
          return json({
            ok: false,
            status: kResp.status,
            error: kJson?.error || kJson?.message || kText.slice(0, 300) || `Kaggle HTTP ${kResp.status}`,
          }, kResp.status >= 400 && kResp.status < 500 ? kResp.status : 502);
        }

        const urlMatch = typeof kJson?.url === "string" ? kJson.url.match(/\/code\/[^/]+\/([^/?#]+)/) : null;
        const refParts = typeof kJson?.ref === "string" && kJson.ref.includes("/") ? kJson.ref.split("/") : null;
        const resolvedSlug = urlMatch ? urlMatch[1] : (refParts ? refParts[1] : canonicalSlug);
        return json({
          ok: true,
          slug: `${username}/${resolvedSlug}`,
          slug_name: resolvedSlug,
          ref: kJson?.ref || fullSlug,
          url: kJson?.url || `https://www.kaggle.com/code/${username}/${resolvedSlug}`,
          versionNumber: kJson?.versionNumber || null,
        });
      }

      // POST /v1/kaggle/status — poll Kaggle kernel execution state & failureMessage directly
      if (request.method === "POST" && url.pathname === "/v1/kaggle/status") {
        const body = await request.json().catch(() => ({}));
        const username = String(body.username || "").trim();
        const apiKey = String(body.key || "").trim();
        const slugName = String(body.slug || "openroad-omnistudio-worker").trim().toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-|-$/g, "") || "openroad-omnistudio-worker";
        if (!username || !apiKey) return json({ ok: false, error: "kaggle_credentials_required" }, 400);
        const authHeader = apiKey.startsWith("KGAT_") || apiKey.length > 32
          ? `Bearer ${apiKey}`
          : `Basic ${btoa(`${username}:${apiKey}`)}`;
        const sUrl = `https://www.kaggle.com/api/v1/kernels/status?userName=${encodeURIComponent(username)}&kernelSlug=${encodeURIComponent(slugName)}`;
        const sResp = await fetch(sUrl, {
          method: "GET",
          headers: {
            "Authorization": authHeader,
            "User-Agent": "OpenROAD-OmniStudio-Broker/1.0",
          },
        });
        const sText = await sResp.text();
        let sJson = null;
        try { sJson = JSON.parse(sText); } catch {}
        if (!sResp.ok) {
          return json({ ok: false, status: sResp.status, error: sJson?.message || sJson?.error || sText.slice(0, 200) }, sResp.status);
        }
        return json({
          ok: true,
          kernel_status: sJson?.status || "unknown",
          failure_message: sJson?.failureMessage || null,
          url: `https://www.kaggle.com/code/${username}/${slugName}`,
        });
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
        await store.putJson(`job:${jobId}`, record, ttl + 300);

        let dispatched = false;
        if (body.runner_id && body.runner_token) {
          const runner = await store.getJson(`runner:${body.runner_id}`);
          if (runner && timingSafeEqualStr(String(body.runner_token), runner.runner_token)) {
            const queue = body.replace_queue ? [] : ((await store.getJson(`runner_queue:${body.runner_id}`)) || []);
            const nextQueue = Array.isArray(queue) ? [...queue, jobId] : [jobId];
            await store.putJson(`runner_queue:${body.runner_id}`, nextQueue, 86400);
            dispatched = true;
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
        const job = await store.getJson(`job:${jobId}`);
        if (!job) return json({ ok: false, error: "job_not_found" }, 404);

        if (action === "claim" && request.method === "POST") {
          const auth = (request.headers.get("Authorization") || "").replace(/^Bearer\s+/i, "");
          if (!job.claim_token || Date.now() > job.expires_at || !timingSafeEqualStr(auth, job.claim_token)) {
            return json({ ok: false, error: "invalid_or_already_claimed_token" }, 401);
          }
          job.claim_token = null;
          job.upload_token = randomHex(24);
          job.status = "claimed";
          await store.putJson(`job:${jobId}`, job, 86400);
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
          await store.putJson(`job:${jobId}`, job, 86400);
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
            const bin = b64ToBytes(b64);
            if (bin.byteLength <= 4 * 1024 * 1024) {
              await store.putBytes(`image:${jobId}:${fname}`, bin, 86400);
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
            const cbin = b64ToBytes(payload.checkpoint_b64);
            if (cbin.byteLength <= 22 * 1024 * 1024) {
              await store.putBytes(`checkpoint:${jobId}`, cbin, 86400);
              job.has_checkpoint = true;
            }
            delete payload.checkpoint_b64;
          }
          if (payload.report_images) {
            await saveImages(payload.report_images);
            delete payload.report_images;
          }
          job.result = { ...(job.result || {}), ...payload };
          await store.putJson(`job:${jobId}`, job, 86400);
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
            const bin = b64ToBytes(payload.artifact_bundle_b64);
            if (env.ORSTUDIO_R2) {
              await env.ORSTUDIO_R2.put(`artifacts/${jobId}.zip`, bin);
              job.has_artifact_zip = true;
            } else if (bin.byteLength <= 24 * 1024 * 1024) {
              await store.putBytes(`artifact:${jobId}`, bin, 86400);
              job.has_artifact_zip = true;
            }
          }
          delete payload.artifact_bundle_b64;
          delete payload.checkpoint_b64;
          job.result = payload;
          await store.putJson(`job:${jobId}`, job, 86400);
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
          const body = await store.getBytes(`checkpoint:${jobId}`);
          if (!body) return json({ ok: false, error: "checkpoint_not_found" }, 404);
          return new Response(body, { headers: { "Content-Type": "application/gzip", ...CORS } });
        }

        if (action === "images" && parts[4] && request.method === "GET") {
          const fname = parts[4];
          if (!/^[A-Za-z0-9_.-]+\.webp$/.test(fname)) return json({ ok: false, error: "invalid_image" }, 400);
          const body = await store.getBytes(`image:${jobId}:${fname}`);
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
            body = await store.getBytes(`artifact:${jobId}`);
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
    } catch (err) {
      return json({ ok: false, error: String(err?.message || err) }, 500);
    }
  },
};
