import * as vscode from "vscode";
import { ChildProcessWithoutNullStreams, spawn } from "node:child_process";
import * as readline from "node:readline";

type RpcFrame = {
  jsonrpc?: string;
  id?: string | number;
  method?: string;
  params?: any;
  result?: any;
  error?: any;
};

let child: ChildProcessWithoutNullStreams | undefined;
let nextId = 1;
let activeSession = "";
let output: vscode.OutputChannel;
const pending = new Map<number, {
  resolve: (value: any) => void;
  reject: (error: Error) => void;
}>();
const diffDocuments = new Map<string, string>();

function send(frame: object): void {
  if (!child || child.killed) {
    throw new Error("Pedacito ACP process is not running");
  }
  child.stdin.write(`${JSON.stringify(frame)}\n`);
}

function request(method: string, params: object = {}): Promise<any> {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject });
    try {
      send({ jsonrpc: "2.0", id, method, params });
    } catch (error) {
      pending.delete(id);
      reject(error);
    }
  });
}

async function showPermission(frame: RpcFrame): Promise<void> {
  const params = frame.params || {};
  const options = (params.options || []).map((item: any) => ({
    label: String(item.name || item.optionId || "Reject"),
    optionId: String(item.optionId || "reject_once")
  }));
  const selected = await vscode.window.showQuickPick(options, {
    title: "Pedacito permission request",
    placeHolder: String(params.toolCall?.title || "Allow this action?")
  });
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

function handle(frame: RpcFrame): void {
  if (frame.method === "session/request_permission") {
    void showPermission(frame).catch(error =>
      output.appendLine(`Permission prompt failed: ${String(error)}`));
    return;
  }
  if (frame.method === "session/update") {
    const update = frame.params?.update;
    if (update?.sessionUpdate === "diff_preview") {
      void showDiff(update).catch(error =>
        output.appendLine(`Diff preview failed: ${String(error)}`));
    }
    return;
  }
  if (frame.id !== undefined) {
    const slot = pending.get(Number(frame.id));
    if (!slot) {
      return;
    }
    pending.delete(Number(frame.id));
    if (frame.error) {
      slot.reject(new Error(String(frame.error.message || "ACP request failed")));
    } else {
      slot.resolve(frame.result);
    }
  }
}

async function treeQuickPick(): Promise<void> {
  if (!activeSession) {
    vscode.window.showInformationMessage("Start a Pedacito session first.");
    return;
  }
  const tree = await request("session/tree", { sessionId: activeSession });
  const items = (tree.branches || []).map((branch: any) => ({
    label: `${branch.branchName === tree.activeBranch ? "● " : ""}${branch.branchName}`,
    description: branch.headTurnId || "empty branch",
    detail: branch.summary || ""
  }));
  for (const turn of tree.turns || []) {
    items.push({
      label: `${turn.role}: ${String(turn.content || "").replace(/\s+/g, " ").slice(0, 90)}`,
      description: `${turn.branchName} · ${turn.turnId}`,
      detail: turn.checkpointId ? `checkpoint ${turn.checkpointId}` : ""
    });
  }
  await vscode.window.showQuickPick(items, {
    title: "Pedacito session tree",
    placeHolder: "Branches and turns"
  });
}

async function sendPrompt(): Promise<void> {
  if (!activeSession) {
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
  await vscode.window.withProgress({
    location: vscode.ProgressLocation.Notification,
    title: "Pedacito is working…",
    cancellable: false
  }, async () => {
    const result = await request("session/prompt", {
      sessionId: activeSession,
      prompt: [{ type: "text", text: prompt }]
    });
    output.appendLine(`Task finished (${String(result?.stopReason || "unknown")}).`);
  });
}

export async function activate(context: vscode.ExtensionContext): Promise<void> {
  output = vscode.window.createOutputChannel("Pedacito ACP");
  context.subscriptions.push(output);
  context.subscriptions.push(vscode.workspace.registerTextDocumentContentProvider(
    "pedacito-diff",
    { provideTextDocumentContent: uri => diffDocuments.get(uri.toString()) || "" }
  ));
  context.subscriptions.push(vscode.commands.registerCommand(
    "pedacito.tree", () => treeQuickPick()
  ));
  context.subscriptions.push(vscode.commands.registerCommand(
    "pedacito.prompt", () => sendPrompt()
  ));

  const executable = vscode.workspace.getConfiguration("pedacito")
    .get<string>("executable", "pedacito");
  const cwd = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
  if (!cwd) {
    vscode.window.showWarningMessage("Open a workspace to start Pedacito ACP.");
    return;
  }
  // No shell is involved: the executable and argument vector are passed
  // directly to the OS process API.
  child = spawn(executable, ["acp"], {
    cwd,
    stdio: ["pipe", "pipe", "pipe"],
    shell: false
  });
  child.stderr.on("data", data => output.append(data.toString()));
  child.on("error", error => output.appendLine(`ACP process error: ${error.message}`));
  child.on("exit", code => {
    for (const slot of pending.values()) {
      slot.reject(new Error(`Pedacito ACP exited (${code ?? "unknown"})`));
    }
    pending.clear();
    activeSession = "";
  });
  const lines = readline.createInterface({ input: child.stdout });
  lines.on("line", line => {
    try {
      handle(JSON.parse(line) as RpcFrame);
    } catch (error) {
      output.appendLine(`Invalid ACP frame: ${String(error)}`);
    }
  });

  try {
    await request("initialize", { protocolVersion: 1, clientCapabilities: {} });
    const session = await request("session/new", { cwd });
    activeSession = String(session.sessionId || "");
    output.appendLine(`Connected to Pedacito ACP session ${activeSession}.`);
  } catch (error) {
    output.appendLine(`Could not initialize Pedacito ACP: ${String(error)}`);
  }

  context.subscriptions.push({
    dispose: () => {
      if (child && !child.killed) {
        child.stdin.end();
        child.kill();
      }
      child = undefined;
    }
  });
}

export function deactivate(): void {
  if (child && !child.killed) {
    child.stdin.end();
    child.kill();
  }
  child = undefined;
}
