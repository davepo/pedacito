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
import { readFileSync } from "node:fs";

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
