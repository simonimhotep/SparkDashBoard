/**
 * /api/sparks/:id/media-* routes — bridge between sparkDash and Spark Media Manager.
 * Always registered AFTER createAuthMiddleware(), so SPARKDASH_TOKEN + Host/Origin
 * checks protect every route before any mutation can run.
 */
import { authenticate, configuredToken } from "../auth.js";
import { MediaManagerError } from "./MediaClient.js";

const SAFE_ID = /^[A-Za-z0-9._-]{1,120}$/;

function validId(val) {
  return typeof val === "string" && SAFE_ID.test(val);
}

/**
 * @param {import("express").Express} app
 * @param {{
 *   registry: { getSpark: (id: string) => any },
 *   mediaClient: import("./MediaClient.js").MediaClient,
 *   allowRead: (req: any) => boolean,
 *   allowChange: (req: any) => boolean,
 *   rejectLimited: (res: any, msg: string) => any,
 *   recordEvent?: (evt: any) => void,
 * }} deps
 */
export function registerMediaRoutes(app, { registry, mediaClient, allowRead, allowChange, rejectLimited, recordEvent }) {
  const handle = (fn) => async (req, res) => {
    try {
      const spark = registry.getSpark(req.params.id);
      if (!spark) return res.status(404).json({ error: "Spark not found" });
      await fn(spark, req, res);
    } catch (err) {
      if (err instanceof MediaManagerError) {
        return res.status(err.status).json({
          error: err.message,
          code: err.code,
          ...(err.extra?.operation ? { operation: err.extra.operation } : {}),
        });
      }
      return res.status(500).json({ error: "Media action failed" });
    }
  };

  const ensureLocalSpark = (spark, res) => {
    if (!spark.isLocal) {
      res.json({
        available: false,
        reason: "Media Manager is configured for local host Sparks only.",
        models: [],
        deployments: [],
        recoveries: [],
        caller_bindings: [],
      });
      return false;
    }
    return true;
  };

  app.get(
    "/api/sparks/:id/media-models",
    handle(async (spark, req, res) => {
      if (!allowRead(req)) return rejectLimited(res, "Too many requests");
      if (!ensureLocalSpark(spark, res)) return;
      if (!mediaClient.configured) {
        return res.json({
          available: false,
          reason: "SPARKDASH_MEDIA_MANAGER_TOKEN is not configured.",
          models: [],
          deployments: [],
          recoveries: [],
          caller_bindings: [],
        });
      }
      try {
        const data = await mediaClient.listModels();
        return res.json({ available: true, ...data });
      } catch (err) {
        if (err instanceof MediaManagerError && err.code === "unreachable") {
          return res.json({
            available: false,
            reason: err.message,
            models: [],
            deployments: [],
            recoveries: [],
            caller_bindings: [],
          });
        }
        throw err;
      }
    })
  );

  app.post(
    "/api/sparks/:id/media-models/:modelId/start",
    handle(async (spark, req, res) => {
      if (!allowChange(req)) return rejectLimited(res, "Too many media requests, try again in a minute");
      if (!spark.isLocal) return res.status(400).json({ error: "Media Manager only supports local Spark units" });
      if (!validId(req.params.modelId)) return res.status(400).json({ error: "Invalid model ID" });
      const op = await mediaClient.startModel(req.params.modelId);
      recordEvent?.({ kind: "media.start", sparkId: spark.id, message: `Started media model ${req.params.modelId}` });
      return res.json(op);
    })
  );

  app.post(
    "/api/sparks/:id/media-models/:modelId/stop",
    handle(async (spark, req, res) => {
      if (!allowChange(req)) return rejectLimited(res, "Too many media requests, try again in a minute");
      if (!spark.isLocal) return res.status(400).json({ error: "Media Manager only supports local Spark units" });
      if (!validId(req.params.modelId)) return res.status(400).json({ error: "Invalid model ID" });
      const op = await mediaClient.stopModel(req.params.modelId);
      recordEvent?.({ kind: "media.stop", sparkId: spark.id, message: `Released media model ${req.params.modelId}` });
      return res.json(op);
    })
  );

  const requireTokenIfSet = (req, res) => {
    if (!configuredToken()) return true;
    const auth = authenticate(req);
    if (!auth.ok) {
      res.status(auth.status).json({ error: auth.error });
      return false;
    }
    return true;
  };

  app.get(
    "/api/sparks/:id/media-operations/:opId",
    handle(async (spark, req, res) => {
      if (!requireTokenIfSet(req, res)) return;
      if (!allowRead(req)) return rejectLimited(res, "Too many requests");
      if (!validId(req.params.opId)) return res.status(400).json({ error: "Invalid operation ID" });
      return res.json(await mediaClient.getOperation(req.params.opId));
    })
  );

  app.get(
    "/api/sparks/:id/media-jobs/:jobId",
    handle(async (spark, req, res) => {
      if (!requireTokenIfSet(req, res)) return;
      if (!allowRead(req)) return rejectLimited(res, "Too many requests");
      if (!validId(req.params.jobId)) return res.status(400).json({ error: "Invalid job ID" });
      return res.json(await mediaClient.getJob(req.params.jobId));
    })
  );

  app.get(
    "/api/sparks/:id/media-jobs/:jobId/artifacts/:index",
    handle(async (spark, req, res) => {
      if (!requireTokenIfSet(req, res)) return;
      if (!allowRead(req)) return rejectLimited(res, "Too many requests");
      if (!validId(req.params.jobId) || !/^\d{1,3}$/.test(String(req.params.index))) {
        return res.status(400).json({ error: "Invalid artifact locator" });
      }
      const upstream = await mediaClient.fetchArtifact(req.params.jobId, Number(req.params.index));
      if (!upstream.ok) {
        let detail = `Artifact error (HTTP ${upstream.status})`;
        try {
          const json = await upstream.json();
          if (json?.error) detail = json.error;
        } catch {
          /* keep generic */
        }
        return res.status(upstream.status).json({ error: detail });
      }
      const mime = upstream.headers.get("content-type") || "application/octet-stream";
      const disp = upstream.headers.get("content-disposition");
      const len = upstream.headers.get("content-length");
      res.setHeader("Content-Type", mime);
      res.setHeader("Cache-Control", "no-store");
      if (disp) res.setHeader("Content-Disposition", disp);
      if (len) res.setHeader("Content-Length", len);
      const buf = Buffer.from(await upstream.arrayBuffer());
      return res.send(buf);
    })
  );

  app.post(
    "/api/sparks/:id/media-recovery/:opId/recheck-restore",
    handle(async (spark, req, res) => {
      if (!allowChange(req)) return rejectLimited(res, "Too many media requests, try again in a minute");
      if (!validId(req.params.opId)) return res.status(400).json({ error: "Invalid operation ID" });
      const op = await mediaClient.recheckRestore(req.params.opId);
      recordEvent?.({ kind: "media.recheck_restore", sparkId: spark.id, message: `Rechecked recovery ${req.params.opId}` });
      return res.json(op);
    })
  );

  app.post(
    "/api/sparks/:id/media-recovery/:opId/force-restore",
    handle(async (spark, req, res) => {
      if (!allowChange(req)) return rejectLimited(res, "Too many media requests, try again in a minute");
      if (!validId(req.params.opId)) return res.status(400).json({ error: "Invalid operation ID" });
      const confirmed = req.body?.confirmed === true;
      const ackRisk = req.body?.ackRisk === true;
      if (!confirmed || !ackRisk) {
        return res.status(400).json({ error: "Force restore requires explicit confirmation and OOM risk acknowledgement", code: "confirmation_required" });
      }
      const op = await mediaClient.forceRestore(req.params.opId, { confirmed: true, ack_risk: true });
      recordEvent?.({ kind: "media.force_restore", sparkId: spark.id, message: `Force-restored paused LLM for ${req.params.opId}` });
      return res.json(op);
    })
  );

  app.put(
    "/api/sparks/:id/media-deployments/:deploymentId/preempt",
    handle(async (spark, req, res) => {
      if (!allowChange(req)) return rejectLimited(res, "Too many media requests, try again in a minute");
      if (!validId(req.params.deploymentId)) return res.status(400).json({ error: "Invalid deployment ID" });
      const allow = req.body?.allowMediaPreempt === true;
      const reason = typeof req.body?.reason === "string" ? req.body.reason.slice(0, 200) : "";
      return res.json(await mediaClient.setDeploymentPreempt(req.params.deploymentId, { allow_media_preempt: allow, reason }));
    })
  );

  app.put(
    "/api/sparks/:id/media-caller-bindings/:principal",
    handle(async (spark, req, res) => {
      if (!allowChange(req)) return rejectLimited(res, "Too many media requests, try again in a minute");
      if (!validId(req.params.principal)) return res.status(400).json({ error: "Invalid principal" });
      const deploymentId = typeof req.body?.deploymentId === "string" ? req.body.deploymentId : "";
      if (!validId(deploymentId)) return res.status(400).json({ error: "Invalid deployment ID" });
      const note = typeof req.body?.note === "string" ? req.body.note.slice(0, 200) : "";
      return res.json(await mediaClient.setCallerBinding(req.params.principal, { deployment_id: deploymentId, note }));
    })
  );
}
