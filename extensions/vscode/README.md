# Pedacito ACP for VS Code

This is a thin editor-side stdio client. The Pedacito core remains a Python
package; the editor extension is separately packaged and is not included in the
Python wheel.

Install Pedacito in the editor host environment and ensure `pedacito` is on
`PATH`. The extension starts `pedacito acp` for the open workspace, asks for
permissions with a Quick Pick, exposes **Pedacito: /tree**,
**Pedacito: Send Prompt**, **Pedacito: Cancel Task** and
**Pedacito: Reconnect**, and opens `diff_preview` notifications in a
read-only virtual diff document.

The session experience (WP-91003):

- **Streaming output** — `agent_message_chunk` / `agent_thought_chunk` stream
  incrementally into the "Pedacito Session" webview panel and the
  "Pedacito ACP" output channel, plus a final completion marker.
- **Structured tool cards** — `tool_call` / `tool_call_update` render as cards
  with title, kind, status, raw input and raw output.
- **Deterministic cancellation** — the progress notification is cancellable;
  cancelling sends `session/cancel` (sessionId + requestId) exactly once and
  exactly one terminal result per prompt request is applied (late duplicate
  terminal frames are ignored).
- **Automatic crash recovery** — if the ACP child exits while a prompt is in
  flight, in-flight requests are rejected with a clear error, permission
  prompts from the dead child are discarded (a stale approval can never reach
  a new child), and `pedacito acp` is respawned with bounded backoff
  (3 attempts); stale `session/update` frames from the old child are dropped.

Set `pedacito.executable` when the executable is not named `pedacito`.
Development compilation (`npm run compile`) is only for building this VS Code
extension and is not required by `pip install pedacito`.
