/**
 * Optional Node conformance test for the external Pedacito JS SDK.
 *
 * Run with:  node --test sdks/js/test/
 *
 * The static checks always run (fixture version, exports and method surface).
 * A live wire test runs only when `PEDCATO_CONFORMANCE_ARGV` names a full
 * JSON argv for a JSONL-RPC server process, for example the Python fake
 * server used by tests/test_sdk_conformance.py:
 *
 *   PEDCATO_CONFORMANCE_ARGV='["python","/tmp/fake_rpc.py"]' node --test sdks/js/test/
 *
 * Python's test suite never invokes Node, so core CI needs no Node install.
 */
import test from "node:test";
import assert from "node:assert/strict";
import {
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import * as sdk from "../src/index.mjs";

const fixtureUrl = new URL(
  "../../../tests/fixtures/rpc_conformance_v052.json",
  import.meta.url,
);
const fixture = JSON.parse(readFileSync(fixtureUrl, "utf8"));

test("fixture pins the JS SDK protocol version", () => {
  assert.equal(sdk.PROTOCOL_VERSION, "0.5.2");
  assert.equal(fixture.protocol_version, sdk.PROTOCOL_VERSION);
  assert.equal(fixture.schema_version, 1);
  assert.ok(fixture.capabilities.includes("sdk_conformance"));
});

test("exports the documented client surface", () => {
  assert.equal(typeof sdk.PedacitoClient, "function");
  assert.equal(typeof sdk.buildArgv, "function");
  const proto = sdk.PedacitoClient.prototype;
  for (const method of [
    "start",
    "hello",
    "status",
    "ask",
    "explain",
    "steer",
    "permissionReply",
    "cancel",
    "consolidate",
    "switchProfile",
    "close",
  ]) {
    assert.equal(typeof proto[method], "function", `${method} is missing`);
  }
});

test("constructing a client spawns nothing", () => {
  const client = new sdk.PedacitoClient(".", { argv: ["definitely-not-a-real-exe"] });
  assert.equal(client.child, null);
  assert.equal(client.helloResult, null);
});

test("every fixture case names a request or raw line and an expectation", () => {
  assert.ok(Array.isArray(fixture.cases) && fixture.cases.length > 0);
  for (const item of fixture.cases) {
    assert.ok(item.name, "case has no name");
    assert.ok(
      item.request || typeof item.raw === "string",
      `${item.name} has no request`,
    );
    assert.ok(
      (item.expect && item.expect.length) ||
        (item.expect_kinds && item.expect_kinds.length) ||
        item.expect_error,
      `${item.name} has no expectation`,
    );
  }
  const last = fixture.cases[fixture.cases.length - 1];
  assert.equal(last.eof, true, "the EOF case must be last");
});

test(
  "optional live wire conformance",
  { skip: !process.env.PEDCATO_CONFORMANCE_ARGV },
  async () => {
    const argv = JSON.parse(process.env.PEDCATO_CONFORMANCE_ARGV);
    assert.ok(Array.isArray(argv) && argv.length > 0);
    const client = new sdk.PedacitoClient(".", {
      argv,
      onPermission: () => "allow_once",
    });
    try {
      const hello = await client.start();
      assert.equal(hello.protocol_version, fixture.sdk.protocol_version);
      const status = await client.status();
      assert.equal(status.busy, false);
      const ask = await client.ask(fixture.sdk.ask_task);
      assert.equal(ask.reply, fixture.sdk.ask_reply);
      const reply = await client.explain(fixture.sdk.explain_question);
      assert.equal(reply, fixture.sdk.explain_reply);
    } finally {
      await client.close();
    }
  },
);

const FAKE_RPC_SOURCE = `
import fs from "node:fs";
import readline from "node:readline";

const outFile = process.argv[2];
const rl = readline.createInterface({ input: process.stdin });
const emit = (obj) => process.stdout.write(JSON.stringify(obj) + "\\n");

rl.on("line", (line) => {
  const text = String(line || "").trim();
  if (!text) return;
  const msg = JSON.parse(text);
  const id = msg.id;
  const method = String(msg.method || "");
  const params = (msg.params && typeof msg.params === "object") ? msg.params : {};
  if (method === "hello") {
    emit({ kind: "rpc_response", id, method, ok: true, result: {
      protocol_version: "0.5.2",
      capabilities: { sessions: true, sdk_conformance: true },
    }});
  } else if (method === "status") {
    emit({ kind: "rpc_response", id, method, ok: true, result: {
      busy: false, pid: process.pid, protocol_version: "0.5.2",
    }});
  } else if (method === "ask") {
    const task = String(params.task || "");
    if (task === "crash") process.exit(9);
    if (task === "apply") {
      fs.appendFileSync(outFile, "applied " + process.pid + "\\n");
      emit({ kind: "result", id, req_id: String(id), reply: "applied",
             applied: false, changed: null, edits: [] });
      emit({ kind: "rpc_response", id, method, ok: true, result: {
        reply: "applied", applied: true, changed: ["app.py"],
        blockers: [], steps: 1, tests_ok: true, cost: {},
      }});
    } else {
      emit({ kind: "rpc_response", id, method, ok: true, result: {
        reply: "ok", applied: false, changed: [],
      }});
    }
  } else {
    emit({ kind: "rpc_response", id, method, ok: true, result: {} });
  }
});
`;

test("recovers transparently after the spawned rpc worker is killed", async () => {
  const dir = mkdtempSync(join(tmpdir(), "pdc-js-sdk-"));
  const script = join(dir, "fake_rpc.mjs");
  const outFile = join(dir, "writes.txt");
  writeFileSync(script, FAKE_RPC_SOURCE, "utf8");
  const client = new sdk.PedacitoClient(".", {
    argv: [process.execPath, script, outFile],
    timeoutMs: 10000,
  });
  try {
    await client.start();
    const first = await client.ask("apply", { apply: true });
    assert.equal(first.applied, true);
    assert.deepEqual(first.changed, ["app.py"]);
    const pid1 = (await client.status()).pid;
    const oldChild = client.child;
    const exited = new Promise((resolve) => oldChild.once("exit", resolve));
    oldChild.kill("SIGKILL");
    await exited;

    // The idle worker is gone: the next request respawns one and retries once.
    const second = await client.ask("apply", { apply: true });
    assert.equal(second.applied, true);
    assert.deepEqual(second.changed, ["app.py"]);
    const pid2 = (await client.status()).pid;
    assert.notEqual(pid2, pid1);
    const writes = readFileSync(outFile, "utf8")
      .trim().split("\n").filter(Boolean);
    assert.equal(writes.length, 2);
    assert.ok(writes[0].endsWith(String(pid1)));
    assert.ok(writes[1].endsWith(String(pid2)));
  } finally {
    await client.close();
    rmSync(dir, { recursive: true, force: true });
  }
});
