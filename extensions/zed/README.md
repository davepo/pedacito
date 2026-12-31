# Pedacito ACP for Zed

This manifest registers Pedacito as an ACP agent server. Install the
pure-Python Pedacito CLI in the environment used by Zed, then make `pedacito`
available on `PATH`. Zed launches `pedacito acp` over stdio; the adapter
contains no agent runtime and is maintained outside the Pedacito Python
package.

The ACP server advertises the experimental `session/tree`, `session/fork`,
`session/rewind`, `session/list`, and bounded `diff_preview` capabilities.

## Choosing the interpreter / executable (offline Python core)

Pedacito's core is offline Python: nothing is bundled into this extension,
no Node runtime is required, and no network download happens at install or
launch time. Only the `pedacito acp` stdio boundary is used.

1. **Default (PATH lookup):** the manifest runs `pedacito acp`, so a normal
   `pip install pedacito` (or `pipx install pedacito`) into the interpreter
   environment whose scripts directory is on `PATH` is enough. Verify with
   `which pedacito` (or `where pedacito` on Windows) in the same shell
   environment Zed inherits.
2. **Absolute path / specific virtualenv:** override the agent server in Zed
   `settings.json` — `command`, `args` and `env` are supported per
   `agent_servers`:

   ```json
   {
     "agent_servers": {
       "Pedacito": {
         "command": "/home/you/.venvs/pedacito/bin/pedacito",
         "args": ["acp"],
         "env": { "PYTHONUTF8": "1" }
       }
     }
   }
   ```

   Point `command` at the `pedacito` console script of the virtualenv you
   want (e.g. `.venv/bin/pedacito`, `~/.local/pipx/venvs/pedacito/bin/pedacito`
   or `...\\Scripts\\pedacito.exe` on Windows). Do not route it through a
   shell wrapper; Zed spawns the argv directly.
3. **Python interpreter pinning:** Pedacito itself is invoked through its own
   console script, so it uses the Python it was installed with. If you must
   launch via `python -m`, use `command: "python"`, `args: ["-m", "pedacito",
   "acp"]` and set `env` (e.g. `VIRTUAL_ENV`, `PATH`) to that environment —
   the interpreter is chosen by env/PATH, never by downloading anything.
4. **UTF-8 stdio:** the manifest pins `PYTHONUTF8=1` at the agent level so
   JSON-RPC frames survive non-ASCII text on every platform; the settings
   override above can extend it (`PYTHONIOENCODING=utf-8`, etc.).
