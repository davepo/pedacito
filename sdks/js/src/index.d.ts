/**
 * Type definitions for the Pedacito JSONL-RPC client.
 *
 * Zero runtime dependencies; the implementation uses only Node built-ins
 * (`node:child_process`, `node:readline`, `node:events`).
 */

import { EventEmitter } from "node:events";

export declare const PROTOCOL_VERSION: "0.5.2";
export declare const DECISIONS: readonly string[];

export interface PermissionRequest {
  readonly kind: "permission_request";
  readonly request_id: string;
  readonly req_id: string;
  readonly category: string;
  readonly key: string;
  readonly detail?: string;
  readonly action_summary?: string;
  readonly risk_level?: string;
  readonly decision_vocabulary?: readonly string[];
  readonly timeout_seconds?: number;
  readonly [extra: string]: unknown;
}

export interface RpcEvent {
  readonly kind: string;
  readonly id?: number | string | null;
  readonly req_id?: string;
  readonly t?: number;
  readonly [extra: string]: unknown;
}

export interface RpcResponse {
  readonly kind: "rpc_response";
  readonly id: number | string | null;
  readonly method?: string;
  readonly ok: boolean;
  readonly result?: Record<string, unknown>;
  readonly error?: string;
}

export interface AskResult {
  readonly reply: string;
  readonly applied: boolean;
  readonly changed: readonly string[];
  readonly blockers: readonly string[];
  readonly steps: number;
  readonly testsOk: boolean | null;
  readonly cost: Record<string, unknown>;
  readonly raw: Record<string, unknown>;
}

export interface UsageOptions {
  scope?: "session" | "tree" | "project" | "campaign" | "day";
  timezone?: string;
  sessionId?: string;
  session_id?: string;
  rootTaskId?: string;
  root_task_id?: string;
  tree?: string;
  projectId?: string;
  project_id?: string;
  campaignId?: string;
  campaign_id?: string;
  day?: string;
  breakdowns?: readonly string[] | string;
}

export interface UsageReport {
  readonly schema_version: number;
  readonly contract: "wp9619.usage-report.v1";
  readonly identity: Record<string, unknown>;
  readonly coverage: Record<string, unknown>;
  readonly summary: Record<string, unknown>;
  readonly detail: Record<string, unknown>;
  readonly rule_counters: Record<string, unknown>;
  readonly headroom: Record<string, unknown>;
  readonly statement_comparison: unknown;
  readonly warnings: readonly string[];
  readonly [extra: string]: unknown;
}

export interface AskOptions {
  apply?: boolean;
  refine?: boolean;
  plan?: boolean;
  events?: boolean;
}

export interface ClientOptions {
  profile?: string;
  configPath?: string;
  instance?: string;
  pythonExe?: string;
  timeoutMs?: number;
  onPermission?: (
    request: PermissionRequest,
  ) => string | Promise<string>;
  argv?: readonly string[];
}

export declare class PedacitoError extends Error {}
export declare class RpcError extends PedacitoError {
  readonly frame: Record<string, unknown>;
}
export declare class ProtocolMismatchError extends PedacitoError {}

/** Caller-declared posture for WP-9621 cutover calls. Omitted flags mean
 * "act as the local owner surface"; descendant/read-only/project-controlled
 * clients pass them and the server refuses policy writes. */
export interface CutoverOptions {
  actor?: string;
  delegated?: boolean;
  readOnly?: boolean;
  read_only?: boolean;
  projectControlled?: boolean;
  project_controlled?: boolean;
  authority?: Record<string, unknown>;
  /** WP9621-F08: scope the call to one session's own canonical cutover
   * ledger/ref; the server never falls back to another session's chain. */
  sessionId?: string;
  session_id?: string;
}

/** A structured WP-9621 `wp9621.error.v1` failure. */
export declare class CutoverError extends PedacitoError {
  readonly code: string;
  readonly reasons: readonly string[];
  readonly details: Record<string, unknown>;
  readonly pause: Record<string, unknown> | null;
  readonly frame: Record<string, unknown>;
  readonly paused: boolean;
  readonly stale: boolean;
  toDict(): Record<string, unknown>;
  static fromFrame(frame: Record<string, unknown>): CutoverError | null;
}

export interface CutoverSaveOptions extends CutoverOptions {
  expectedRevision: number;
  explicitStage?: number;
}
export interface CutoverEditOptions extends CutoverOptions {
  expectedRevision: number;
  resultingStage: number;
}
export interface CutoverDisableOptions extends CutoverOptions {
  expectedRevision: number;
}
export interface CutoverResumeOptions extends CutoverOptions {
  expectedRevision?: number;
  expectedStageRevision?: number;
  resumeStage?: number;
}

export declare class PedacitoClient extends EventEmitter {
  constructor(project?: string, options?: ClientOptions);
  readonly project: string;
  helloResult: Record<string, unknown> | null;
  start(): Promise<Record<string, unknown>>;
  close(): Promise<void>;
  hello(): Promise<Record<string, unknown>>;
  status(): Promise<Record<string, unknown>>;
  usage(options?: UsageOptions): Promise<UsageReport>;
  ask(task: string, options?: AskOptions): Promise<AskResult>;
  explain(question: string): Promise<string>;
  steer(text: string): Promise<Record<string, unknown>>;
  permissionReply(
    requestId: string,
    decision: string,
  ): Promise<Record<string, unknown>>;
  cancel(): Promise<Record<string, unknown>>;
  consolidate(): Promise<Record<string, unknown>>;
  switchProfile(
    profile: string,
    kind?: "main" | "scout",
  ): Promise<Record<string, unknown>>;
  cutoverStatus(options?: CutoverOptions): Promise<Record<string, unknown>>;
  cutoverPreview(
    policy: Record<string, unknown>,
    options?: CutoverOptions,
  ): Promise<Record<string, unknown>>;
  cutoverSave(
    policy: Record<string, unknown>,
    options: CutoverSaveOptions,
  ): Promise<Record<string, unknown>>;
  cutoverEdit(
    policy: Record<string, unknown>,
    options: CutoverEditOptions,
  ): Promise<Record<string, unknown>>;
  cutoverDisable(options: CutoverDisableOptions): Promise<Record<string, unknown>>;
  cutoverResume(options?: CutoverResumeOptions): Promise<Record<string, unknown>>;
  stderrText(): string;
  on(event: "event", listener: (frame: RpcEvent) => void): this;
  on(event: "stderr", listener: (line: string) => void): this;
  on(event: "close", listener: () => void): this;
}

export declare function buildArgv(
  project?: string,
  options?: ClientOptions,
): string[];

export default PedacitoClient;
