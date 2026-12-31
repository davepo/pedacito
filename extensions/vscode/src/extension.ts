import * as vscode from "vscode";
import { ChildProcessWithoutNullStreams, spawn } from "node:child_process";
import * as readline from "node:readline";

// ---------------------------------------------------------------------------
// WP-91003 (Slice 9B): thin ACP client with
//   * streaming output (agent_message_chunk / agent_thought_chunk),
//   * structured tool cards (tool_call / tool_call_update),
//   * deterministic in-flight cancellation (session/cancel sent exactly once,
//     exactly one terminal result per prompt request),
//   * automatic ACP crash recovery (bounded reconnects + backoff, stale
//     approvals never forwarded to a new child, one result per request id,
//     stale session/update frames from an old child dropped).
// The spawn stays argv-only (shell: false) and everything else (tree, diff
// preview) keeps working as before.
// ---------------------------------------------------------------------------

type RpcFrame = {
  jsonrpc?: string;
  id?: string | number;
  method?: string;
  params?: any;
  result?: any;
  error?: { code?: number; message?: string } | any;
};

type ToolCard = {
  toolCallId: string;
  title: string;
  kind: string;
  status: string;
  rawInput: string;
  rawOutput: string;
};

type Slot = {
  gen: number;
  id: number;
  key: string;
  resolve: (value: any) => void;
  reject: (error: Error) => void;
  settled: boolean;
  finalized: boolean;
  isPrompt: boolean;
  cancelSent: boolean;
  timer: ReturnType<typeof setTimeout> | undefined;
  sessionId: string;
};

const MAX_RECONNECTS = 3;
const RECONNECT_BACKOFF_MS = [1000, 2500, 5000];
const CANCEL_FINALIZE_MS = 10000;
const RAW_PREVIEW_LIMIT = 4000;

let child: ChildProcessWithoutNullStreams | undefined;
let nextId = 1;
// Bumped on every child spawn; frames and RPC slots are tagged with the
// generation they belong to so a respawned child never sees stale traffic.
let generation = 0;
let activeSession = "";
let degraded = false;
let disposed = false;
let reconnectAttempt = 0;
let reconnectTimer: ReturnType<typeof setTimeout> | undefined;
let output: vscode.OutputChannel | undefined;
let panel: vscode.WebviewPanel | undefined;

// One-result-per-request correlation map keyed by "generation:jsonrpc-id".
const pending = new Map<string, Slot>();
// Client-side permission requests still awaiting a QuickPick answer.
const pendingPerms = new Map<string, number>();
const diffDocuments = new Map<string, string>();
const toolCalls = new Map<string, ToolCard>();

function log(line: string): void {
  output?.appendLine(line);
}

// --------------------------------------------------------------- transport ---
function send(frame: object): void {
  if (!child || child.killed) {
    throw new Error("Pedacito ACP process is not running");
  }
  child.stdin.write(`${JSON.stringify(frame)}\n`);
}

function keyOf(gen: number, id: string | number): string {
  return `${gen}:${id}`;
}

function settle(slot: Slot, value?: any, error?: Error): void {
  // Idempotent: guarantees exactly one settle per request slot, so late
  // duplicate terminal frames are ignored instead of double-resolving.
  if (slot.settled) {
    return;
  }
  slot.settled = true;
  if (slot.timer) {
    clearTimeout(slot.timer);
    slot.timer = undefined;
  }
  pending.delete(slot.key);
  if (error) {
    slot.reject(error);
  } else {
    slot.resolve(value);
  }
}

function request(
  method: string,
  params: object = {},
  opts: {
    isPrompt?: boolean;
    sessionId?: string;
    token?: vscode.CancellationToken;
  } = {}
): Promise<any> {
  const id = nextId++;
  const slot: Slot = {
    gen: generation,
    id,
    key: keyOf(generation, id),
    resolve: () => undefined,
    reject: () => undefined,
    settled: false,
    finalized: false,
    isPrompt: opts.isPrompt === true,
    cancelSent: false,
    timer: undefined,
    sessionId: String(opts.sessionId || "")
  };
  return new Promise((resolve, reject) => {
    slot.resolve = resolve;
    slot.reject = reject;
    pending.set(slot.key, slot);
    if (opts.token) {
      opts.token.onCancellationRequested(() => cancelPrompt(slot));
    }
    try {
      send({ jsonrpc: "2.0", id, method, params });
    } catch (error) {
      settle(
        slot,
        undefined,
        error instanceof Error ? error : new Error(String(error))
      );
    }
  });
}

// ------------------------------------------------------------ cancellation ---
function cancelPrompt(slot: Slot): void {
  if (slot.settled || slot.cancelSent) {
    return;
  }
  slot.cancelSent = true;
  try {
    if (slot.gen === generation && child && !child.killed) {
      const params: Record<string, unknown> = {
        sessionId: slot.sessionId || activeSession
      };
      if (slot.sessionId) {
        params.requestId = slot.id;
      }
      send({ jsonrpc: "2.0", method: "session/cancel", params });
      log(`Cancellation sent once for prompt request ${slot.id}.`);
    }
  } catch (error) {
    log(`Cancellation could not be sent: ${String(error)}`);
  }
  // Deterministic finalization: the agent answers with a terminal frame, or
  // this local grace timer settles the slot (exactly one terminal result per
  // prompt request either way).
  if (!slot.settled) {
    slot.timer = setTimeout(() => {
      if (!slot.settled) {
        finalizePrompt(slot, { result: { stopReason: "cancelled" } });
      }
    }, CANCEL_FINALIZE_MS);
  }
}

function cancelActivePrompt(): void {
  let cancelled = 0;
  for (const [, slot] of Array.from(pending)) {
    if (slot.isPrompt && !slot.settled) {
      cancelPrompt(slot);
      cancelled++;
    }
  }
  if (!cancelled) {
    vscode.window.showInformationMessage("No Pedacito prompt is in flight.");
  }
}

function finalizePrompt(slot: Slot, frame: RpcFrame): void {
  if (slot.finalized || slot.settled) {
    // Late duplicate terminal frame for an already-final request.
    log(`Ignored duplicate terminal frame for request ${slot.id}.`);
    return;
  }
  slot.finalized = true;
  if (frame.error) {
    settle(
      slot,
      undefined,
      new Error(String(frame.error.message || "ACP request failed"))
    );
  } else {
    settle(slot, frame.result);
  }
}

// -------------------------------------------------------------- streaming ----
function textOfBlocks(content: any): string {
  if (content === null || content === undefined) {
    return "";
  }
  const blocks = Array.isArray(content) ? content : [content];
  return blocks
    .map((b: any) => (b && typeof b.text === "string" ? b.text : ""))
    .join("");
}

function truncate(text: string, limit: number): string {
  return text.length > limit ? text.slice(0, limit) + " \u2026" : text;
}

function appendStream(text: string, thought: boolean): void {
  if (!text) {
    return;
  }
  output?.append(text);
  postPanel({ type: thought ? "thought" : "text", text });
}

function upsertToolCard(update: any): void {
  const id = String(update?.toolCallId ?? "");
  if (!id) {
    return;
  }
  const prev = toolCalls.get(id);
  const card: ToolCard = {
    toolCallId: id,
    title: String(update?.title ?? prev?.title ?? "Tool call"),
    kind: String(update?.kind ?? prev?.kind ?? ""),
    status: String(update?.status ?? prev?.status ?? ""),
    rawInput: truncate(
      JSON.stringify(update?.rawInput ?? prev?.rawInput ?? null),
      RAW_PREVIEW_LIMIT
    ),
    rawOutput: truncate(
      typeof update?.rawOutput === "string"
        ? update.rawOutput
        : JSON.stringify(update?.rawOutput ?? prev?.rawOutput ?? null),
      RAW_PREVIEW_LIMIT
    )
  };
  toolCalls.set(id, card);
  output?.appendLine(
    `Tool ${card.title} [${card.kind || "tool"}] ${card.status || "…"}\n` +
      `  input: ${card.rawInput}\n  output: ${card.rawOutput}`
  );
  postPanel({ type: "tool", tool: card });
}

function handleSessionUpdate(update: any): void {
  const kind = update?.sessionUpdate;
  if (kind === "agent_message_chunk") {
    appendStream(textOfBlocks(update.content), false);
    return;
  }
  if (kind === "agent_thought_chunk") {
    appendStream(textOfBlocks(update.content), true);
    return;
  }
  if (kind === "tool_call" || kind === "tool_call_update") {
    upsertToolCard(update);
    return;
  }
  if (kind === "diff_preview") {
    void showDiff(update).catch(error =>
      log(`Diff preview failed: ${String(error)}`)
    );
  }
}

// ----------------------------------------------------------------- webview ---
function postPanel(message: object): void {
  void panel?.webview.postMessage(message);
}

function panelHtml(): string {
  return `<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><style>
  body { font-family: var(--vscode-editor-font-family, monospace); font-size: 13px;
         color: var(--vscode-editor-foreground); margin: 8px; }
  .turn { font-weight: bold; margin: 10px 0 4px; white-space: pre-wrap; }
  .msg, .thought { white-space: pre-wrap; margin: 2px 0; }
  .thought { opacity: 0.75; font-style: italic; }
  .tool { border: 1px solid var(--vscode-panel-border, #8884); border-radius: 4px;
          padding: 6px 8px; margin: 6px 0; white-space: pre-wrap; }
  .done { color: var(--vscode-testing-iconPassed, #4caf50); margin: 6px 0; }
  .status { opacity: 0.8; margin: 4px 0; }
  .err { color: var(--vscode-errorForeground, #f66); margin: 4px 0; }
</style></head>
<body><div id="log"></div>
<script>
  const vs = acquireVsCodeApi();
  const logEl = document.getElementById("log");
  let lastNode = null;
  let lastKind = "";
  function add(kind, text) {
    if ((kind === "msg" || kind === "thought") && lastKind === kind && lastNode) {
      lastNode.textContent += text;
    } else {
      const d = document.createElement("div");
      d.className = kind === "msg" ? "msg" : kind;
      d.textContent = text;
      logEl.appendChild(d);
      lastNode = d;
      lastKind = kind;
    }
    window.scrollTo(0, document.body.scrollHeight);
  }
  window.addEventListener("message", (e) => {
    const m = e.data;
    if (m.type === "text") add("msg", m.text);
    else if (m.type === "thought") add("thought", "\\u2026 " + m.text);
    else if (m.type === "turn") add("turn", "\\u25B6 " + m.text);
    else if (m.type === "tool") {
      add("tool", "\\uD83D\\uDD27 " + m.tool.title +
        " [" + (m.tool.kind || "tool") +
        (m.tool.status ? ", " + m.tool.status : "") + "]" +
        "\\ninput: " + m.tool.rawInput +
        (m.tool.rawOutput ? "\\noutput: " + m.tool.rawOutput : ""));
      lastKind = "tool";
    }
    else if (m.type === "done") add("done", "\\u2713 finished (" + m.stopReason + ")");
    else if (m.type === "status") add(m.degraded ? "err" : "status", m.text);
  });
</script></body></html>`;
}

function getPanel(): vscode.WebviewPanel {
  if (panel) {
    return panel;
  }
  panel = vscode.window.createWebviewPanel(
    "pedacitoSession",
    "Pedacito Session",
    { viewColumn: vscode.ViewColumn.Beside, preserveFocus: true },
    { enableScripts: true, retainContextWhenHidden: true }
  );
  panel.webview.html = panelHtml();
  panel.onDidDispose(() => {
    panel = undefined;
  });
  return panel;
}

// -------------------------------------------------------------- permissions ---
async function showPermission(frame: RpcFrame, gen: number): Promise<void> {
  const params = frame.params || {};
  const options = (params.options || []).map((item: any) => ({
    label: String(item.name || item.optionId || "Reject"),
    optionId: String(item.optionId || "reject_once")
  }));
  const permKey = keyOf(gen, frame.id ?? "");
  pendingPerms.set(permKey, gen);
  let selected: { label: string; optionId: string } | undefined;
  try {
    selected = await vscode.window.showQuickPick(options, {
      title: "Pedacito permission request",
      placeHolder: String(params.toolCall?.title || "Allow this action?")
    });
  } finally {
    // Stale-approval rejection: if the child crashed, a reconnect happened or
    // the permission was already cleared, this answer must never be sent to a
    // new child. pendingPerms is wiped for the dead generation on crash.
    const stillValid = pendingPerms.get(permKey) === gen && gen === generation;
    pendingPerms.delete(permKey);
    if (!stillValid) {
      log("Dropped a stale permission prompt (child/session changed).");
      return;
    }
  }
  send({
    jsonrpc: "2.0",
    id: frame.id,
    result: {
      outcome: selected
        ? { outcome: "selected", optionId: selected.optionId }
        : { outcome: "cancelled" }
    }
  });
}

// ------------------------------------------------------------------- diffs ----
async function showDiff(update: any): Promise<void> {
  const file = String(update.file || "changed file");
  const uri = vscode.Uri.from({
    scheme: "pedacito-diff",
    path: `/${encodeURIComponent(file)}`,
    query: String(Date.now())
  });
  diffDocuments.set(uri.toString(), String(update.unifiedDiff || ""));
  const document = await vscode.workspace.openTextDocument(uri);
  await vscode.window.showTextDocument(document, { preview: true });
}

// ----------------------------------------------------------------- inbound ----
function handle(frame: RpcFrame, gen: number): void {
  // Drop everything from a superseded child generation.
  if (gen !== generation) {
    return;
  }
  if (frame.method === "session/request_permission") {
    void showPermission(frame, gen).catch(error =>
      log(`Permission prompt failed: ${String(error)}`)
    );
    return;
  }
  if (frame.method === "session/update") {
    handleSessionUpdate(frame.params?.update);
    return;
  }
  if (frame.id === undefined) {
    return;
  }
  const slot = pending.get(keyOf(gen, frame.id));
  if (!slot) {
    // Unknown id (already settled or never ours): one result per request.
    return;
  }
  if (slot.isPrompt) {
    finalizePrompt(slot, frame);
    return;
  }
  if (frame.error) {
    settle(
      slot,
      undefined,
      new Error(String(frame.error.message || "ACP request failed"))
    );
  } else {
    settle(slot, frame.result);
  }
}

// ---------------------------------------------------------- crash recovery ----
function onChildDown(gen: number, why: string): void {
  if (gen !== generation || disposed) {
    return;
  }
  degraded = true;
  // 1) Reject every in-flight RPC slot with a clear error (settle is
  //    idempotent, so slots already finalized keep their first result).
  for (const [, slot] of Array.from(pending)) {
    if (slot.gen === gen && !slot.settled) {
      settle(
        slot,
        undefined,
        new Error(`Pedacito ACP ${why} while the request was in flight`)
      );
    }
  }
  // 2) Stale-approval rejection: forget permission prompts owned by the dead
  //    child so a pending QuickPick answer can never reach a new child.
  for (const [permKey, permGen] of Array.from(pendingPerms)) {
    if (permGen === gen) {
      pendingPerms.delete(permKey);
    }
  }
  // 3) The old session is gone: stale session/update frames are dropped by
  //    the generation guard in handle().
  activeSession = "";
  toolCalls.clear();
  log(`Pedacito ACP ${why}.`);
  postPanel({
    type: "status",
    degraded: true,
    text: `Pedacito ACP ${why} — recovering\u2026`
  });
  if (reconnectTimer) {
    return; // a respawn is already scheduled
  }
  if (reconnectAttempt >= MAX_RECONNECTS) {
    log(
      `Reconnect limit (${MAX_RECONNECTS}) reached; Pedacito ACP stays ` +
        "degraded. Use \u201cPedacito: Reconnect\u201d to try again."
    );
    postPanel({
      type: "status",
      degraded: true,
      text: "Pedacito ACP is degraded: reconnect limit reached. " +
        "Run \u201cPedacito: Reconnect\u201d to try again."
    });
    return;
  }
  const delay =
    RECONNECT_BACKOFF_MS[
      Math.min(reconnectAttempt, RECONNECT_BACKOFF_MS.length - 1)
    ];
  reconnectAttempt += 1;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = undefined;
    if (!disposed) {
      spawnChild();
    }
  }, delay);
}

function spawnChild(): void {
  if (disposed) {
    return;
  }
  const executable = vscode.workspace
    .getConfiguration("pedacito")
    .get<string>("executable", "pedacito");
  const cwd = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
  if (!cwd) {
    vscode.window.showWarningMessage(
      "Open a workspace to start Pedacito ACP."
    );
    return;
  }
  generation += 1;
  const gen = generation;
  degraded = true;
  // No shell is involved: the executable and argument vector are passed
  // directly to the OS process API (argv only, shell: false).
  child = spawn(executable, ["acp"], {
    cwd,
    stdio: ["pipe", "pipe", "pipe"],
    shell: false
  });
  child.stderr.on("data", data => output?.append(data.toString()));
  child.on("error", (error: Error) =>
    onChildDown(gen, `process error: ${error.message}`)
  );
  child.on("exit", (code: number | null) =>
    onChildDown(gen, `exited (code ${code ?? "unknown"})`)
  );
  const lines = readline.createInterface({ input: child.stdout });
  lines.on("line", line => {
    try {
      handle(JSON.parse(line) as RpcFrame, gen);
    } catch (error) {
      output?.appendLine(`Invalid ACP frame: ${String(error)}`);
    }
  });
  void initializeChild(gen, cwd);
}

async function initializeChild(gen: number, cwd: string): Promise<void> {
  try {
    await request("initialize", { protocolVersion: 1, clientCapabilities: {} });
    const session = await request("session/new", { cwd });
    if (gen !== generation || disposed) {
      return; // superseded by a newer generation
    }
    activeSession = String(session?.sessionId || "");
    degraded = false;
    reconnectAttempt = 0;
    output?.appendLine(
      `Connected to Pedacito ACP session ${activeSession} (generation ${gen}).`
    );
    postPanel({ type: "status", degraded: false, text: `Connected (session ${activeSession}).` });
  } catch (error) {
    output?.appendLine(`Could not initialize Pedacito ACP: ${String(error)}`);
  }
}

function connectNow(): void {
  reconnectAttempt = 0;
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = undefined;
  }
  if (child && !child.killed) {
    // Give up on the current child before spawning a fresh one.
    child.kill();
  }
  spawnChild();
}

// -------------------------------------------------------------- commands ------
async function treeQuickPick(): Promise<void> {
  if (!activeSession) {
    vscode.window.showInformationMessage("Start a Pedacito session first.");
    return;
  }
  const tree = await request("session/tree", { sessionId: activeSession });
  const items = (tree.branches || []).map((branch: any) => ({
    label: `${branch.branchName === tree.activeBranch ? "\u25CF " : ""}${branch.branchName}`,
    description: branch.headTurnId || "empty branch",
    detail: branch.summary || ""
  }));
  for (const turn of tree.turns || []) {
    items.push({
      label: `${turn.role}: ${String(turn.content || "").replace(/\s+/g, " ").slice(0, 90)}`,
      description: `${turn.branchName} \u00B7 ${turn.turnId}`,
      detail: turn.checkpointId ? `checkpoint ${turn.checkpointId}` : ""
    });
  }
  await vscode.window.showQuickPick(items, {
    title: "Pedacito session tree",
    placeHolder: "Branches and turns"
  });
}

async function sendPrompt(): Promise<void> {
  if (!activeSession || degraded) {
    vscode.window.showInformationMessage("Pedacito ACP is not connected.");
    return;
  }
  const prompt = await vscode.window.showInputBox({
    title: "Pedacito ACP",
    prompt: "What should Pedacito do?",
    ignoreFocusOut: true
  });
  if (!prompt?.trim()) {
    return;
  }
  const sessionId = activeSession;
  getPanel();
  postPanel({ type: "turn", text: prompt });
  try {
    const result = await vscode.window.withProgress(
      {
        location: vscode.ProgressLocation.Notification,
        title: "Pedacito is working\u2026",
        cancellable: true
      },
      (_progress, token) =>
        request(
          "session/prompt",
          { sessionId, prompt: [{ type: "text", text: prompt }] },
          { isPrompt: true, sessionId, token }
        )
    );
    const stop = String(result?.stopReason || "unknown");
    output?.appendLine(`Task finished (${stop}).`);
    postPanel({ type: "done", stopReason: stop });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    output?.appendLine(`Task failed: ${message}`);
    postPanel({ type: "status", degraded: true, text: message });
    void vscode.window.showErrorMessage(`Pedacito: ${message}`);
  }
}

// -------------------------------------------------------------- lifecycle -----
export async function activate(context: vscode.ExtensionContext): Promise<void> {
  output = vscode.window.createOutputChannel("Pedacito ACP");
  context.subscriptions.push(output);
  context.subscriptions.push(
    vscode.workspace.registerTextDocumentContentProvider("pedacito-diff", {
      provideTextDocumentContent: uri => diffDocuments.get(uri.toString()) || ""
    })
  );
  context.subscriptions.push(
    vscode.commands.registerCommand("pedacito.tree", () => treeQuickPick()),
    vscode.commands.registerCommand("pedacito.prompt", () => sendPrompt()),
    vscode.commands.registerCommand("pedacito.cancel", () => cancelActivePrompt()),
    vscode.commands.registerCommand("pedacito.connect", () => connectNow())
  );
  spawnChild();
  context.subscriptions.push({
    dispose: () => {
      disposed = true;
      if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = undefined;
      }
      if (child && !child.killed) {
        child.stdin.end();
        child.kill();
      }
      child = undefined;
    }
  });
}

export function deactivate(): void {
  disposed = true;
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = undefined;
  }
  if (child && !child.killed) {
    child.stdin.end();
    child.kill();
  }
  child = undefined;
}
