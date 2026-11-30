# Pedacito JS/TS SDK

A thin, **zero-dependency** ESM client for Pedacito's warm JSONL-RPC session.
It wraps one `python -m pedacito rpc` process, so the project index, model
profiles and conversation history stay warm between calls.

This package lives outside the Python distribution. Installing or importing
Pedacito never requires Node.js, and the Python test suite never runs Node:
this SDK is strictly optional.

## Requirements

- Node.js 18 or newer (only for this package).
- Pedacito installed for the same interpreter you point the SDK at
  (`pip install pedacito`, or a checkout with `python -m pedacito`).
- A configured model server for `ask` / `explain` runs.

## Install

```bash
cd sdks/js
npm install          # installs nothing at runtime; only links the package
```

The package declares `"dependencies": {}`. It uses Node built-ins only:
`node:child_process`, `node:readline` and `node:events`.

## Usage

```js
import { PedacitoClient } from "./src/index.mjs";

const client = new PedacitoClient("/path/to/project", {
  profile: "fast",
  onPermission: (request) =>
    request.category === "read" ? "allow_once" : "deny",
});

client.on("event", (frame) => {
  if (frame.kind === "step") console.error("step:", frame.action);
});

await client.start();                 // spawns the process and runs hello
try {
  console.log(await client.status());
  const result = await client.ask("where is login handled?", {
    apply: false,
  });
  console.log(result.reply, result.changed);
  console.log(await client.explain("auth"));
} finally {
  await client.close();
}
```

`start()` verifies the server's `protocol_version` against `PROTOCOL_VERSION`
(`0.5.2`). A newer server minor or a different major raises
`ProtocolMismatchError`; older 0.x servers are accepted because every 0.4.0
method and frame is unchanged.

### Methods

| Method | Purpose |
|---|---|
| `start()` | Spawn `python -m pedacito rpc` and verify the protocol |
| `hello()` / `status()` | Protocol capabilities / profile, model and index health |
| `ask(task, { apply, refine, plan, events })` | One agent turn; returns reply, changed files, blockers, steps and cost |
| `explain(question)` | Ask about indexed code without editing |
| `steer(text)` | Queue a mid-run steering message (cache-safe: history is not rewritten) |
| `permissionReply(requestId, decision)` | Answer a `permission_request` event manually |
| `cancel()` | Abort the active task; the session stays warm |
| `consolidate()` | Compact the session into a handoff checkpoint |
| `switchProfile(profile, kind)` | Swap the main or scout profile in place |
| `close()` | Close stdin, wait, then terminate if needed |

`onPermission` runs for every `permission_request`; without it the client
denies, the safe direction. The accepted decisions are `allow_once`,
`allow_run`, `allow_always`, `always_allow` and `deny`.

## Safety

- `spawn` is always argv-only with `shell: false`.
- The SDK never runs `git push`, never force-pushes and never writes files.
- Permission prompts default to deny.
- Protocol frames are parsed line by line; malformed lines are ignored rather
  than trusted.

## Conformance

The shared fixture is `tests/fixtures/rpc_conformance_v052.json`. The static
checks need no server:

```bash
node --test test/
```

A live wire test can replay the fixture against any JSONL-RPC process:

```bash
# from the repository root, after writing a fake server:
python -m pytest tests/test_sdk_conformance.py -x -q   # Python side
PEDCATO_CONFORMANCE_ARGV='["python","/tmp/fake_rpc.py"]' node --test sdks/js/test/
```

Replace the argv with the interpreter and fake-server path on your machine.
