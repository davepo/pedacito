/**
 * Pedacito JSONL-RPC client for Node.js (ESM, zero runtime dependencies).
 *
 * It wraps one warm `python -m pedacito rpc` process. Requests are newline
 * delimited JSON objects on stdin; every stdout line is one JSON event. Human
 * diagnostics stay on stderr. Nothing is spawned until `start()` is called.
 *
 * Safety: `spawn` is always argv-only with `shell: false`. The client never
 * pushes, writes files or runs a model of its own; it only drives Pedacito.
 */
import { spawn } from "node:child_process";
import { EventEmitter } from "node:events";
import { createInterface } from "node:readline";

/** The protocol generation this SDK speaks. */
export const PROTOCOL_VERSION = "0.5.2";

/** The same decision vocabulary the server accepts. */
export const DECISIONS = Object.freeze([
  "allow_once",
  "allow_run",
  "allow_session",
  "allow_always",
  "always_allow",
  "deny",
]);

export class PedacitoError extends Error {
  constructor(message) {
    super(message);
    this.name = "PedacitoError";
  }
}

export class RpcError extends PedacitoError {
  constructor(message, frame = {}) {
    super(message);
    this.name = "RpcError";
    this.frame = frame;
  }
}

/**
 * A structured WP-9621 `wp9621.error.v1` failure from the owner-only
 * session cutover surface. Carries the typed core error (`code`, `message`,
 * `reasons`, `details`) plus an optional resumable `pause` record, so
 * callers can branch on stale revisions, authorization refusals, pauses and
 * validation failures without parsing strings.
 */
export class CutoverError extends PedacitoError {
  constructor(message, { code = "", reasons = [], details = {}, pause = null, frame = {} } = {}) {
    super(message);
    this.name = "CutoverError";
    this.code = String(code || "");
    this.reasons = Array.isArray(reasons) ? reasons.map(String) : [];
    this.details = details && typeof details === "object" ? details : {};
    this.pause = pause && typeof pause === "object" ? pause : null;
    this.frame = frame && typeof frame === "object" ? frame : {};
  }

  get paused() {
    return Boolean(this.pause) && this.pause.resumable !== false;
  }

  get stale() {
    return this.code === "stale_decision";
  }

  toDict() {
    const out = {
      schema: "wp9621.error.v1",
      code: this.code,
      message: String(this.message || ""),
      reasons: [...this.reasons],
      details: { ...this.details },
    };
    if (this.pause) out.pause = { ...this.pause };
    return out;
  }

  static fromFrame(frame) {
    const payload = frame && frame.cutover_error;
    if (!payload || typeof payload !== "object") return null;
    return new CutoverError(String(payload.message || frame.error || ""), {
      code: payload.code || "",
      reasons: payload.reasons || [],
      details: payload.details || {},
      pause: payload.pause || null,
      frame,
    });
  }
}

export class ProtocolMismatchError extends PedacitoError {
  constructor(message) {
    super(message);
    this.name = "ProtocolMismatchError";
  }
}

const VERSION_RE = /^([0-9]+)\.([0-9]+)(?:\.([0-9]+))?$/;

function parseVersion(value) {
  const text = String(value ?? "").trim();
  const match = VERSION_RE.exec(text);
  if (!match) {
    throw new ProtocolMismatchError(
      `server reported an unparseable protocol version ${JSON.stringify(value)}`,
    );
  }
  return [Number.parseInt(match[1], 10), Number.parseInt(match[2], 10)];
}

export function checkProtocol(serverVersion, expected = PROTOCOL_VERSION) {
  const [sMajor] = parseVersion(serverVersion);
  const [eMajor] = parseVersion(expected);
  if (sMajor !== eMajor) {
    throw new ProtocolMismatchError(
      `server speaks protocol ${serverVersion}; this SDK speaks ${expected} ` +
        "(major version must match)",
    );
  }
}

function normaliseCapabilities(value) {
  if (Array.isArray(value)) return value.map((c) => String(c));
  if (value && typeof value === "object") {
    return Object.entries(value)
      .filter(([, enabled]) => {
        if (typeof enabled === "boolean") return enabled;
        return enabled !== null && enabled !== undefined && enabled !== false;
      })
      .map(([key]) => String(key));
  }
  return [];
}

/** Build the argv used to start a warm RPC session. */
export function buildArgv(project = ".", options = {}) {
  const python = options.pythonExe ||
    process.env.PEDACITO_PYTHON ||
    (process.platform === "win32" ? "python" : "python3");
  const argv = [python, "-m", "pedacito", "rpc", String(project)];
  if (options.profile) argv.push("--profile", String(options.profile));
  if (options.configPath) argv.push("--config", String(options.configPath));
  if (options.instance) argv.push("--instance", String(options.instance));
  return argv;
}

export class PedacitoClient extends EventEmitter {
  /**
   * @param {string} project
   * @param {object} [options]
   * @param {string} [options.profile]
   * @param {string} [options.configPath]
   * @param {string} [options.pythonExe]
   * @param {number} [options.timeoutMs]
   * @param {(request: object) => string | Promise<string>} [options.onPermission]
   * @param {string[]} [options.argv] full argv override (tests / custom wrappers)
   */
  constructor(project = ".", options = {}) {
    super();
    this.project = String(project);
    this.options = options;
    this.timeoutMs = Math.max(100, Number(options.timeoutMs || 300000));
    this.child = null;
    this.pending = new Map();
    this.nextId = 1;
    this.closed = false;
    this.stderrTail = [];
    this.helloResult = null;
    this.capabilities = [];
    this._starting = false;
  }

  _workerAlive() {
    const child = this.child;
    if (!child) return false;
    if (child.exitCode !== null || child.signalCode !== null) return false;
    if (!child.stdin || child.stdin.destroyed || child.stdin.writable === false) {
      return false;
    }
    return true;
  }

  _retireChild(child) {
    if (!child) return;
    if (this.child === child) {
      this.child = null;
      this.helloResult = null;
      this.capabilities = [];
    }
    this._failAll(new PedacitoError("pedacito rpc exited"));
    try {
      if (child.stdin && !child.stdin.destroyed) child.stdin.destroy();
    } catch {
      /* already closed */
    }
    if (child.exitCode === null && child.signalCode === null) {
      try {
        child.kill();
      } catch {
        /* already gone */
      }
    }
  }

  async start() {
    if (this.closed) throw new PedacitoError("client is closed");
    if (this._starting) return this.helloResult;
    if (this._workerAlive()) return this.helloResult;
    if (this.child) this._retireChild(this.child);
    this._starting = true;
    try {
      return await this._startWorker();
    } finally {
      this._starting = false;
    }
  }

  async _startWorker() {
    const argv = this.options.argv || buildArgv(this.project, this.options);
    const [command, ...args] = argv;
    const child = spawn(command, args, {
      shell: false,
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true,
    });
    this.child = child;
    child.stdin?.on("error", () => {
      /* EPIPE after a crash is reported through the request/exit path */
    });
    child.on("error", (error) => {
      if (this.child !== child) return;
      this.child = null;
      this.helloResult = null;
      this.capabilities = [];
      this._failAll(error);
    });
    child.on("exit", () => {
      if (this.child !== child) return;
      this.child = null;
      this.helloResult = null;
      this.capabilities = [];
      this._failAll(new PedacitoError("pedacito rpc exited"));
      this.emit("close");
    });
    if (child.stderr) {
      createInterface({ input: child.stderr }).on("line", (line) => {
        const text = String(line || "").trim();
        if (!text) return;
        this.stderrTail.push(text.slice(0, 2000));
        if (this.stderrTail.length > 40) this.stderrTail.shift();
        this.emit("stderr", text);
      });
    }
    if (child.stdout) {
      createInterface({ input: child.stdout }).on("line", (line) => {
        const text = String(line || "").trim();
        if (!text) return;
        let frame;
        try {
          frame = JSON.parse(text);
        } catch {
          return;
        }
        if (!frame || typeof frame !== "object") return;
        if (frame.kind === "permission_request") {
          this._answerPermission(frame).catch(() => {});
        }
        this.emit("event", frame);
        if (frame.kind === "result") {
          const waiter = this.pending.get(frame.id);
          if (waiter) waiter.summary = frame;
        }
        if (frame.kind === "rpc_response") {
          const waiter = this.pending.get(frame.id);
          if (waiter) {
            this.pending.delete(frame.id);
            clearTimeout(waiter.timer);
            waiter.resolve({ frame, summary: waiter.summary || null });
          }
        }
      });
    }
    let hello;
    try {
      hello = await this.hello();
      checkProtocol(String(hello.protocol_version || ""));
      if (this.options.instance) {
        const info = hello.instance;
        const actual = info && typeof info === "object"
          ? String(info.name || "")
          : String(info || hello.instance_name || "");
        const expected = String(this.options.instance);
        if (actual !== expected) {
          throw new RpcError(
            `instance mismatch: server reported ${actual || "none"}, ` +
            `expected ${expected}`,
            { hello });
        }
      }
    } catch (error) {
      await this.close();
      throw error;
    }
    this.helloResult = hello;
    this.capabilities = normaliseCapabilities(hello.capabilities);
    return hello;
  }

  _write(frame) {
    if (this.closed) {
      throw new PedacitoError("client is closed");
    }
    const child = this.child;
    if (!child || !child.stdin || child.stdin.destroyed
        || child.stdin.writable === false) {
      const error = new PedacitoError("pedacito rpc is not running");
      error.code = "worker_not_running";
      throw error;
    }
    try {
      child.stdin.write(`${JSON.stringify(frame)}\n`);
    } catch (error) {
      if (error && (error.code === "EPIPE" || error.code === "ERR_STREAM_DESTROYED"
          || error.code === "ERR_STREAM_WRITE_AFTER_END")) {
        error.code = "worker_not_running";
      }
      throw error;
    }
  }

  _newId() {
    const value = this.nextId;
    this.nextId += 1;
    return value;
  }

  async _answerPermission(frame) {
    let decision = "deny";
    const hasVocabulary = Array.isArray(frame.decision_vocabulary) &&
      frame.decision_vocabulary.length > 0;
    const vocabulary = hasVocabulary
      ? frame.decision_vocabulary.map((d) => String(d))
      : DECISIONS;
    const request = hasVocabulary
      ? frame
      : { ...frame, decision_vocabulary: Array.from(vocabulary) };
    const callback = this.options.onPermission;
    if (typeof callback === "function") {
      try {
        const candidate = await callback(request);
        decision = String(candidate || "deny");
      } catch {
        decision = "deny";
      }
    }
    if (!vocabulary.includes(decision)) decision = "deny";
    this._write({
      id: this._newId(),
      method: "permission_reply",
      params: { request_id: frame.request_id, decision },
    });
  }

  _sendOnce(method, params = {}) {
    const id = this._newId();
    return new Promise((resolve, reject) => {
      const waiter = { resolve, reject, timer: null, summary: null };
      waiter.timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new PedacitoError(`no response to ${method} within ${this.timeoutMs}ms`));
      }, this.timeoutMs);
      this.pending.set(id, waiter);
      try {
        this._write({ id, method, params });
      } catch (error) {
        this.pending.delete(id);
        clearTimeout(waiter.timer);
        reject(error);
      }
    });
  }

  async _requestWithSummary(method, params = {}) {
    if (this.closed) throw new PedacitoError("client is closed");
    if (!this._starting && !this._workerAlive()) {
      await this.start();
    }
    try {
      return await this._sendOnce(method, params);
    } catch (error) {
      // A worker that died while idle leaves no pending request to protect;
      // respawn it and retry this request once. A mid-request crash rejects
      // with "pedacito rpc exited" and is never replayed automatically.
      if (error && error.code === "worker_not_running"
          && !this.closed && !this._starting) {
        await this.start();
        return this._sendOnce(method, params);
      }
      throw error;
    }
  }

  async _request(method, params = {}) {
    const { frame } = await this._requestWithSummary(method, params);
    return frame;
  }

  _mergeAskPayload(frame, summary) {
    const terminal = frame && frame.result;
    const base = summary && typeof summary === "object" ? { ...summary } : {};
    if (terminal && typeof terminal === "object") {
      if (!Object.keys(base).length) return { ...terminal };
      for (const [key, value] of Object.entries(terminal)) {
        if (value !== null || !(key in base) || key === "changed") {
          base[key] = value;
        }
      }
    }
    return base;
  }

  async _result(method, params = {}) {
    const frame = await this._request(method, params);
    if (!frame.ok) throw new RpcError(String(frame.error || `${method} failed`), frame);
    return frame.result || {};
  }

  _failAll(error) {
    for (const [id, waiter] of this.pending) {
      this.pending.delete(id);
      clearTimeout(waiter.timer);
      waiter.reject(error);
    }
  }

  hello() {
    return this._result("hello");
  }

  status() {
    return this._result("status");
  }

  async usage(options = {}) {
    const params = {
      scope: String(options.scope || "session"),
      timezone: String(options.timezone || "UTC"),
    };
    const sessionId = options.sessionId ?? options.session_id;
    if (sessionId) params.session_id = String(sessionId);
    const rootTaskId = options.rootTaskId ?? options.root_task_id ?? options.tree;
    if (rootTaskId) params.root_task_id = String(rootTaskId);
    const projectId = options.projectId ?? options.project_id;
    if (projectId) params.project_id = String(projectId);
    const campaignId = options.campaignId ?? options.campaign_id;
    if (campaignId) params.campaign_id = String(campaignId);
    if (options.day) params.day = String(options.day);
    if (options.breakdowns !== undefined) {
      if (typeof options.breakdowns === "string") {
        params.breakdowns = options.breakdowns
          .split(",").map((part) => part.trim()).filter(Boolean);
      } else if (Array.isArray(options.breakdowns)) {
        params.breakdowns = options.breakdowns.map((part) => String(part));
      }
    }
    return this._result("usage", params);
  }

  async ask(task, options = {}) {
    const params = {
      task: String(task),
      apply: Boolean(options.apply),
      events: options.events !== false,
    };
    if (options.refine) params.refine = true;
    if (options.plan !== undefined) params.plan = Boolean(options.plan);
    const { frame, summary } = await this._requestWithSummary("ask", params);
    if (!frame.ok) throw new RpcError(String(frame.error || "ask failed"), frame);
    const result = this._mergeAskPayload(frame, summary);
    return {
      reply: String(result.reply || ""),
      applied: Boolean(result.applied),
      changed: Array.isArray(result.changed) ? result.changed : [],
      blockers: Array.isArray(result.blockers) ? result.blockers : [],
      steps: Number(result.steps || 0),
      testsOk: result.tests_ok ?? null,
      cost: result.cost || {},
      raw: result,
    };
  }

  async explain(question) {
    const result = await this._result("explain", { question: String(question) });
    return String(result.reply || "");
  }

  steer(text) {
    return this._result("steer", { text: String(text) });
  }

  permissionReply(requestId, decision) {
    return this._result("permission_reply", {
      request_id: String(requestId),
      decision: String(decision),
    });
  }

  cancel() {
    return this._result("cancel");
  }

  consolidate() {
    return this._result("consolidate");
  }

  switchProfile(profile, kind = "main") {
    return this._result("switch_profile", { profile: String(profile), kind });
  }

  // -- WP-9621 workstream B: owner-only session cutover controls ---------
  // Zero inference: no model, no provider call. Failures raise CutoverError
  // with the structured wp9621.error.v1 payload when the server attached one.

  _cutoverAuthParams(options = {}) {
    const params = {};
    if (options.actor) params.actor = String(options.actor);
    if (options.delegated) params.delegated = true;
    if (options.readOnly ?? options.read_only) params.read_only = true;
    if (options.projectControlled ?? options.project_controlled) {
      params.project_controlled = true;
    }
    const authority = options.authority;
    if (authority && typeof authority === "object") {
      params.authority = { ...authority };
    }
    // WP9621-F08: scope the call to one session's own canonical cutover
    // ledger/ref; the server never falls back to another session's chain.
    const sessionId = options.sessionId ?? options.session_id;
    if (sessionId) params.session_id = String(sessionId);
    return params;
  }

  async _cutoverResult(method, params = {}) {
    const frame = await this._request(method, params);
    if (!frame.ok) {
      const cutover = CutoverError.fromFrame(frame);
      if (cutover) throw cutover;
      throw new RpcError(String(frame.error || `${method} failed`), frame);
    }
    return frame.result || {};
  }

  /** Read the canonical cutover state (stage, counters, next trigger,
   * pending pause, independent caps). Zero inference. */
  cutoverStatus(options = {}) {
    return this._cutoverResult("cutover_status", this._cutoverAuthParams(options));
  }

  /** Owner-only dry-run preview: destinations, credential readiness, prices,
   * context and consequences. Zero inference. */
  cutoverPreview(policy, options = {}) {
    const params = this._cutoverAuthParams(options);
    params.policy = policy && typeof policy === "object" ? policy : {};
    return this._cutoverResult("cutover_preview", params);
  }

  /** Owner-only authorize/save with expected-revision compare-and-swap. */
  cutoverSave(policy, { expectedRevision, explicitStage, ...options } = {}) {
    const params = this._cutoverAuthParams(options);
    params.policy = policy && typeof policy === "object" ? policy : {};
    params.expected_revision = Number(expectedRevision);
    if (explicitStage !== undefined && explicitStage !== null) {
      params.explicit_stage = Number(explicitStage);
    }
    return this._cutoverResult("cutover_save", params);
  }

  /** Explicit owner stage edit; the consequence is returned. */
  cutoverEdit(policy, { expectedRevision, resultingStage, ...options } = {}) {
    const params = this._cutoverAuthParams(options);
    params.policy = policy && typeof policy === "object" ? policy : {};
    params.expected_revision = Number(expectedRevision);
    params.resulting_stage = Number(resultingStage);
    return this._cutoverResult("cutover_edit", params);
  }

  /** Owner-only disable preserving history, liability and hard caps. */
  cutoverDisable({ expectedRevision, ...options } = {}) {
    const params = this._cutoverAuthParams(options);
    params.expected_revision = Number(expectedRevision);
    return this._cutoverResult("cutover_disable", params);
  }

  /** Owner-only monotonic resume from a resumable pause. */
  cutoverResume({ expectedRevision, expectedStageRevision, resumeStage, ...options } = {}) {
    const params = this._cutoverAuthParams(options);
    if (expectedRevision !== undefined && expectedRevision !== null) {
      params.expected_revision = Number(expectedRevision);
    }
    if (expectedStageRevision !== undefined && expectedStageRevision !== null) {
      params.expected_stage_revision = Number(expectedStageRevision);
    }
    if (resumeStage !== undefined && resumeStage !== null) {
      params.resume_stage = Number(resumeStage);
    }
    return this._cutoverResult("cutover_resume", params);
  }

  stderrText() {
    return this.stderrTail.slice(-5).join(" | ") || "(no stderr)";
  }

  async close() {
    if (this.closed) return;
    this.closed = true;
    const child = this.child;
    if (!child) return;
    try {
      child.stdin.end();
    } catch {
      /* already closed */
    }
    await new Promise((resolve) => {
      let settled = false;
      const done = () => {
        if (settled) return;
        settled = true;
        resolve();
      };
      const timer = setTimeout(() => {
        try {
          child.kill();
        } catch {
          /* already gone */
        }
        done();
      }, 2000);
      child.once("exit", () => {
        clearTimeout(timer);
        done();
      });
    });
    this.child = null;
  }
}

export default PedacitoClient;
