import { describe, it } from "node:test";
import assert from "node:assert/strict";
import express from "express";
import http from "node:http";
import { createAuthMiddleware } from "../../auth.js";
import { MediaClient, MediaManagerError } from "../MediaClient.js";
import { registerMediaRoutes } from "../routes.js";

function startApp(tokenValue, mediaClient) {
  process.env.SPARKDASH_TOKEN = tokenValue;
  process.env.BIND_HOST = "127.0.0.1";
  const app = express();
  app.use(express.json());
  app.use(createAuthMiddleware());
  const registry = {
    getSpark(id) {
      if (id === "spark-e4ee") return { id, isLocal: true, name: "Spark e4ee" };
      if (id === "remote-1") return { id, isLocal: false, name: "Remote" };
      return null;
    },
  };
  registerMediaRoutes(app, {
    registry,
    mediaClient,
    allowRead: () => true,
    allowChange: () => true,
    rejectLimited: (res, msg) => res.status(429).json({ error: msg }),
  });
  return new Promise((resolve) => {
    const server = app.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      resolve({ server, port: addr.port });
    });
  });
}

function callHttp(port, method, path, { token, body, headers } = {}) {
  return new Promise((resolve, reject) => {
    const payload = body !== undefined ? JSON.stringify(body) : undefined;
    const req = http.request(
      {
        hostname: "127.0.0.1",
        port,
        method,
        path,
        headers: {
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
          ...(payload ? { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(payload) } : {}),
          ...(headers || {}),
        },
      },
      (res) => {
        const chunks = [];
        res.on("data", (c) => chunks.push(c));
        res.on("end", () => {
          const buf = Buffer.concat(chunks);
          let json = null;
          try {
            json = JSON.parse(buf.toString("utf8"));
          } catch {
            json = null;
          }
          resolve({ status: res.statusCode, json, body: buf });
        });
      }
    );
    req.on("error", reject);
    if (payload) req.write(payload);
    req.end();
  });
}

describe("media routes", () => {
  it("gates reads and mutations behind SPARKDASH_TOKEN and Origin checks", async () => {
    const fakeClient = new MediaClient({
      baseUrl: "http://127.0.0.1:7880",
      token: "mm-admin",
      fetchImpl: async () => new Response(JSON.stringify({ studio_ok: true, models: [{ model_id: "flux3k-fast" }] }), { status: 200 }),
    });
    const { server, port } = await startApp("dash-tok", fakeClient);
    try {
      const unauth = await callHttp(port, "GET", "/api/sparks/spark-e4ee/media-models");
      // Loopback GETs are open by server/auth.js design; mutating endpoints and bad Origin MUST be blocked.
      assert.equal(unauth.status, 200);

      const unauthPost = await callHttp(port, "POST", "/api/sparks/spark-e4ee/media-models/flux3k-fast/stop");
      assert.equal(unauthPost.status, 401);

      const badOrigin = await callHttp(port, "GET", "/api/sparks/spark-e4ee/media-models", {
        headers: { Origin: "https://evil.example" },
      });
      assert.equal(badOrigin.status, 403);

      const ok = await callHttp(port, "GET", "/api/sparks/spark-e4ee/media-models", { token: "dash-tok" });
      assert.equal(ok.status, 200);
      assert.equal(ok.json.available, true);
      assert.equal(ok.json.models[0].model_id, "flux3k-fast");
    } finally {
      server.close();
      delete process.env.SPARKDASH_TOKEN;
    }
  });

  it("validates force-restore risk acknowledgement and handles unreachable manager gracefully", async () => {
    let calledForce = false;
    const fakeClient = new MediaClient({
      baseUrl: "http://127.0.0.1:7880",
      token: "mm-admin",
      fetchImpl: async (url) => {
        if (String(url).includes("force-restore")) {
          calledForce = true;
          return new Response(JSON.stringify({ state: "completed" }), { status: 200 });
        }
        throw new Error("ECONNREFUSED");
      },
    });
    const { server, port } = await startApp("dash-tok-2", fakeClient);
    try {
      const down = await callHttp(port, "GET", "/api/sparks/spark-e4ee/media-models", { token: "dash-tok-2" });
      assert.equal(down.status, 200);
      assert.equal(down.json.available, false);

      const badForce = await callHttp(port, "POST", "/api/sparks/spark-e4ee/media-recovery/op-123/force-restore", {
        token: "dash-tok-2",
        body: { confirmed: true, ackRisk: false },
      });
      assert.equal(badForce.status, 400);
      assert.equal(calledForce, false);

      const okForce = await callHttp(port, "POST", "/api/sparks/spark-e4ee/media-recovery/op-123/force-restore", {
        token: "dash-tok-2",
        body: { confirmed: true, ackRisk: true },
      });
      assert.equal(okForce.status, 200);
      assert.equal(calledForce, true);

      const remote = await callHttp(port, "GET", "/api/sparks/remote-1/media-models", { token: "dash-tok-2" });
      assert.equal(remote.status, 200);
      assert.equal(remote.json.available, false);
    } finally {
      server.close();
      delete process.env.SPARKDASH_TOKEN;
    }
  });

  it("streams authenticated artifacts and rejects invalid job IDs", async () => {
    const fakeClient = new MediaClient({
      baseUrl: "http://127.0.0.1:7880",
      token: "mm-admin",
      fetchImpl: async () =>
        new Response(Buffer.from("PNG123"), {
          status: 200,
          headers: { "content-type": "image/png", "content-disposition": 'inline; filename="pic.png"' },
        }),
    });
    const { server, port } = await startApp("dash-tok-3", fakeClient);
    try {
      const unauthArt = await callHttp(port, "GET", "/api/sparks/spark-e4ee/media-jobs/job-1/artifacts/0");
      assert.equal(unauthArt.status, 401);

      const bad = await callHttp(port, "GET", "/api/sparks/spark-e4ee/media-jobs/bad$id/artifacts/0", { token: "dash-tok-3" });
      assert.equal(bad.status, 400);

      const ok = await callHttp(port, "GET", "/api/sparks/spark-e4ee/media-jobs/job-1/artifacts/0", { token: "dash-tok-3" });
      assert.equal(ok.status, 200);
      assert.equal(ok.body.toString("utf8"), "PNG123");
    } finally {
      server.close();
      delete process.env.SPARKDASH_TOKEN;
    }
  });
});

// Keep reference used
assert.equal(typeof MediaManagerError, "function");
