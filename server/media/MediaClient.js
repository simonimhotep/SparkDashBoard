/**
 * Loopback HTTP client for the Spark Media Manager service.
 * Never throws on unreachable endpoints; callers surface real offline/unknown states.
 */

const DEFAULT_TIMEOUT_MS = 15_000;
const LONG_TIMEOUT_MS = 120_000;

export class MediaManagerError extends Error {
  /**
   * @param {string} message
   * @param {number} status
   * @param {string} [code]
   * @param {Record<string, unknown>} [extra]
   */
  constructor(message, status, code = "media_error", extra = {}) {
    super(message);
    this.name = "MediaManagerError";
    this.status = status;
    this.code = code;
    this.extra = extra;
  }
}

export class MediaClient {
  /**
   * @param {{ baseUrl?: string, token?: string, fetchImpl?: typeof fetch }} [opts]
   */
  constructor(opts = {}) {
    this.baseUrl = String(opts.baseUrl || process.env.SPARKDASH_MEDIA_MANAGER_URL || "http://127.0.0.1:7880").replace(/\/+$/, "");
    this.token = String(opts.token ?? process.env.SPARKDASH_MEDIA_MANAGER_TOKEN ?? "").trim();
    this.fetchImpl = opts.fetchImpl || globalThis.fetch;
  }

  get configured() {
    return Boolean(this.baseUrl && this.token);
  }

  /**
   * @param {string} method
   * @param {string} path
   * @param {{ body?: unknown, timeoutMs?: number }} [opts]
   */
  async request(method, path, opts = {}) {
    if (!this.token) {
      throw new MediaManagerError("Media Manager token is not configured on sparkDash", 503, "not_configured");
    }
    const headers = {
      Accept: "application/json",
      Authorization: `Bearer ${this.token}`,
    };
    const init = {
      method,
      headers,
      signal: AbortSignal.timeout(opts.timeoutMs || DEFAULT_TIMEOUT_MS),
    };
    if (opts.body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(opts.body);
    }
    let res;
    try {
      res = await this.fetchImpl(`${this.baseUrl}${path}`, init);
    } catch (err) {
      throw new MediaManagerError(`Media Manager unreachable: ${err?.message || err}`, 503, "unreachable");
    }
    let payload = {};
    try {
      payload = await res.json();
    } catch {
      payload = {};
    }
    if (!res.ok) {
      throw new MediaManagerError(
        payload?.error || `Media Manager returned HTTP ${res.status}`,
        res.status,
        payload?.code || "media_error",
        payload && typeof payload === "object" ? payload : {}
      );
    }
    return payload;
  }

  /**
   * Stream an authenticated artifact download straight from Media Manager.
   * @param {string} jobId
   * @param {number} index
   */
  async fetchArtifact(jobId, index) {
    if (!this.token) {
      throw new MediaManagerError("Media Manager token is not configured on sparkDash", 503, "not_configured");
    }
    const url = `${this.baseUrl}/v1/artifacts/${encodeURIComponent(jobId)}/${encodeURIComponent(String(index))}`;
    let res;
    try {
      res = await this.fetchImpl(url, {
        method: "GET",
        headers: { Authorization: `Bearer ${this.token}` },
        signal: AbortSignal.timeout(LONG_TIMEOUT_MS),
      });
    } catch (err) {
      throw new MediaManagerError(`Media Manager unreachable: ${err?.message || err}`, 503, "unreachable");
    }
    return res;
  }

  listModels() {
    return this.request("GET", "/v1/models");
  }

  startModel(modelId) {
    return this.request("POST", `/v1/models/${encodeURIComponent(modelId)}/start`, { body: {}, timeoutMs: LONG_TIMEOUT_MS });
  }

  stopModel(modelId) {
    return this.request("POST", `/v1/models/${encodeURIComponent(modelId)}/stop`, { body: {}, timeoutMs: LONG_TIMEOUT_MS });
  }

  getOperation(opId) {
    return this.request("GET", `/v1/operations/${encodeURIComponent(opId)}`);
  }

  getJob(jobId) {
    return this.request("GET", `/v1/jobs/${encodeURIComponent(jobId)}`);
  }

  recheckRestore(opId) {
    return this.request("POST", `/v1/recovery/${encodeURIComponent(opId)}/recheck-restore`, { body: {}, timeoutMs: LONG_TIMEOUT_MS });
  }

  forceRestore(opId, body) {
    return this.request("POST", `/v1/recovery/${encodeURIComponent(opId)}/force-restore`, { body, timeoutMs: LONG_TIMEOUT_MS });
  }

  setDeploymentPreempt(deploymentId, body) {
    return this.request("PUT", `/v1/deployments/${encodeURIComponent(deploymentId)}/preempt`, { body });
  }

  setCallerBinding(principal, body) {
    return this.request("PUT", `/v1/caller-bindings/${encodeURIComponent(principal)}`, { body });
  }
}
