# ruff: noqa: F405, F821
"""CLI entrypoint and lazy command dispatch."""

from __future__ import annotations

import contextlib
import copy
import json
import os
import re
import sqlite3
import sys
import time
import tomllib
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace


class _TelemetrySuppressingStream:
    """Drop scripted `telemetry:` writes for a bare non-TTY `pdc` launch.

    A bare `pdc` injects the `tui` subcommand; on a pipe/EOF there are no
    commands to run, so the single headless telemetry row was noise. Real
    explicit `pdc tui --headless` output is left untouched.
    """

    def __init__(self, inner):
        self._inner = inner

    def write(self, text):
        raw = str(text)
        if raw.lstrip().startswith("telemetry:"):
            return len(raw)
        return self._inner.write(text)

    def flush(self):
        try:
            self._inner.flush()
        except (OSError, ValueError, AttributeError):
            pass

    def __getattr__(self, name):
        return getattr(self._inner, name)

from .. import i18n
from ..command_aliases import extract_cli_lang, normalize_cli_argv
from . import registry as _registry


def _rate_limit_banner(e, cfg=None) -> str:
    """A clear, actionable rate-limit pause message with the true reset time.

    WP-9105 5C: surfaces (TUI/CLI) never replay the pending task after a
    ``RateLimitPausedError``; this banner tells the user when the provider
    resets and what to do. When auto-resume is already enabled, never tell the
    user to enable it: report the real reason the in-place wait could not run
    (wall-clock budget/hard quota/retry cap) and the reset time."""
    provider = str(getattr(e, "provider", "") or "provider")
    try:
        reset_at = float(getattr(e, "reset_at", 0.0) or 0.0)
    except (TypeError, ValueError):
        reset_at = 0.0
    label = time.strftime("%H:%M:%S", time.localtime(reset_at)) if reset_at \
        else "unknown"
    auto_resume = None
    if cfg is not None:
        auto_resume = bool(getattr(cfg, "auto_resume_rate_limits", False))
    if auto_resume:
        if bool(getattr(e, "hard_quota", False)):
            return (f"Rate limited by {provider}: hard quota exhausted "
                    f"(limits reset at {label}); auto-resume will not retry "
                    "a hard quota. Top up or switch credentials/providers "
                    "before retrying.")
        return (f"Rate limited by {provider}: limits reset at {label}. "
                "Auto-resume is already enabled (auto_resume_rate_limits = "
                "true), but this cooldown exceeds the run's wall-clock "
                "budget or hit the retry cap, so the task stopped here. "
                "Re-run after the cooldown or raise --max-minutes / "
                "max_task_seconds.")
    return (f"Rate limited by {provider}: limits reset at {label}. "
            "Enable auto-resume (auto_resume_rate_limits = true) to continue "
            "automatically, or re-run the task after the cooldown.")


def _predispatch_cli_lines(text) -> list:
    """WP-9701 Slice 1B: honest telemetry + fix hint lines for a refusal that
    blocked BEFORE any network dispatch (model policy, spend cap, missing
    credential, bad endpoint/config). Empty when the failure is not a
    pre-dispatch refusal, so post-dispatch failures keep their real story."""
    from .. import predispatch as predispatch_mod
    if not predispatch_mod.is_predispatch_text(text):
        return []
    return [predispatch_mod.telemetry_text(),
            predispatch_mod.hint_text()]


def _cli_bind_run_budget(args, cfg):
    """Bind the CLI run's wall-clock RunBudget before the first model call.

    R7V2-NEW-02: `pdc ask` and the planner call of `pdc auto -t` previously
    ran without a RunBudget, so a long 429 could never be waited out in place
    even when ``auto_resume_rate_limits = true`` and the deadline allowed it
    (the coordinator only binds a budget once `run_loop` starts). Binding the
    same budget here keeps budget deadlines and strict cost caps intact while
    making ask/planner match `pdc auto`'s in-place resume behavior.
    """
    cmd = str(getattr(args, "cmd", "") or "")
    if cmd not in ("ask", "auto"):
        return None
    try:
        from .. import session_ctx
        if session_ctx.current_run_budget(cfg) is not None:
            return None
        from ..loop import ensure_run_budget
        max_minutes = 0
        if cmd == "ask":
            raw = getattr(args, "max_minutes", None)
            if raw is not None:
                val = float(raw)
                cfg.max_task_seconds = (
                    max(1, int(round(val * 60.0))) if val > 0 else 0)
        else:
            raw = getattr(args, "max_minutes", None)
            max_minutes = (float(raw) if raw is not None
                           else float(getattr(cfg, "auto_max_minutes", 0) or 0))
        budget = ensure_run_budget(cfg, max_minutes)
        try:
            cfg._cli_run_budget_bound = True
        except Exception:
            pass
        return budget
    except Exception:
        return None


def _cli_evict_other_local_servers(cfg) -> bool:
    """Local auto-evict guard for CLI runs (R7V2-NEW-04).

    A hosted profile (including an explicit profile-scoped ``tier =
    "hosted"`` on a loopback/LAN proxy) has no local VRAM to evict. Skip the
    lifecycle probe storm entirely, and exclude hosted loopback sibling
    profiles from a local profile's probe list so they are never treated as
    local model servers."""
    try:
        from ..config import is_hosted
        if is_hosted(cfg):
            return False
    except Exception:
        pass
    evict_fn = globals().get("_evict_other_local_servers")
    if not callable(evict_fn):
        try:
            from .common import _evict_other_local_servers as evict_fn
        except Exception:
            return False
    try:
        profiles = getattr(cfg, "profiles", None)
        if isinstance(profiles, dict) and profiles:
            filtered = {
                name: body for name, body in profiles.items()
                if not (isinstance(body, dict)
                        and str(body.get("tier", "") or "").strip().lower()
                        == "hosted")
            }
            if len(filtered) != len(profiles):
                evict_cfg = copy.copy(cfg)
                evict_cfg.profiles = filtered
                evict_cfg.sources = dict(getattr(cfg, "sources", None) or {})
                return evict_fn(evict_cfg)
    except Exception:
        pass
    return evict_fn(cfg)

_RUNTIME = None
_RUNTIME_DEFAULTS = None
_RUNTIME_MODULES = ()
_SKIP_OVERRIDE_NAMES = frozenset({
    "main", "_main", "build_parser", "_compat", "common", "parser",
    "formatters", "cmd_run", "cmd_models", "cmd_state", "cmd_ops",
    "cmd_tools", "cmd_campaign", "cmd_inbox", "dispatch",
})


def _task_budget_stop_label(reason: str) -> str:
    """Human-readable stop label that preserves which task cap was hit."""
    if "max_task_completion_tokens" in (reason or ""):
        return "max-task-completion-tokens"
    if "max_total_model_calls" in (reason or ""):
        return "max-total-model-calls"
    return "max-minutes"


_TIMEOUT_SECONDS_RE = re.compile(r"[((=]\s*(\d+(?:\.\d+)?)\s*s?\)?")


def _timeout_stop_text(reason: str) -> str:
    """WP-91104: the explicit timeout stop line for a budget_reason.

    ``"Timed out after Xs waiting on model"`` for progress_timeout stalls and
    ``"Reached max_task_seconds (Xs)"`` for the wall-clock task budget; the
    localized keys (``timeout.progress`` / ``timeout.max_task_seconds``) fall
    back to the bundled English copy. ``""`` when the stop is neither."""
    text = str(reason or "")
    low = text.lower()
    if "progress_timeout" in low or "server_stall" in low \
            or "no response or token progress" in low:
        key = "timeout.progress"
        fallback = "Timed out after {seconds}s waiting on model"
    elif "max_task_seconds" in low or "wall clock >=" in low:
        key = "timeout.max_task_seconds"
        fallback = "Reached max_task_seconds ({seconds}s)"
    else:
        return ""
    m = _TIMEOUT_SECONDS_RE.search(text)
    seconds = m.group(1) if m else ""
    out = i18n.t(key, seconds=seconds)
    if out == key:
        out = fallback.format(seconds=seconds)
    return out


def _ask_reply_for_stdout(reply: str, applied: bool) -> str:
    """Drop edit-protocol output after application, retaining any prose."""
    text = str(reply or "")
    return text.split("--- FILE:", 1)[0].rstrip() if applied else text


def _interleaved_ask(cfg) -> bool:
    """True when this config resolves to the interleaved execution engine
    (B-19): the native tool channel has no stdout echo sink, so the CLI must
    print a read-only prose answer itself. WP-9801 extends the same engine to
    direct / micro_step / deep_refactor, so those share the same handling."""
    try:
        from .. import config as config_mod
        mode = config_mod.resolve_execution_mode(cfg)
        if mode == "interleaved":
            return True
        if mode not in ("direct", "micro_step", "deep_refactor"):
            return False
        if mode == "micro_step":
            try:
                from ..config.budgets import _grammar_only_card
                if _grammar_only_card(cfg):
                    return False
            except Exception:
                pass
        return True
    except Exception:
        return False


def _read_piped_stdin() -> str:
    """Read piped stdin safely (returns '' on TTY, closed stdin, or capture IO)."""
    stdin = sys.stdin
    if stdin is None or getattr(stdin, "closed", False):
        return ""
    try:
        if stdin.isatty():
            return ""
    except (AttributeError, OSError, ValueError):
        return ""
    try:
        return str(stdin.read() or "").strip()
    except (OSError, ValueError, AttributeError):
        return ""


def _resolve_ask_task(args):
    """Fill ``args.task`` from a positional prompt, ``--task-file`` or stdin.

    Returns None on success, or an exit code (2) when neither a task nor a
    readable task file is available. ``-t`` wins when both are given.

    WP-9014 (CLI-04): `pdc ask "fix the bug"` used to treat the prompt as a
    path and exit 2, and `echo "fix the bug" | pdc ask` ignored stdin. A
    single positional that does not exist on disk is the task; otherwise a
    piped stdin is read and preserved alongside any prompt arg (WP-9108 / W031).
    """
    task = str(getattr(args, "task", "") or "").strip()
    path = getattr(args, "task_file", None)
    if not task and not path:
        paths = getattr(args, "paths", None)
        if isinstance(paths, str):
            paths = [paths]
        paths = list(paths or [])
        if len(paths) == 1:
            candidate = str(paths[0]).strip()
            root_arg = getattr(args, "root", None)
            cand_path = Path(candidate).expanduser() if candidate else Path(".")
            exists_on_disk = cand_path.exists() or (
                bool(root_arg)
                and not cand_path.is_absolute()
                and (Path(root_arg).expanduser() / cand_path).exists()
            )
            if candidate and not exists_on_disk:
                task = candidate
                args.paths = ([str(Path(root_arg).expanduser().resolve())]
                              if root_arg else ["."])
    if not path:
        piped = _read_piped_stdin()
        if piped:
            task = f"{task}\n\n{piped}" if task else piped
        if task:
            args.task = task
            return None
        msg = ("ERROR: `ask` needs a task: pass -t TEXT, --task-file PATH, a "
               "positional prompt, or pipe the prompt on stdin.")
        args._ask_task_error = msg
        print(msg, file=sys.stderr)
        return 2
    try:
        if str(path) == "-":
            if sys.stdin is None or getattr(sys.stdin, "closed", False):
                text = ""
            else:
                text = sys.stdin.read()
        else:
            text = Path(path).expanduser().read_text(encoding="utf-8")
    except (OSError, ValueError, AttributeError) as exc:
        msg = f"ERROR: cannot read --task-file {path}: {exc}"
        args._ask_task_error = msg
        print(msg, file=sys.stderr)
        return 2
    except UnicodeDecodeError as exc:
        msg = f"ERROR: --task-file {path} is not UTF-8: {exc}"
        args._ask_task_error = msg
        print(msg, file=sys.stderr)
        return 2
    text = text.strip()
    if not text:
        msg = f"ERROR: --task-file {path} is empty."
        args._ask_task_error = msg
        print(msg, file=sys.stderr)
        return 2
    if str(path) != "-":
        piped = _read_piped_stdin()
        if piped:
            text = f"{text}\n\n{piped}"
    args.task = text
    return None


def _sync_runtime_overrides():
    if _RUNTIME is None:
        return
    import pedacito.cli as package
    pkg_vars = vars(package)
    defaults = _RUNTIME_DEFAULTS or {}
    for name in set(defaults) | set(pkg_vars):
        if name.startswith("__") and name.endswith("__"):
            continue
        if name in _SKIP_OVERRIDE_NAMES:
            continue
        if name in pkg_vars:
            _RUNTIME[name] = pkg_vars[name]
        elif name in defaults:
            _RUNTIME[name] = defaults[name]
    for module in _RUNTIME_MODULES:
        vars(module).update(_RUNTIME)
    globals().update(_RUNTIME)

def _load_runtime():
    """Import implementation only after the CLI is actually invoked."""
    global _RUNTIME, _RUNTIME_DEFAULTS, _RUNTIME_MODULES
    if _RUNTIME is not None:
        _sync_runtime_overrides()
        return _RUNTIME
    common = import_module(".common", __package__)
    parser = import_module(".parser", __package__)
    modules = [
        common,
        parser,
        import_module(".formatters", __package__),
        import_module(".cmd_run", __package__),
        import_module(".cmd_models", __package__),
        import_module(".cmd_state", __package__),
        import_module(".cmd_ops", __package__),
        import_module(".cmd_tools", __package__),
        import_module(".cmd_campaign", __package__),
        import_module(".cmd_inbox", __package__),
        import_module(".cmd_import", __package__),
        import_module(".cmd_rules", __package__),
        import_module(".cmd_extensions", __package__),
    ]
    namespace = {}
    for module in modules:
        namespace.update({key: value for key, value in vars(module).items()
                          if not (key.startswith("__") and key.endswith("__"))})
    _RUNTIME_DEFAULTS = dict(namespace)
    namespace.update({"_load_runtime": _load_runtime})
    # Share the historical CLI module namespace across handler groups. This
    # keeps old command helpers interoperable while their definitions live in
    # focused modules.
    runtime_modules = [common, *modules[2:]]
    for module in runtime_modules:
        vars(module).update(namespace)
    globals().update(namespace)
    # Preserve overrides applied to the legacy public module surface.
    _RUNTIME = namespace
    _RUNTIME_MODULES = tuple(runtime_modules)
    _sync_runtime_overrides()
    return _RUNTIME


def _resolve_handler(cmd):
    """The registered handler for ``cmd`` (WP-8203b).

    The registry names each handler explicitly; resolution goes through the
    synced runtime namespace at call time, so monkeypatch overrides applied
    to ``pedacito.cli`` behave exactly as they did with the old inline
    dispatch tables."""
    if cmd == "cutover" and cmd not in _registry.COMMAND_HANDLERS:
        # WP-9621 B: owner-only cutover chain controls live in cmd_state so
        # they resolve through the same synced runtime namespace as usage.
        from .cmd_state import _cmd_cutover
        return _cmd_cutover if globals().get("_cmd_cutover") is None else globals()["_cmd_cutover"]
    _module, name = _registry.COMMAND_HANDLERS[cmd]
    return globals()[name]


def _resume_from_session_store(root, mode: str, ref: str) -> str:
    """Resume context from SessionStore ('' when no SQLite record exists).

    `ref` is ``"latest"`` or a session id/prefix. Returns the redacted
    conversation as a prompt fragment, or '' so the caller can fall back to
    the legacy `checkpoint.py` JSON store.
    """
    from .. import session_store
    try:
        with session_store.SessionStore(root) as store:
            if ref and ref != "latest":
                sess = store.get_session(ref)
            else:
                sess = store.latest_session(mode=mode)
            if sess is None:
                return ""
            payload = store.handoff_payload(sess.session_id, target_mode="task")
            prompt = str(payload.get("prompt") or "").strip()
            if not prompt:
                return ""
            return ("PRIOR CONVERSATION (resume/continue; verify current "
                    "source before editing):\n" + prompt)
    except Exception:
        return ""


def _persist_session_store(root, cmd: str, task: str, tr, msgs, *,
                           checkpoint_id: str = "",
                           pre_checkpoint_id: str = "",
                           model: str = "", profile: str = "") -> None:
    """Best-effort mirror of the finished task into the SessionStore.

    Never raises: the legacy checkpoint already succeeded, and a SessionStore
    write failure must not fail the run. The user turn carries the pre-run
    baseline and the assistant turn the post-run checkpoint, so `/rewind`
    restores files in lockstep (BUG-5107).
    """
    from .. import session_store
    mode = str(cmd or "ask")
    if mode not in ("ask", "chat", "auto", "tui", "goal"):
        mode = "ask"
    try:
        with session_store.SessionStore(root) as store:
            sess = store.create_session(
                title=(str(task or "").splitlines()[:1] or [""])[0][:200],
                mode=mode,
                metadata={"model": str(model or ""),
                          "profile": str(profile or "")})
            store.append_turn(sess.session_id, "user", str(task or ""),
                              checkpoint_id=str(pre_checkpoint_id or ""),
                              model=str(model or ""),
                              profile=str(profile or ""))
            for m in list(msgs or [])[-40:]:
                if not isinstance(m, dict):
                    continue
                role = str(m.get("role") or "")
                content = m.get("content")
                if isinstance(content, list):
                    content = "\n".join(
                        str(p.get("text") or "") for p in content
                        if isinstance(p, dict))
                if content and role in ("user", "assistant"):
                    store.append_turn(
                        sess.session_id, role, str(content),
                        checkpoint_id=(str(checkpoint_id or "")
                                       if role == "assistant" else ""),
                        model=str(model or ""),
                        profile=str(profile or ""))
            reply = str(getattr(tr, "reply", "") or "")
            if reply:
                store.append_turn(sess.session_id, "assistant", reply,
                                  checkpoint_id=str(checkpoint_id or ""),
                                  model=str(model or ""),
                                  profile=str(profile or ""))
    except Exception:
        pass


def _tr_checkpoints(tr) -> tuple[str, str]:
    """`(post, pre)` checkpoint ids carried by a TaskResult."""
    return (str(getattr(tr, "checkpoint_id", "") or ""),
            str(getattr(tr, "pre_checkpoint_id", "") or ""))


def _cancel_client(locals_ref) -> None:
    """Best-effort `client.cancel()` after Ctrl-C so a streamed request stops."""
    client = (locals_ref or {}).get("client")
    cancel = getattr(client, "cancel", None)
    if callable(cancel):
        try:
            cancel()
        except Exception:
            pass


class _SessionMirror:
    """Incremental SessionStore transcript for one CLI run (BUG-5106/5107).

    The store is opened once and each turn is committed as produced, so an
    interrupted run (Ctrl-C, SIGTERM between calls, an exception) keeps the
    prompt and every answer already on disk.  The user turn is written before
    the model is called; `task_done` records each completed `auto` task; and
    `capture` appends the assistant messages the run produced.  Never raises:
    a SessionStore failure must not fail the task.
    """

    def __init__(self, root, cmd: str, task: str, *,
                 model: str = "", profile: str = "") -> None:
        self.root = Path(root)
        mode = str(cmd or "ask")
        if mode not in ("ask", "chat", "auto", "tui", "goal"):
            mode = "ask"
        self.mode = mode
        self.task = str(task or "")
        self.model = str(model or "")
        self.profile = str(profile or "")
        self.store = None
        self.session_id = ""
        self.user_turn_id = ""
        self._seen_assistant: set[str] = set()

    def _title(self) -> str:
        first = (self.task.splitlines() or [""])[0].strip()
        return first[:200]

    def set_identity(self, cfg=None, *, model: str | None = None,
                     profile: str | None = None) -> None:
        """Refresh the effective model/profile recorded on subsequent turns
        (e.g. after interactive `/profile` or `/model` switches)."""
        if cfg is not None:
            self.model = str(getattr(cfg, "model", "") or "")
            self.profile = str(getattr(cfg, "active_profile", "") or "")
        if model is not None:
            self.model = str(model or "")
        if profile is not None:
            self.profile = str(profile or "")

    def start(self) -> "_SessionMirror":
        try:
            from .. import session_store
            self.store = session_store.SessionStore(self.root)
            sess = self.store.create_session(
                title=self._title() or (self.mode if self.mode != "ask"
                                         else "session"),
                mode=self.mode,
                metadata={"model": self.model, "profile": self.profile})
            self.session_id = sess.session_id
            if self.task.strip():
                turn = self.store.append_turn(
                    self.session_id, "user", self.task,
                    model=self.model, profile=self.profile)
                self.user_turn_id = turn.turn_id
        except Exception:
            self.close()
        return self

    def new_user_turn(self, text: str) -> None:
        """Start the next user turn in the same session (interactive chat).

        `_seen_assistant` is reset so two identical assistant replies on
        different turns are never de-duplicated away.
        """
        self.task = str(text or "")
        if self.store is None or not self.task.strip():
            return
        self._seen_assistant.clear()
        try:
            turn = self.store.append_turn(
                self.session_id, "user", self.task,
                model=self.model, profile=self.profile)
            self.user_turn_id = turn.turn_id
        except Exception:
            pass

    def __enter__(self) -> "_SessionMirror":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()

    def turn(self, role: str, content: str, *, checkpoint_id: str = "",
             metadata: dict | None = None) -> None:
        if self.store is None:
            return
        content = str(content or "")
        if not content:
            return
        role = str(role or "user")
        if role == "assistant":
            if content in self._seen_assistant:
                return
            self._seen_assistant.add(content)
        try:
            self.store.append_turn(self.session_id, role, content,
                                   checkpoint_id=str(checkpoint_id or ""),
                                   metadata=metadata,
                                   model=self.model, profile=self.profile)
        except Exception:
            pass

    def task_done(self, title: str, checkpoint_id: str = "") -> None:
        """Record one completed `auto`/plan task as it lands."""
        self.turn("assistant", f"task done: {title}", checkpoint_id=checkpoint_id)

    def set_user_checkpoint(self, checkpoint_id: str) -> None:
        if self.store is None or not self.user_turn_id or not checkpoint_id:
            return
        try:
            self.store.set_turn_checkpoint(self.user_turn_id, checkpoint_id)
        except Exception:
            pass

    def capture(self, messages, reply: str = "", *,
                checkpoint_id: str = "", pre_checkpoint_id: str = "") -> None:
        """Flush the assistant turns produced so far (also on interruption)."""
        self.set_user_checkpoint(pre_checkpoint_id)
        if reply:
            self.turn("assistant", reply, checkpoint_id=checkpoint_id)
        for m in list(messages or []):
            if not isinstance(m, dict):
                continue
            if str(m.get("role") or "") != "assistant":
                continue
            content = m.get("content")
            if isinstance(content, list):
                content = "\n".join(
                    str(p.get("text") or "") for p in content
                    if isinstance(p, dict))
            self.turn("assistant", str(content or ""),
                      checkpoint_id=checkpoint_id)

    def close(self) -> None:
        store, self.store = self.store, None
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


def _close_session_mirror(locals_ref) -> None:
    mirror = locals_ref.get("mirror")
    if mirror is None:
        return
    locals_ref["mirror"] = None
    try:
        mirror.close()
    except Exception:
        pass


def _configure_stdio_light() -> None:
    """Make stdout/stderr UTF-8 with replacement without pulling runtime deps."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def _stream_is_tty(stream) -> bool:
    """True only for a real terminal stream (not a pipe, capture, or NUL).

    On Windows ``os.devnull`` is a character device and ``isatty()`` can
    report True; additionally require a real console handle via GetConsoleMode.
    """
    if stream is None or getattr(stream, "closed", False):
        return False
    try:
        if not stream.isatty():
            return False
    except (AttributeError, OSError, ValueError):
        return False
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt

            handle = msvcrt.get_osfhandle(stream.fileno())
            mode = ctypes.c_uint32()
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            if not kernel32.GetConsoleMode(
                    ctypes.c_void_p(handle), ctypes.byref(mode)):
                return False
        except Exception:
            return False
    return True


def _stdio_is_interactive() -> bool:
    """True when both stdin and stdout are attached to a real terminal."""
    return _stream_is_tty(sys.stdin) and _stream_is_tty(sys.stdout)


def _user_config_path_light() -> Path:
    """Resolve USER_CONFIG without eagerly importing pedacito.config.loader."""
    try:
        from .. import instances as _instances_mod
        identity = _instances_mod.frozen_identity()
        if identity is not None and not identity.is_personal:
            return identity.user_config
    except Exception:
        pass
    cli_mod = sys.modules.get("pedacito.cli")
    if cli_mod is not None and "USER_CONFIG" in vars(cli_mod):
        return Path(vars(cli_mod)["USER_CONFIG"])
    cfg_mod = sys.modules.get("pedacito.config")
    if cfg_mod is not None and hasattr(cfg_mod, "USER_CONFIG"):
        return Path(cfg_mod.USER_CONFIG)
    from ..config import paths as _cfg_paths
    return Path(_cfg_paths.USER_CONFIG)


def _preparse_lang_light(argv=None) -> str:
    """Resolve CLI language lightly (no full config load) before build_parser()."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    cli_lang = extract_cli_lang(raw_argv)
    cfg_stub = None
    if cli_lang is None and not os.environ.get("PEDACITO_LANG") \
            and not os.environ.get("PEDACITO_LANGUAGE"):
        try:
            user_cfg = _user_config_path_light()
            if user_cfg.is_file():
                data = tomllib.loads(user_cfg.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    raw_lang = data.get("language")
                    if not raw_lang and isinstance(data.get("universal"), dict):
                        raw_lang = data["universal"].get("language")
                    if isinstance(raw_lang, str) and raw_lang.strip():
                        cfg_stub = SimpleNamespace(language=raw_lang.strip())
        except Exception:
            cfg_stub = None
    lang = i18n.detect_lang(cli_lang, cfg=cfg_stub)
    i18n.set_current_lang(lang)
    return lang


def _default_codemod_action_light(argv: list[str]) -> list[str]:
    """Insert `preview` when the codemod action is omitted (stdlib-only)."""
    argv = normalize_cli_argv(argv)
    i = 0
    while i < len(argv):
        token = argv[i]
        if token in ("--lang", "--config", "--profile"):
            i += 2
            continue
        if token.startswith(("--lang=", "--config=", "--profile=")):
            i += 1
            continue
        if token in ("--attach-daemon", "--safe-mode", "-h", "--help"):
            i += 1
            continue
        break
    if i >= len(argv) or argv[i] != "codemod":
        return argv
    if i + 1 < len(argv):
        nxt = argv[i + 1]
        if nxt not in ("list", "preview", "apply") and not nxt.startswith("-"):
            return [*argv[:i + 1], "preview", *argv[i + 1:]]
    return argv


_WAIT_LOCK_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
_WAIT_LOCK_VALUE_FLAGS = frozenset({
    "--lang", "--config", "--profile", "-t", "--task", "--task-file",
    "--model", "--url", "--root", "--verify", "--verify-cmd", "--plan",
    "--spec", "--role", "--exclude", "--include", "--ext", "--replay",
    "--image", "--worktree", "--worktree-branch", "--channels",
    "--allow-tool", "--persona", "--persona-pack", "--agent-role",
    "--execution-mode", "--sandbox-mode", "--steps", "--max-tokens-budget",
    "--max-cost", "--max-minutes", "--max-tasks", "--repair", "--tps",
    "--tier", "--width", "--height", "--resume", "--question", "-q",
    "--out", "-o", "--run", "--compare", "--var", "--format", "--fmt",
    "--session", "--limit", "--search", "--file", "--base", "--branch",
    "--pr", "--run-id", "--log", "--title", "--body", "--interval",
    "--max-cycles", "--scope", "--from-pr", "--target-branch",
    "--archive-days", "--tool-days", "--scratch-days", "--state-dir",
    "--project", "--port", "--message", "-m", "--condition", "-c",
    "--max-iterations", "--mode", "--permission-timeout", "--events",
    "--effort", "--think", "--permission-mode", "--approval-policy",
    "--receipt",
})


def _extract_wait_lock_flag(argv: list[str]) -> tuple[list[str], float | None, str]:
    """Strip ``--wait-lock [SECONDS]`` before argparse without modifying specs."""
    import math
    out: list[str] = []
    timeout: float | None = None
    i = 0
    after_double_dash = False
    while i < len(argv):
        tok = str(argv[i])
        if tok == "--":
            after_double_dash = True
            out.append(tok)
            i += 1
            continue
        if not after_double_dash:
            if tok in _WAIT_LOCK_VALUE_FLAGS and i + 1 < len(argv):
                out.append(tok)
                out.append(str(argv[i + 1]))
                i += 2
                continue
            if tok == "--wait-lock":
                val = 60.0
                if i + 1 < len(argv) and _WAIT_LOCK_NUM_RE.match(str(argv[i + 1])):
                    try:
                        val = float(argv[i + 1])
                    except ValueError:
                        return argv, None, f"ERROR: invalid --wait-lock timeout: {argv[i + 1]!r}"
                    if not math.isfinite(val) or val < 0:
                        return argv, None, f"ERROR: --wait-lock must be >= 0, got {argv[i + 1]!r}"
                    i += 2
                else:
                    i += 1
                timeout = val
                continue
            if tok.startswith("--wait-lock="):
                raw = tok.split("=", 1)[1]
                try:
                    val = float(raw)
                except ValueError:
                    return argv, None, f"ERROR: invalid --wait-lock timeout: {raw!r}"
                if not math.isfinite(val) or val < 0:
                    return argv, None, f"ERROR: --wait-lock must be >= 0, got {raw!r}"
                timeout = val
                i += 1
                continue
        out.append(tok)
        i += 1
    return out, timeout, ""


def _silence_broken_pipe(stdout_stream, stderr_stream) -> None:
    """Redirect OS pipe fds to devnull so Python exit flush prints no traceback."""
    for stream in (stdout_stream, stderr_stream):
        if stream is None:
            continue
        try:
            fd = stream.fileno()
        except (AttributeError, OSError, ValueError):
            continue
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(devnull, fd)
            finally:
                os.close(devnull)
        except OSError:
            pass
    try:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    except OSError:
        pass


def _redact_cli_text(text: str, cfg=None) -> str:
    """Best-effort secret redaction for CLI error/reply payloads."""
    raw = str(text or "")
    if not raw:
        return ""
    try:
        if "loop" in globals():
            return loop.safe_text(raw, cfg)
    except Exception:
        pass
    try:
        from .. import safety as _safety
        return _safety.redact(raw)
    except Exception:
        return raw


def _cli_sqlite_busy_message(exc: BaseException) -> str | None:
    """One-line user message for SQLite lock contention, else None."""
    from .. import sqlite_store
    if isinstance(exc, sqlite_store.StoreBusyError):
        return (str(exc).strip()
                or "index database is locked by another process; retry after "
                   "it finishes")
    if sqlite_store.is_busy_error(exc):
        return ("index database is locked by another process; retry after "
                "it finishes")
    return None


_LAST_BUDGET_EXPORT_FAILURE = ""


def _main(argv=None) -> int:
    """Run the dispatcher; an explicit receipt export failure fails the run."""
    globals()["_LAST_BUDGET_EXPORT_FAILURE"] = ""
    code = _dispatch_main(argv)
    if code == 0 and globals().get("_LAST_BUDGET_EXPORT_FAILURE"):
        return 1
    return code


@contextlib.contextmanager
def _with_prior_context(cfg_obj, prior_context: str):
    """Bind resumed prior transcript as prior context, never as task text."""
    prior = str(prior_context or "").strip()
    if not prior:
        yield
        return
    had = hasattr(cfg_obj, "_conversation_context")
    saved = getattr(cfg_obj, "_conversation_context", "")
    existing = str(saved or "").strip()
    merged = prior
    if existing and prior not in existing:
        merged = existing + "\n\n" + prior
    try:
        setattr(cfg_obj, "_conversation_context", merged)
    except Exception:
        pass
    try:
        yield
    finally:
        try:
            if had:
                setattr(cfg_obj, "_conversation_context", saved)
            else:
                delattr(cfg_obj, "_conversation_context")
        except Exception:
            pass


def _tui_accepts_attach_daemon(fn):
    try:
        import inspect
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return None
    params = sig.parameters
    if "attach_daemon" in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD
               for p in params.values())


def _call_tui_startup(fn, *args, attach_daemon: bool = False, **kwargs):
    """Forward --attach-daemon through both TUI startup entry points.

    Older TUI binaries without the keyword keep starting; the parsed flag is
    still exposed on the config for them."""
    accepts = _tui_accepts_attach_daemon(fn)
    if accepts is not False:
        kw = dict(kwargs)
        kw["attach_daemon"] = bool(attach_daemon)
        try:
            return fn(*args, **kw)
        except TypeError as exc:
            if accepts is True or "attach_daemon" not in str(exc):
                raise
    return fn(*args, **kwargs)


def main(argv=None) -> int:
    """Parse arguments and dispatch to the subcommand; returns the exit code."""
    real_stdout = sys.stdout
    real_stderr = sys.stderr
    broken_pipe = False
    try:
        return _main(argv)
    except BrokenPipeError:
        broken_pipe = True
        _silence_broken_pipe(real_stdout, real_stderr)
        return 0
    except sqlite3.OperationalError as exc:
        busy = _cli_sqlite_busy_message(exc)
        if busy is None:
            raise
        print(f"ERROR: {busy}", file=sys.stderr)
        return 1
    except OSError as exc:
        if sys.platform == "win32":
            import errno as _errno
            if getattr(exc, "errno", None) in (
                getattr(_errno, "EPIPE", 32),
                getattr(_errno, "EINVAL", 22),
            ):
                broken_pipe = True
                _silence_broken_pipe(real_stdout, real_stderr)
                return 0
        raise
    except KeyboardInterrupt:
        try:
            print("\nCancelled.", file=sys.stderr)
        except (BrokenPipeError, OSError, ValueError):
            pass
        return 130
    except ModuleNotFoundError as exc:
        # A `--no-deps` minimal install skips required core packages. Never
        # surface a raw ModuleNotFoundError traceback for a required dependency:
        # fail with an actionable install diagnostic instead.
        try:
            from .. import deps as _deps_mod
            if _deps_mod.is_required_dependency_error(exc):
                name = str(getattr(exc, "name", "") or "").split(".", 1)[0]
                print(_deps_mod.required_runtime_deps_message([name]),
                      file=sys.stderr)
                return 2
        except Exception:
            pass
        raise
    finally:
        try:
            from .. import isolation as _isolation_mod
            _isolation_mod.finish_cli_isolation()
        except Exception:
            pass
        if not broken_pipe:
            sys.stdout = real_stdout
        if _RUNTIME is not None:
            locked = globals().get("_LOCKED")
            while locked:
                workspace.release_lock(locked.pop())


# ---------------------------------------------------------------------------
# Interactive TTY permission broker (CLI-03 / U-02)
# ---------------------------------------------------------------------------
# Plain `ask`/`chat`/`auto` on a terminal previously failed closed on gated
# tools with no way to approve. This installs a clean prompt-bar broker:
# `[y] once / [s] session / [p] project / [n] deny`, mirroring the GUI/TUI
# tiers. Session grants, project shell patterns and Always-Allow external roots
# persist exactly like the TUI broker's (taint quarantine still applies).

_cli_broker = None
_cli_broker_prev = None


class _CliTtyBroker:
    """Minimal interactive terminal broker (no terminal UI library needed)."""

    def __init__(self, cfg, lang: str = "en"):
        self.cfg = cfg
        self.lang = lang
        self._session_allows: set[str] = set()
        self._external_write_allows: set[str] = set()
        self._local_service_allows: set[str] = set()

    @staticmethod
    def _tainted(capability, key) -> bool:
        try:
            from .. import taint
            quarantined, _reason = taint.quarantine_gate(capability, key)
            return bool(quarantined)
        except Exception:
            return False

    @staticmethod
    def _external_denied_paths(info: dict) -> list[str]:
        from .. import security
        hits: list[str] = []
        raw_hits = info.get("denylist_hits")
        if isinstance(raw_hits, (list, tuple)):
            hits.extend(str(h) for h in raw_hits if str(h or "").strip())
        candidates: list[str] = []
        target_path = str(info.get("target_path") or "")
        key = str(info.get("key") or "")
        if target_path:
            candidates.append(target_path)
        if key:
            candidates.append(key)
        canonical = info.get("canonical_paths")
        if isinstance(canonical, (list, tuple)):
            candidates.extend(str(p) for p in canonical if str(p or "").strip())
        targets = info.get("targets")
        if isinstance(targets, (list, tuple)):
            for row in targets:
                if isinstance(row, dict):
                    for field in ("src", "dst", "path", "from", "to"):
                        val = row.get(field)
                        if isinstance(val, (str, Path)) and str(val).strip():
                            candidates.append(str(val))
        for candidate in candidates:
            try:
                blocked, reason = security.protected_host_target(candidate)
            except Exception:
                blocked, reason = True, "path could not be classified"
            if blocked:
                hits.append(f"{candidate} ({reason or 'protected path'})")
        return list(dict.fromkeys(hits))

    def _external_two_step(self, info: dict,
                           category: str) -> tuple[bool, str]:
        """CLI two-step cautionary gate for `external_move`/`external_delete`.

        Step 1 is blocked by default (Enter/EOF keep it blocked) and only an
        explicit review choice reveals Step 2. Step 2 lists every exact target
        and asks a strictly one-shot y/N approval (default N) -- there is no
        Always Allow, session, project, or wildcard option. Hard-denylisted /
        protected targets are refused with zero override.
        """
        from .. import security
        label = security.CATEGORY_LABELS.get(category, category)
        operation = "move" if category == security.CAT_EXTERNAL_MOVE else "delete"
        op_label = "Move" if operation == "move" else "Delete"
        review_label = str(info.get("review_label") or "").strip() \
            or f"Review External {op_label}..."
        target_path = str(info.get("target_path") or "")
        key = str(info.get("key") or target_path)
        targets = info.get("targets")
        rows: list[dict] = []
        if isinstance(targets, (list, tuple)):
            for row in targets:
                if isinstance(row, dict):
                    rows.append(row)
                elif isinstance(row, str) and row.strip():
                    rows.append({"path": row.strip()})
        if not rows:
            canonical = info.get("canonical_paths")
            if isinstance(canonical, (list, tuple)):
                for p in canonical:
                    if str(p or "").strip():
                        rows.append({"path": str(p).strip()})
        if not rows and (target_path or key):
            rows.append({"path": target_path or key})
        try:
            item_count = int(info.get("item_count") or len(rows))
        except (TypeError, ValueError):
            item_count = len(rows)
        if item_count < 0:
            item_count = len(rows)
        try:
            total_size = int(info.get("total_size") or 0)
        except (TypeError, ValueError):
            total_size = 0
        if total_size < 0:
            total_size = 0
        permanent_delete = bool(info.get("permanent_delete"))
        warning = str(info.get("warning") or "")
        if permanent_delete and not warning:
            warning = security.PERMANENT_DELETE_WARNING

        # Hard-denylisted / protected payload: refuse outright, ZERO override.
        hard_denied = bool(
            info.get("hard_denied") or info.get("protected_host")
            or info.get("zero_override"))
        denylist_hits = self._external_denied_paths(info)
        if hard_denied or denylist_hits:
            why = (str(info.get("always_allow_block_reason") or "")
                   or (denylist_hits[0] if denylist_hits
                       else "protected host path"))
            refusal = (
                f"ERROR: refusing external {operation} of a protected system "
                f"path ({why}). Protected host paths are refused outright and "
                "cannot be overridden.")
            print(f"\n[Permission refused: {category} ({label})]",
                  file=sys.stderr)
            print(f"  {refusal}", file=sys.stderr)
            return False, refusal

        def _line_for(row: dict) -> str:
            src = str(row.get("src") or row.get("path") or row.get("from")
                      or "").strip()
            dst = str(row.get("dst") or row.get("to") or "").strip()
            if operation == "move" and dst:
                return f"{src} -> {dst}"
            return src or dst

        lines = [_line_for(r) for r in rows if _line_for(r)]

        # --- Step 1: blocked-by-default interstitial -------------------------
        print(f"\n[Permission required: {category} ({label})]",
              file=sys.stderr)
        print("  BLOCKED BY DEFAULT: the model wants to "
              f"{operation} path(s) outside the project. Nothing has "
              "happened yet.", file=sys.stderr)
        print(f"  exact canonical paths ({item_count} item(s), "
              f"{total_size} bytes):", file=sys.stderr)
        for line in lines[:40]:
            print(f"    {line}", file=sys.stderr)
        if len(lines) > 40:
            print(f"    ... ({len(lines) - 40} more)", file=sys.stderr)
        if (sys.stdin is None or getattr(sys.stdin, "closed", False)):
            return False, (f"{security.DENIED_MESSAGE} "
                           f"(missing interactive capability: stdin is closed "
                           f"for {category})")
        try:
            raw = input(
                f"  Keep Blocked [Enter] / [{review_label}] (r): "
            ).strip().lower()
        except (EOFError, KeyboardInterrupt, OSError, ValueError,
                RuntimeError):
            return False, (f"{security.DENIED_MESSAGE} "
                           f"(missing interactive capability: stdin "
                           f"unavailable for {category})")
        first = (raw.split() or [""])[0]
        if first not in ("r", "review") and raw != review_label.lower():
            return False, security.DENIED_MESSAGE

        # --- Step 2: full preview + strictly one-shot approval ---------------
        print(f"\n[Broker preview: {category} ({label})]", file=sys.stderr)
        print("  Every affected target:", file=sys.stderr)
        for line in lines:
            print(f"    {line}", file=sys.stderr)
        print(f"  count: {item_count} item(s) | total size: {total_size} bytes",
              file=sys.stderr)
        if permanent_delete or warning:
            print(f"  {warning or security.PERMANENT_DELETE_WARNING}",
                  file=sys.stderr)
        elif info.get("undo_available"):
            print("  /undo can reverse this after it runs.", file=sys.stderr)
        if operation == "delete":
            opts = "Approve ONE-SHOT Delete? [y/N]"
        else:
            opts = "Approve ONE-TIME Move? [y/N]"
        try:
            answer = input(f"  {opts}: ").strip().lower()
        except (EOFError, KeyboardInterrupt, OSError, ValueError,
                RuntimeError):
            return False, security.DENIED_MESSAGE
        first = (answer.split() or ["n"])[0]
        if first in ("y", "yes", "once"):
            return True, f"Allowed once ({label})."
        return False, security.DENIED_MESSAGE

    def __call__(self, info: dict):
        from .. import security
        category = str(info.get("category") or security.CAT_SHELL)
        label = security.CATEGORY_LABELS.get(category, category)
        detail = (str(info.get("detail") or "")
                  or str(info.get("action_summary") or "")).strip()
        key = str(info.get("key") or category)
        # WP-9906B: brokered external move/delete use the two-step cautionary
        # CLI gate with one-shot approval only (no cached/session/always
        # options, hard denylist refused with zero override).
        if category in (security.CAT_EXTERNAL_MOVE,
                        security.CAT_EXTERNAL_DELETE):
            return self._external_two_step(info, category)
        target_path = str(info.get("target_path") or "")
        diff_preview = str(info.get("diff_preview") or "")
        always_allow_blocked = bool(info.get("always_allow_blocked"))
        always_allow_block_reason = str(info.get("always_allow_block_reason") or "")

        # Cached session grants, refused while taint-quarantined (SEC-03).
        if category == security.CAT_EXTERNAL_WRITE:
            if not always_allow_blocked and not self._tainted(
                    "external_write", target_path or key):
                check_target = target_path or key
                if any(security._external_write_grant_matches(check_target, g)
                       for g in self._external_write_allows):
                    return True, f"Allowed for this session ({label})."
        elif category == security.CAT_LOCAL_SERVICE:
            if not self._tainted("local_service", key) \
                    and key in self._local_service_allows:
                return True, f"Allowed for this session ({label})."
        elif key in self._session_allows or f"{category}:*" in self._session_allows:
            capability = security._CATEGORY_CAPABILITY.get(category)
            if capability is None or not self._tainted(capability, key):
                return True, f"Allowed for this session ({label})."

        pattern = str(info.get("suggested_pattern") or "")
        if not pattern and category in (security.CAT_SHELL,
                                        security.CAT_TEST_EXECUTION):
            pattern = security.suggest_shell_pattern(detail)
        root = (str(info.get("project_root") or "")
                or str(getattr(self.cfg, "_root", "") or ""))

        print(f"\n[Permission required: {category} ({label})]", file=sys.stderr)
        if detail:
            print(f"  {detail[:400]}", file=sys.stderr)
        if diff_preview:
            print(diff_preview[:2000], file=sys.stderr)
        if category == security.CAT_EXTERNAL_WRITE:
            target_shown = target_path or key or detail
            print(f"  target: {target_shown}", file=sys.stderr)
            if always_allow_blocked:
                print(f"  (Always Allow blocked: "
                      f"{always_allow_block_reason or 'protected host path'})",
                      file=sys.stderr)
                opts = "[y] allow this edit / [n] deny"
            else:
                opts = ("[y] allow this edit / [s] allow folder for session / "
                        "[p] always allow folder for project / [n] deny")
        elif category == security.CAT_LOCAL_SERVICE:
            opts = "[y] allow once / [s] allow for session / [n] deny"
        else:
            opts = "[y] once / [s] session"
            if pattern:
                opts += f" / [p] project ({pattern})"
            opts += " / [n] deny"
        if (sys.stdin is None or getattr(sys.stdin, "closed", False)):
            return False, (f"{security.DENIED_MESSAGE} "
                           f"(missing interactive capability: stdin is closed for {category})")
        try:
            raw = input(f"  Approve? {opts}: ").strip().lower()
        except (EOFError, KeyboardInterrupt, OSError, ValueError, RuntimeError):
            return False, (f"{security.DENIED_MESSAGE} "
                           f"(missing interactive capability: stdin unavailable for {category})")
        first = (raw.split() or ["n"])[0]
        if first in ("y", "yes", "once"):
            first = "y"
        elif first in ("s", "session", "a", "all"):
            first = "s"
        elif first in ("p", "project", "w", "always"):
            first = "p"
        else:
            first = "n"

        if category == security.CAT_EXTERNAL_WRITE:
            if first == "y":
                return True, f"Allowed once ({label})."
            if first == "s":
                if always_allow_blocked:
                    return False, security.DENIED_MESSAGE
                self._external_write_allows.add(key)
                return True, f"Allowed for this session ({label})."
            if first == "p":
                if always_allow_blocked:
                    return False, security.DENIED_MESSAGE
                self._external_write_allows.add(key)
                try:
                    security.save_trusted_external_write_root(root, Path(key))
                except (OSError, ValueError):
                    pass
                return True, f"Always allowed folder for this project ({label})."
            return False, security.DENIED_MESSAGE
        if category == security.CAT_LOCAL_SERVICE:
            if first == "y":
                return True, f"Allowed once ({label})."
            if first == "s":
                self._local_service_allows.add(key)
                return True, f"Allowed for this session ({label})."
            return False, security.DENIED_MESSAGE
        if category == security.CAT_EXTERNAL_READ:
            if first == "y":
                return True, f"Allowed once ({label})."
            if first == "s":
                self._session_allows.add(key)
                return True, f"Allowed for this session ({label})."
            if first == "p":
                try:
                    security.save_trusted_external_root(root, Path(key))
                except (OSError, ValueError):
                    pass
                self._session_allows.add(key)
                return True, f"Always allowed folder for this project ({label})."
            return False, security.DENIED_MESSAGE
        if first == "y":
            return True, f"Allowed once ({label})."
        if first == "s":
            self._session_allows.add(key)
            if category != security.CAT_EXTERNAL_READ:
                self._session_allows.add(f"{category}:*")
            return True, f"Allowed for this session ({label})."
        if first == "p" and pattern:
            norm = security.normalize_project_root(root)
            if norm and self.cfg is not None:
                mapping = dict(getattr(self.cfg, "shell_allowlist_by_project",
                                       None) or {})
                pats = tuple(mapping.get(norm, ()) or ())
                if pattern not in pats:
                    mapping[norm] = pats + (pattern,)
                self.cfg.shell_allowlist_by_project = mapping
            try:
                config.add_project_shell_pattern(root, pattern)
            except Exception:
                pass
            self._session_allows.add(key)
            return True, f"Allowed in this project ({pattern})."
        return False, security.DENIED_MESSAGE


def _apply_permission_flags(args, cfg) -> None:
    """Apply the `--allow-shell`/`--allow-write`/`--permission-mode`/
    `--approval-policy` overrides (None = not passed = leave config)."""
    if getattr(args, "allow_shell", None):
        cfg.allow_shell = True
    if getattr(args, "allow_write", None):
        cfg.allow_write = True
    if getattr(args, "permission_mode", None):
        cfg.permission_mode = args.permission_mode
    if getattr(args, "approval_policy", None):
        cfg.approval_policy = args.approval_policy


def _install_tty_broker(args, cfg) -> None:
    """Install the CLI TTY broker for interactive `ask`/`chat`/`auto` runs.

    Fail-closed everywhere else: no broker on a pipe/redirect, `safe_mode`,
    `--non-interactive`, `approval_policy == "never"`, an unattended run, or the
    `--json`/`--jsonl` machine modes (which own stdout).
    """
    global _cli_broker, _cli_broker_prev
    from .. import security
    if _cli_broker is not None:
        return
    if args.cmd not in ("ask", "chat", "auto"):
        return
    if (sys.stdin is None or sys.stdout is None
            or getattr(sys.stdin, "closed", False)):
        return
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return
    except (AttributeError, OSError, ValueError):
        return
    if bool(getattr(cfg, "safe_mode", False)):
        return
    if bool(getattr(args, "non_interactive", False)):
        return
    approval = str(getattr(cfg, "approval_policy", "ask") or "ask").strip().lower()
    if approval == "never" or bool(getattr(cfg, "_unattended", False)):
        return
    if args.cmd == "ask" and (getattr(args, "json", False)
                              or getattr(args, "jsonl", False)
                              or getattr(args, "print_mode", False)):
        return
    _cli_broker_prev = security.permission_handler()
    _cli_broker = _CliTtyBroker(cfg, lang=str(getattr(cfg, "language", "en") or "en"))
    security.set_permission_handler(_cli_broker)


def _restore_tty_broker() -> None:
    global _cli_broker, _cli_broker_prev
    from .. import security
    if _cli_broker is None:
        return
    security.set_permission_handler(_cli_broker_prev)
    _cli_broker = None
    _cli_broker_prev = None


def env_iso_flag(name: str) -> bool:
    return str(os.environ.get(name, "")).strip().lower() in (
        "1", "true", "yes", "on")


def _dispatch_main(argv=None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Freeze the instance identity BEFORE language/config path lookup and
    # before importing pedacito.config or anything that logs.  Fail closed
    # with exit 2 rather than silently falling back to personal paths.
    from .. import isolation as _isolation
    # Linux split GUI backend only: die with the parent shell (cold-start safe).
    _isolation.arm_parent_death_signal()
    from .. import instances as _instances_mod
    isolated_env = None
    protect_config = False
    try:
        raw_argv, explicit_instance = _instances_mod.extract_instance_flag(
            raw_argv)
        env_instance = str(os.environ.get(
            _instances_mod.ENV_INSTANCE, "") or "")
        if env_instance:
            _instances_mod.validate_instance_name(env_instance)
        raw_argv, isolated, protect_config = (
            _isolation.extract_isolation_flags(raw_argv))
        env_iso = env_iso_flag(_isolation.ENV_ISOLATED)
        if isolated or env_iso:
            isolated_env = _isolation.begin_isolated_cli(
                raw_argv, instance_name=explicit_instance)
            # The isolated private instance already carries the selected
            # name; do not resolve a name from the outer registry again.
            explicit_instance = None
        else:
            # Personal paths are environment-dynamic by contract; a fresh CLI
            # invocation in the same process (tests, embedded callers) must
            # not be stuck on an earlier personal resolution. Named/frozen
            # non-personal identities still fail closed on a mismatch.
            frozen = _instances_mod.frozen_identity()
            if frozen is not None and frozen.is_personal:
                _instances_mod.reset_instance_identity()
        _instances_mod.freeze_for_cli(explicit_name=explicit_instance)
    except (_instances_mod.InstanceError, _isolation.IsolationError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    _configure_stdio_light()
    raw_argv = normalize_cli_argv(raw_argv)
    active_lang = _preparse_lang_light(raw_argv)
    from .parser import (_HELP_FLAGS, _command_position,
                         _normalize_package_alias, build_parser)
    raw_argv = _normalize_package_alias(raw_argv)
    raw_argv, wait_lock_timeout, wait_lock_err = _extract_wait_lock_flag(raw_argv)
    if wait_lock_err and not any(t in ("-h", "--help", "--version") for t in raw_argv):
        print(wait_lock_err, file=sys.stderr)
        return 2
    bare_invocation = (
        _command_position(raw_argv) >= len(raw_argv)
        and not any(t in _HELP_FLAGS for t in raw_argv))
    args = build_parser(lang=active_lang).parse_args(
        _default_codemod_action_light(raw_argv))
    if wait_lock_timeout is not None:
        args.wait_lock = wait_lock_timeout
    # WP-9801: unify `--execution-mode` (canonical) and `--loop` (alias)
    # precedence before config loading so every path (ask, auto, goal,
    # background checks) sees the same manual override. argparse choices
    # reject unknown values with exit 2; the shared resolver gives the same
    # "canonical wins, alias fallback" rule as daemon/RPC/ACP/GUI routes.
    _raw_exec = getattr(args, "execution_mode", None)
    _raw_loop = getattr(args, "loop", None)
    if _raw_exec is not None or _raw_loop is not None:
        from ..loop.modes import resolve_loop_override
        _loop_mode, _loop_mode_error = resolve_loop_override(
            execution_mode=_raw_exec, loop=_raw_loop)
        if _loop_mode_error:
            print(f"ERROR: {_loop_mode_error}", file=sys.stderr)
            return 2
        if _loop_mode:
            args.execution_mode = _loop_mode
            args._loop_override_source = (
                "--execution-mode"
                if _raw_exec is not None and str(_raw_exec).strip()
                else "--loop")
    _enforce_result: dict = {}
    try:
        _enforce_result = _isolation.enforce_after_parse(
            args, raw_argv, isolated_env=isolated_env,
            protect_config=protect_config or bool(
                env_iso_flag(_isolation.ENV_PROTECT_CONFIG))) or {}
    except (_instances_mod.InstanceError, _isolation.IsolationError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    # `pedacito rpc --describe` is a pure protocol-introspection command: no
    # runtime, model, config or index is needed (and none must be touched).
    if args.cmd == "rpc" and getattr(args, "describe", False):
        from .. import rpc as rpc_mod
        print(json.dumps(rpc_mod.describe(), indent=2))
        return 0

    _load_runtime()
    from ..llm.errors import RateLimitPausedError

    if getattr(args, "lang", None):
        i18n.set_current_lang(args.lang)
    # WP-9619 read-only usage reports never load config, a model or an index.
    if getattr(args, "cmd", "") == "usage":
        try:
            return _resolve_handler("usage")(args)
        except Exception as exc:
            print(f"usage: {exc}", file=sys.stderr)
            return 2
    # WP-9621 B: cutover status/preview/refresh never load a model or index;
    # the handler loads a light config itself and keeps zero inference.
    if getattr(args, "cmd", "") == "cutover":
        return _resolve_handler("cutover")(args)
    # `pdc doctor` is the documented alias of `pdc config --doctor`: map it
    # onto the config surface before path/config resolution so both share one
    # implementation (and one set of probes).
    if getattr(args, "cmd", "") == "doctor":
        args.cmd = "config"
        args.doctor = True
        args.check = True
        args.init = False
        args.path = None
        args.force = False
        args.setup = False
        args.reference = False
        args.upgrade = False
        # Preserve an explicit `pdc doctor --fix --dry-run`; the config
        # surface's own --dry-run stays False unless the user asked for it.
        args.dry_run = bool(getattr(args, "dry_run", False))
        if not hasattr(args, "fix"):
            args.fix = False
    if getattr(args, "safe_mode", False):
        print(i18n.t("cli.safe_mode.notice"), file=sys.stderr)
    # `pdc recipe list|show` (and any --dry-run) is offline; a real run
    # renders the prompt and continues through the ordinary ask pipeline, so
    # it picks up the same index, permissions, budget and JSON summary.
    if getattr(args, "cmd", "") == "recipe":
        from .. import recipes as recipes_mod
        if getattr(args, "recipe_action", "") in ("list", "show") \
                or getattr(args, "dry_run", False):
            return _resolve_handler("recipe")(args)
        try:
            _prepare_recipe_run(args)
        except recipes_mod.RecipeError as exc:
            print(i18n.t("cli.error", message=str(exc)), file=sys.stderr)
            return 2
    ask_json = bool(getattr(args, "cmd", "") == "ask"
                    and getattr(args, "json", False))
    if ask_json and getattr(args, "jsonl", False):
        print("ERROR: --json and --jsonl are mutually exclusive: --json "
              "prints exactly one summary object at run end, --jsonl streams "
              "one event per line. Pick one.", file=sys.stderr)
        return 2
    # `ask --json` owns stdout for its single closing object. Point every
    # human line (indexing, progress, diffs, warnings) at stderr from the
    # start, reusing the same redirect the --jsonl path uses further down.
    json_stdout = sys.stdout
    ask_json_emitted = False
    budget_scope = None
    _budget_owned = False

    def _emit_ask_json_early_error(error_msg: str, code: int, cfg_obj=None) -> int:
        nonlocal ask_json_emitted
        if not ask_json or ask_json_emitted:
            return code
        ask_json_emitted = True
        try:
            clean_err = _redact_cli_text(error_msg, cfg_obj)
            summary = {}
            try:
                summary = events_mod.end_run()
            except Exception:
                summary = {}
            payload = _ask_json_report(
                cfg_obj, summary, ok=False, files_changed=[], diff="",
                verify_passed=None, tests_status="not_run")
            if clean_err:
                payload["error"] = clean_err
            try:
                from .cmd_run import _attach_budget_json_fields
                payload = _attach_budget_json_fields(
                    payload, budget_scope,
                    cfg_obj or getattr(budget_scope, "cfg", None), args)
            except Exception:
                pass
            json_stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
            json_stdout.flush()
        except BrokenPipeError:
            raise
        except Exception:
            pass
        return code

    # R10-NEW-04: validate --image attachments BEFORE config loading/server
    # probes, index work, client.check(), or client.warmup(), so malformed or
    # missing inputs never cold-load a huge local model or hit the server.
    try:
        cli_images = _load_cli_images(args)
    except (OSError, ValueError) as e:
        msg = f"ERROR: {e}"
        print(msg, file=sys.stderr)
        return _emit_ask_json_early_error(msg, 2, None)

    if ask_json:
        # BUG-15: only an EXPLICIT --review is a conflict worth naming; the
        # `--json` contract already implies --no-review, and the config's
        # `review = true` stays silent because the caller never asked for the
        # page. stdout stays valid JSON, so the note goes to stderr.
        if getattr(args, "review", False):
            print("Note: --json disables interactive --review; omit --json "
                  "to open the review page.", file=sys.stderr)
        args.no_review = True
        args.review = False
        if hasattr(args, "review_plan"):
            args.review_plan = False
        sys.stdout = sys.stderr
    # BUG-5118: `goal --json` owns stdout for its single summary object; the
    # loop's prose answer goes to stderr, as `ask --json` does.
    if getattr(args, "cmd", "") == "goal" and getattr(args, "json", False):
        args._json_stdout = sys.stdout
        sys.stdout = sys.stderr

    # WP-9108: Resolve ask task & piped stdin BEFORE prefixing args.paths with
    # --root, so `pdc ask --root <dir> "fix the bug"` never prepends `<dir>/`
    # to the user's prompt. Also preserve piped stdin for `auto` and `new`.
    if args.cmd == "ask":
        code = _resolve_ask_task(args)
        if code is not None:
            return _emit_ask_json_early_error(
                getattr(args, "_ask_task_error", "ask requires a task"),
                code, None)
        if getattr(args, "print_mode", False):
            # -p/--print: clean, script-friendly output. Quiet the telemetry
            # ribbon and never open the review page or a permission prompt.
            args.quiet = True
            args.review = False
            args.no_review = True
            if hasattr(args, "review_plan"):
                args.review_plan = False
    elif args.cmd in ("auto", "new"):
        piped = _read_piped_stdin()
        if piped:
            cur_task = str(getattr(args, "task", "") or "").strip()
            args.task = f"{cur_task}\n\n{piped}" if cur_task else piped

    # R2-BUG-02: resolve the project target exactly once, before any config
    # or index work. An omitted optional positional (`rpc`/`acp`/`tui`) is
    # NOT the same as an explicit ".": with `--root A` the target is A, never
    # the caller's current directory. An explicit relative positional path is
    # resolved against `--root` too, so `pdc rpc --root A` run from B can
    # never index B's files into A's index.
    root_arg = getattr(args, "root", None)
    root_path = (Path(root_arg).expanduser().resolve()
                 if root_arg else None)
    if getattr(args, "cmd", "") == "tui":
        project = getattr(args, "project", None)
        if isinstance(project, (list, tuple)):
            project = next((str(p) for p in project if p), None)
        if not project:
            project = str(root_path) if root_path is not None else "."
        elif root_path is None:
            # An explicit TUI directory (even ".") is the workspace. Pin it
            # before _config so an ancestor's .pedacito cannot claim the run.
            target = Path(project).expanduser().resolve()
            if target.is_dir():
                args.root = project = str(target)
        elif not Path(str(project)).is_absolute():
            project = str((root_path / str(project)).resolve())
        args.project = str(project)
        args.paths = [args.project]
    elif hasattr(args, "paths"):
        # An optional positional (`rpc`/`acp`) parses as one string; every
        # consumer below expects a list of paths.
        paths = getattr(args, "paths", None)
        if isinstance(paths, str):
            paths = [paths]
        # B-20: `pdc index --no-summaries` parses an empty positional list
        # (nargs="*"); default an empty/omitted target to "." like every other
        # project command.
        if paths is None or not paths:
            paths = [str(root_path)] if root_path is not None else ["."]
        elif root_path is not None:
            paths = [p if Path(str(p)).is_absolute()
                     else str((root_path / str(p)).resolve()) for p in paths]
        args.paths = paths

    # `pdc index scope ...` is pure local scope management: no config, model
    # or index needed. WP-9013 owns the tree/rules implementation.
    if getattr(args, "index_scope", False):
        return _cmd_index_scope(args, _root(args))

    # A non-TTY `pdc setup` (including a bare `pdc` when no config exists)
    # must never enter the interactive wizard: on Windows NUL stdin can look
    # like a TTY and input() then raises EOFError. Treat it as non-interactive
    # exactly like the POSIX pipe path, and keep EOFError as a last-resort
    # clean exit rather than a traceback.
    if args.cmd == "setup" and not _stdio_is_interactive():
        args.non_interactive = True

    # Early offline dispatch (WP-8203b): these commands need no config, model
    # or index. Recovery is a local journal operation (even the preview must
    # work while another run holds the lock); imports are offline and
    # read-only unless the caller opts in; daemon/agents/sessions are
    # loopback-only and must exit 0 cleanly offline; worktree/update/deps/
    # dataset/train/distill/bundle/setup/profile own their lightweight local
    # reads and must work on a machine with no valid config. Handlers come
    # from the explicit registry, resolved through the synced runtime
    # namespace so monkeypatch overrides keep working.
    if args.cmd in _registry.EARLY_COMMANDS:
        if args.cmd == "setup":
            try:
                return _resolve_handler(args.cmd)(args)
            except EOFError:
                print("Setup needs an interactive terminal; re-run with "
                      "`pdc setup --yes` or `pdc setup --non-interactive`.",
                      file=sys.stderr)
                return 2
        return _resolve_handler(args.cmd)(args)

    # `acp` owns stdout for JSON-RPC 2.0. Point every human line at stderr
    # before config/index work starts, so not even setup chatter can corrupt
    # the protocol stream; `_cmd_rpc` recovers the real stream from `args`.
    if args.cmd == "acp":
        args._protocol_out = sys.stdout
        sys.stdout = sys.stderr

    # `config --setup` repairs a broken config, so it runs before _config().
    if args.cmd == "config" and getattr(args, "setup", False):
        try:
            interactive_setup(Path(args.path) if args.path else None,
                              force=args.force)
        except ConfigError as e:
            print(f"Setup failed: {e}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            print("\n" + i18n.t("cli.setup_cancelled"), file=sys.stderr)
            return 130
        return 0

    # The GUI loads config per project (and can create it), so it must start
    # even when no valid config exists yet.
    if args.cmd == "gui":
        from .. import gui as gui_mod
        code = gui_mod.run(
            port=args.port, open_browser=args.open_browser,
            project=args.project, profile=args.profile,
            browser_only=getattr(args, "browser_only", False),
            split_protect_config=bool(
                _enforce_result.get("split_protect_config")))
        return 0 if code is None else int(code)

    # Workflows/workspaces are inert local data: list/validate/status need no
    # model or index, but run/resume/index load a (light) config inside their
    # handler, so an invalid `.pedacito.toml` must still surface a clean
    # config error instead of an unhandled traceback (R2-05).
    if args.cmd in _registry.GUARDED_EARLY_COMMANDS:
        try:
            return _resolve_handler(args.cmd)(args)
        except ConfigError as e:
            print(i18n.t("cli.config_error", message=str(e)), file=sys.stderr)
            return 2
    if args.cmd == "models":
        action = getattr(args, "action", "show")
        if action == "list":  # BUG-001: `models list` is an alias of `show`
            action = "show"
        # `show` prints the available/configured models with the active
        # profile's tuned numbers; it is also the fall-through default.
        name = _registry.MODELS_ACTION_HANDLERS.get(action, "_cmd_models_show")
        return globals()[name](args)
    if args.cmd == "profiles":
        try:
            return _resolve_handler("profiles")(args, _light_config(args))
        except ConfigError as e:
            print(i18n.t("cli.config_error", message=str(e)), file=sys.stderr)
            return 2
    # The light commands: handler(args), ConfigError -> exit 2 (registry).
    if args.cmd in _registry.LIGHT_COMMANDS:
        try:
            return _resolve_handler(args.cmd)(args)
        except ConfigError as e:
            print(i18n.t("cli.config_error", message=str(e)), file=sys.stderr)
            return 2

    # `how` needs a model connection but no project, index or vram budget.
    if args.cmd == "how":
        from ..how import HowError, run_cli as run_how
        try:
            return run_how(args)
        except (ConfigError, HowError) as e:
            print(f"How error: {e}", file=sys.stderr)
            return 2
        except LLMError as e:
            print(f"\nERROR: {e}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("\n" + i18n.t("cli.cancelled"), file=sys.stderr)
            return 130

    # `bench economy` is the offline WP-9306 economy benchmark-readiness
    # comparator: it must exit through a model-free path BEFORE any normal
    # bench execution (no config load, no model, no vram budget, no live
    # run). Route it explicitly so the guarantee survives any reordering of
    # the bench handling below.
    if args.cmd == "bench" \
            and str(getattr(args, "benchmark", "") or "").strip() == "economy":
        try:
            return _resolve_handler("bench")(args)
        except ConfigError as e:
            print(i18n.t("cli.config_error", message=str(e)), file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            print("\n" + i18n.t("cli.cancelled"), file=sys.stderr)
            return 130

    # `bench --list`/`--recent` need no model or vram; a real run loads the
    # full config (and therefore the server settings) inside _cmd_bench.
    if args.cmd == "bench":
        try:
            return _resolve_handler("bench")(args)
        except ConfigError as e:
            print(i18n.t("cli.config_error", message=str(e)), file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            print("\n" + i18n.t("cli.cancelled"), file=sys.stderr)
            return 130

    # `explain` never builds an index; check before touching config or server.
    if args.cmd == "explain":
        root = _root(args)
        if index_mod.Index.load(root) is None:
            print(
                f"\nNo index found for {root}.\n"
                "`pedacito explain` answers questions about an already-indexed\n"
                "project; it never builds an index itself.\n\n"
                "To use it:\n"
                "  1. navigate to a project you have indexed, or index this one\n"
                f"     with:  pedacito index {root}\n"
                f"  2. then run: pedacito explain {root} -q \"your question\"\n",
                file=sys.stderr)
            return 2

    # `config --upgrade` edits one file and needs no model, hardware or even a
    # parseable existing config (it validates and reports that itself). Run it
    # before `_config` so a missing --config/--path gets a helpful message
    # instead of the loader's "does not exist" error.
    if args.cmd == "config" and getattr(args, "upgrade", False):
        return _resolve_handler("config")(args, None)

    # WP-9805A: `pdc doctor --json` is an offline structured diagnostic report;
    # it must still answer when no config exists or the config is broken.
    if (args.cmd == "config" and getattr(args, "doctor", False)
            and getattr(args, "json", False)
            and getattr(args, "bundle", None) is None
            and not getattr(args, "fix", False)):
        try:
            cfg = _config(args)
        except ConfigError as e:
            args._config_error = str(e)
            cfg = None
        return _resolve_handler("config")(args, cfg)

    try:
        cfg = _config(args)
    except ConfigError as e:
        err_msg = _redact_cli_text(f"Config error: {e}")
        print(err_msg, file=sys.stderr)
        return _emit_ask_json_early_error(err_msg, 2, None)
    _loop_source = str(getattr(args, "_loop_override_source", "") or "")
    if _loop_source:
        try:
            cfg.sources["execution_mode"] = _loop_source
        except Exception:
            pass

    no_think = bool(getattr(args, "no_think", False))
    cli_effort = getattr(args, "effort", None)
    inline_profile_think = getattr(cfg, "_inline_profile_thinking", "")
    raw_think = "off" if no_think else (cli_effort or inline_profile_think or None)
    if raw_think:
        from .. import thinking as thinking_mod
        from ..llm.client import resolve_effective_effort
        from ..llm.thinking_wire import resolve_requested_thinking_level

        norm_think = thinking_mod.normalize_level(raw_think)
        raw_model = str(getattr(cfg, "model", "") or "")
        clean_model, _ = thinking_mod.parse_inline_thinking(raw_model)
        spec = thinking_mod.resolve_thinking_spec(
            clean_model or raw_model,
            base_url=str(getattr(cfg, "base_url", "") or ""),
            provider=str(getattr(cfg, "provider", "") or ""),
            server_kind=str(getattr(cfg, "server_kind", "") or ""),
            cfg=cfg,
        )
        if norm_think == "default":
            effective_think = "default"
        else:
            capped = resolve_requested_thinking_level(
                cfg, thinking_level=norm_think)
            effective_think = (
                spec.clamp_level(capped) if spec.supports_thinking else capped
            )

        src = ("--no-think" if no_think
               else ("--think" if cli_effort else "profile:level"))
        cfg.thinking_level = effective_think
        cfg.disable_thinking = (effective_think == "off")
        if cli_effort or no_think:
            legacy_arg = "off" if no_think else cli_effort
            if legacy_arg == "xhigh":
                legacy_arg = "max"
            elif legacy_arg == "on":
                legacy_arg = "default"
            cfg._cli_effort = legacy_arg
            if legacy_arg == "default":
                cfg.reasoning_effort = "default"
            else:
                cfg.reasoning_effort = resolve_effective_effort(
                    cfg, cli_effort=legacy_arg)
        else:
            cfg.reasoning_effort = (
                "max" if effective_think == "xhigh"
                else ("default" if effective_think == "on" else effective_think)
            )
        try:
            cfg.sources["thinking_level"] = src
            cfg.sources["disable_thinking"] = src
            cfg.sources["reasoning_effort"] = src
        except Exception:
            pass

    cfg._safe_mode_requested_apply = bool(
        getattr(cfg, "safe_mode", False) and getattr(args, "apply", False))
    if getattr(cfg, "safe_mode", False):
        # Safe mode is read-only everywhere: no edits, verification command,
        # DOM check or trajectory write can be turned back on by a subcommand.
        if hasattr(args, "apply"):
            args.apply = False
        if hasattr(args, "verify_cmd"):
            args.verify_cmd = None
        if hasattr(args, "verify_dom"):
            args.verify_dom = False
        if hasattr(args, "save_trajectory"):
            args.save_trajectory = False
        if hasattr(args, "no_review"):
            args.no_review = True
        if hasattr(args, "review"):
            args.review = False

    # WP-9010 (CLI-03): apply the --allow-shell/--allow-write/--permission-mode/
    # --approval-policy overrides, then install the interactive TTY broker for
    # plain ask/chat/auto on a terminal.
    _apply_permission_flags(args, cfg)
    _install_tty_broker(args, cfg)

    # `ask`/`auto`/`new --background` submit to the daemon and print the
    # session id immediately: no client, index build or model load here.
    if getattr(args, "background", False) and args.cmd in ("ask", "auto", "new"):
        return _submit_background(args, cfg)

    locals_ref = None
    try:
        if args.cmd in ("ask", "explain", "auto", "goal"):
            from .cmd_run import _begin_budget_scope
            budget_scope, _budget_owned = _begin_budget_scope(
                args, cfg, _root(args), args.cmd)
            if getattr(budget_scope, "preflight_error", ""):
                raise LLMError(budget_scope.preflight_error)
            _cli_bind_run_budget(args, cfg)
        if args.cmd == "config":
            return _resolve_handler("config")(args, cfg)

        if args.cmd == "tui":
            from .. import tui as tui_mod
            root = _root(args)
            resume_ref = getattr(args, "resume", None)
            resume_context = ""
            if resume_ref:
                from .. import checkpoint as _cp
                resume_context = _resume_from_session_store(
                    root, "tui", str(resume_ref or "latest"))
                if not resume_context:
                    cp = (_cp.latest(root, "tui") or _cp.latest(root, "chat")
                          or _cp.latest(root, "ask"))
                    if cp is not None:
                        resume_context = _cp.render(cp)
                if not resume_context:
                    print("No prior TUI/chat session to resume.",
                          file=sys.stderr)
            if getattr(args, "yes", False):
                cfg.review = False
                cfg._tui_auto_yes = True
                if (not getattr(cfg, "safe_mode", False)
                        and getattr(args, "apply", True)
                        and not getattr(args, "permission_mode", None)):
                    cur_mode = str(
                        getattr(cfg, "permission_mode", "ask") or "ask"
                    ).strip().lower()
                    if cur_mode == "ask":
                        cfg.permission_mode = "accept-edits"
                        try:
                            cfg.sources["permission_mode"] = "--yes"
                        except Exception:
                            pass
            try:
                cli_images = _load_cli_images(args)
            except (OSError, ValueError) as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 2
            wait_lock = float(getattr(args, "wait_lock", 0.0) or 0.0)
            if getattr(args, "apply", True):
                try:
                    workspace.acquire_lock(root, wait_timeout=wait_lock)
                except workspace.ProjectBusy as e:
                    print(f"ERROR: {e}", file=sys.stderr)
                    return 2
                _LOCKED.append(root)
            headless = bool(getattr(args, "headless", False)) \
                or not _stdio_is_interactive()
            tui_stdout = sys.stdout
            if bare_invocation and headless:
                tui_stdout = _TelemetrySuppressingStream(tui_stdout)
            width = getattr(args, "width", None)
            height = getattr(args, "height", None)
            screen_reader = True if getattr(args, "screen_reader", False) else None
            attach_daemon = bool(getattr(args, "attach_daemon", False))
            if attach_daemon:
                try:
                    cfg._attach_daemon = True
                except Exception:
                    pass
            if width or height or resume_context:
                session = _call_tui_startup(
                    tui_mod.TuiSession, root, cfg,
                    attach_daemon=attach_daemon,
                    headless=headless, stdin=sys.stdin,
                    stdout=tui_stdout,
                    apply=bool(getattr(args, "apply", True)),
                    initial_task=str(getattr(args, "task", "") or ""),
                    initial_images=cli_images,
                    width=width, height=height,
                    lang=getattr(args, "lang", None),
                    screen_reader=screen_reader)
                if attach_daemon:
                    try:
                        session.attach_daemon = True
                    except Exception:
                        pass
                if resume_context:
                    session.resume_context = resume_context
                    session._resume_ctx_from_store = False
                return session.run()
            return _call_tui_startup(
                tui_mod.run_tui, root, cfg,
                attach_daemon=attach_daemon,
                initial_task=str(getattr(args, "task", "") or ""),
                initial_images=cli_images,
                apply=bool(getattr(args, "apply", True)),
                headless=headless, stdin=sys.stdin, stdout=tui_stdout,
                lang=getattr(args, "lang", None),
                screen_reader=screen_reader)

        if args.cmd == "calibrate":
            return _resolve_handler("calibrate")(args, cfg)

        if args.cmd == "eval":
            from .. import evalrun
            return evalrun.run_cli(args, cfg)

        if args.cmd == "map":
            idx = _get_index(args, cfg, None, rebuild=False, summarise=False)
            if args.tier == "flat":
                text = idx.render()
            elif args.tier == "cards":
                text = idx.render_files(line_ranges=cfg.file_card_line_ranges)
            elif args.tier == "dirs":
                text = idx.render_dirs()
            elif args.tier == "ranked":
                budget = max(400, int(cfg.flat_map_token_budget))
                text = idx.render_ranked(cfg, args.task, budget)
                print(f"[tier: ranked; budget {budget}]", file=sys.stderr)
            else:
                text, tier = idx.map_for_prompt(cfg, task=args.task)
                print(f"[tier: {tier}]", file=sys.stderr)
            print(text)
            print(f"\n[{estimate_tokens(text):,} tokens in every prompt]", file=sys.stderr)
            return 0

        if args.cmd == "restore":
            root = _root(args)
            if not getattr(args, "list", False) \
                    and not getattr(args, "dry_run", False):
                ok, reason = workspace.check_maintenance_safe(
                    root, action="restore",
                    force=bool(getattr(args, "force", False)))
                if not ok:
                    print(f"ERROR: {reason}", file=sys.stderr)
                    return 2
            cp_target = getattr(args, "checkpoint", None) \
                or (getattr(args, "snapshot", None)
                    if str(getattr(args, "snapshot", None) or "").startswith("cp_")
                    else None)
            if cp_target and getattr(args, "baseline", False):
                print("restore: --checkpoint/--snapshot wins over --baseline; "
                      f"restoring {cp_target} instead of the pristine "
                      "baseline.", file=sys.stderr)
            elif not cp_target and getattr(args, "baseline", False):
                # R13-010: `pdc restore` alone reverts the most recent run.
                # `--baseline` (alias `--all`) restores the pristine workspace
                # baseline instead, so nobody has to guess `pdc checkout`.
                try:
                    cp_target = checkpoints_mod.baseline_id(root)
                except checkpoints_mod.CheckpointError as e:
                    print(f"restore: {e}", file=sys.stderr)
                    return 2
                if not cp_target:
                    print("restore --baseline: this project has no checkpoint "
                          "yet (nothing was recorded before the first run); "
                          "run `pedacito checkpoints` to see the history.",
                          file=sys.stderr)
                    return 1
                print(i18n.t("cli.restore.baseline.summary"),
                      file=sys.stderr)
            if cp_target:
                # A checkpoint id (cp_...) is accepted in addition to a backup
                # timestamp name.
                try:
                    cid = checkpoints_mod.resolve_id(root, cp_target)
                except checkpoints_mod.CheckpointError as e:
                    print(f"restore: {e}", file=sys.stderr)
                    return 2
                dry = bool(getattr(args, "dry_run", False))
                result = checkpoints_mod.restore_checkpoint(
                    root, cid, dry_run=dry)
                if dry:
                    for rel in result["restored"]:
                        print(f"  would restore {rel}", file=sys.stderr)
                    for rel in result["deleted"]:
                        print(f"  would delete  {rel}", file=sys.stderr)
                    for rel in result.get("identical") or []:
                        print(f"  unchanged {rel} (already byte-identical "
                              "on disk)", file=sys.stderr)
                    head = result.get("head_id") or checkpoints_mod.head_id(root)
                    print(f"would restore {result['files']} file(s) from "
                          f"checkpoint {cid}; head is unchanged ({head}) "
                          "(dry run: nothing written)", file=sys.stderr)
                    return 0
                for rel in result["restored"]:
                    print(f"  restored {rel}", file=sys.stderr)
                for rel in result["deleted"]:
                    print(f"  deleted  {rel}", file=sys.stderr)
                for rel in result.get("identical") or []:
                    print(f"  unchanged {rel} (already byte-identical on disk)",
                          file=sys.stderr)
                print(f"restored {result['files']} file(s) from checkpoint "
                      f"{cid}; head is now {cid}", file=sys.stderr)
                if result.get("safety_id"):
                    print(f"  safety snapshot: {result['safety_id']}",
                          file=sys.stderr)
                return 0
            snaps = workspace.list_backups(root)
            if not snaps:
                print(f"No backups under {root}/.pedacito/backups/", file=sys.stderr)
                return 1
            if args.list:
                for sdir in snaps:
                    files = [f for f in sdir.rglob("*") if f.is_file()]
                    print(f"  {sdir.name}   {len(files)} file(s): "
                          + ", ".join(f.relative_to(sdir).as_posix() for f in files[:4]))
                return 0
            chosen = next((s2 for s2 in snaps if s2.name == args.snapshot), None) \
                if args.snapshot else snaps[0]
            if chosen is None:
                print(f"No snapshot named {args.snapshot}. "
                      f"Try `pedacito restore --list`.", file=sys.stderr)
                return 1
            files = workspace.restore(root, chosen, dry_run=args.dry_run)
            verb = "would restore" if args.dry_run else "restored"
            for f in files:
                print(f"  {verb} {f}", file=sys.stderr)
            print(f"{verb} {len(files)} file(s) from {chosen.name}", file=sys.stderr)
            if getattr(args, "delete_created", False):
                gone = workspace.delete_created(root, chosen, dry_run=args.dry_run)
                dverb = "would delete" if args.dry_run else "deleted"
                for f in gone:
                    print(f"  {dverb} {f} (created by that run)", file=sys.stderr)
                print(f"{dverb} {len(gone)} created file(s)", file=sys.stderr)
            else:
                made = workspace.created_files(root, chosen)
                if made:
                    print(f"  that run also created {len(made)} file(s) "
                          f"({', '.join(made[:4])}); add --delete-created to "
                          "remove them", file=sys.stderr)
            return 0

        if args.cmd == "files":
            root = _root(args)
            root_r = root.resolve()
            # `files` is the documented first command; bootstrap the workspace
            # so there is a .pedacitoignore to edit.
            workspace.ensure(root, cfg.manage_gitignore, cfg.create_ignore_file)
            m = _matcher(args, root)
            exts = set(CODE_EXTS)
            if cfg.include_references:
                exts |= set(REFERENCE_EXTS)
            exts |= {e if e.startswith(".") else "." + e for e in cfg.extra_extensions}
            chosen = {f.resolve() for f in select(args.paths, root, m, exts)}
            idx = index_mod.Index.load(root)
            indexed_files = (
                {rel for rel in idx.files if (root / rel).is_file()}
                if idx is not None else None
            )
            seen_resolved: set[Path] = set()
            code = ref = skip = 0
            pruned: dict[str, int] = {}
            for p in args.paths:
                pp = Path(p)
                for f in sorted(pp.rglob("*")) if pp.is_dir() else [pp]:
                    try:
                        rel_raw = f.relative_to(root).as_posix()
                    except ValueError:
                        rel_raw = f.name
                    if f.is_symlink():
                        skip += 1
                        try:
                            resolved = f.resolve()
                            exists = resolved.exists()
                        except OSError:
                            exists = False
                            resolved = None
                        if not exists or resolved is None:
                            print(f"  skip  {rel_raw}   [broken symlink]",
                                  file=sys.stderr)
                            continue
                        try:
                            target_rel = resolved.relative_to(root_r).as_posix()
                        except ValueError:
                            print(f"  skip  {rel_raw}   [symlink outside root]",
                                  file=sys.stderr)
                            continue
                        print(f"  skip  {rel_raw}   [symlink -> {target_rel}]",
                              file=sys.stderr)
                        continue
                    if not f.is_file():
                        continue
                    try:
                        resolved = f.resolve()
                    except OSError:
                        continue
                    try:
                        rel = f.relative_to(root).as_posix()
                    except ValueError:
                        try:
                            rel = resolved.relative_to(root_r).as_posix()
                        except ValueError:
                            rel = f.name
                    if resolved in chosen:
                        if resolved in seen_resolved:
                            continue
                        seen_resolved.add(resolved)
                        if indexed_files is not None and rel not in indexed_files:
                            skip += 1
                            print(f"  skip  {rel}   [not in index]",
                                  file=sys.stderr)
                            continue
                        is_ref = (idx.is_reference(rel)
                                  if indexed_files is not None and idx is not None
                                  else f.suffix.lower() not in CODE_EXTS)
                        kind = "ref  " if is_ref else "code "
                        code, ref = code + (kind == "code "), ref + (kind == "ref  ")
                        print(f"  {kind} {rel}")
                        continue
                    skip += 1
                    # Collapse ignored directories to one line.
                    parts = rel.split("/")
                    top = next((("/".join(parts[: i + 1]))
                                for i in range(len(parts) - 1)
                                if m.excluded("/".join(parts[: i + 1]) + "/x")), None)
                    if top:
                        pruned[top] = pruned.get(top, 0) + 1
                        continue
                    why = ("ignored" if m.excluded(rel) else
                           f"extension {f.suffix or '(none)'} not indexed")
                    print(f"  skip  {rel}   [{why}]", file=sys.stderr)
            for d, n in sorted(pruned.items()):
                print(f"  skip  {d}/   [ignored directory, {n} file(s)]", file=sys.stderr)
            print(f"\n{code} code + {ref} reference indexed, {skip} skipped",
                  file=sys.stderr)
            return 0

        if args.cmd == "cost":
            idx = _get_index(args, cfg, None, rebuild=True, summarise=False)
            plan = index_mod.summary_plan(idx, cfg)
            calls = plan["unit_calls"] + plan["file_calls"]
            mins = calls * 80 / args.tps / 60
            flat_t = estimate_tokens(idx.render())
            cards_t = estimate_tokens(idx.render_files(line_ranges=cfg.file_card_line_ranges))
            dirs_t = estimate_tokens(idx.render_dirs())
            print(f"{plan['units']} units across {len(idx.files)} files "
                  f"({len(idx.code_files)} code, {len(idx.reference_files)} reference)")
            print(f"  eligible for a summary : {plan['eligible']}")
            print(f"  skipped, has docstring : {plan['skipped_documented']}")
            print(f"  skipped, is a method   : {plan['skipped_methods']}")
            print(f"  reference (never summ.): {plan['skipped_references']}")
            print(f"  LLM calls              : {plan['unit_calls']} units + "
                  f"{plan['file_calls']} files = {calls}")
            print(f"  first index @ {args.tps:.0f} tok/s : ~{mins:.0f} min (cached after)")
            print(f"\nmap size, flat  : {flat_t:,} tokens")
            print(f"map size, cards : {cards_t:,} tokens"
                  f"   <- used above {cfg.flat_map_token_budget:,}")
            print(f"map size, dirs  : {dirs_t:,} tokens"
                  f"   <- used when cards exceed "
                  f"{cfg.flat_map_token_budget * 2:,}")
            return 0

        if getattr(args, "replay", None):
            from .. import replay as replay_mod
            try:
                client = replay_mod.Replayer(args.replay)
            except OSError as e:
                msg = f"Cannot read the recording: {e}"
                print(msg, file=sys.stderr)
                return _emit_ask_json_early_error(msg, 2, cfg)
            client.cfg = cfg
            print(f"[replaying {args.replay}: no model server is used]",
                  file=sys.stderr)
        else:
            # R12-F3: before touching the model transport, fail with a
            # controlled diagnostic when the required HTTP client is absent
            # (e.g. a `pip install --no-deps` minimal install). Offline paths
            # (`map`/`files`/`cost`, `index --no-summaries`, `acp` startup)
            # keep working without it.
            _needs_model_http = not (
                args.cmd == "acp"
                or args.cmd in _OFFLINE_INDEX_COMMANDS
                or (args.cmd == "index"
                    and getattr(args, "no_summaries", False)))
            if _needs_model_http:
                from .. import deps as _deps_mod
                _missing_deps = _deps_mod.missing_required_runtime_deps()
                if _missing_deps:
                    _msg = _deps_mod.required_runtime_deps_message(_missing_deps)
                    print(_msg, file=sys.stderr)
                    return _emit_ask_json_early_error(_msg, 2, cfg)
            # WP-9701 Slice 1B: a policy refusal at client-bind time
            # (spend cap, local_only, fixed-model pin, bad endpoint) is a
            # blocked-before-dispatch refusal: print the honest zeroed
            # telemetry + fix hint and exit nonzero, never a raw traceback.
            from .. import model_policy as _model_policy
            try:
                client = LLMClient(cfg)
            except _model_policy.ModelPolicyError as e:
                err_msg = _redact_cli_text(str(e), cfg)
                print(f"\nERROR: {err_msg}", file=sys.stderr)
                for line in _predispatch_cli_lines(err_msg):
                    print(line, file=sys.stderr)
                return _emit_ask_json_early_error(err_msg, 1, cfg)
            # DF-026: a static `index --no-summaries` never talks to the
            # server. DF-015: `acp` must answer initialize/session/new before
            # a model is reachable; a real prompt turn still uses this client.
            if _needs_model_http:
                # A budgeted run avoids even the non-billable /models probe
                # before the durable ledger is enforcing the ceiling.
                _budget_active = bool(
                    budget_scope is not None
                    and getattr(budget_scope, "active", False))
                if not _budget_active:
                    client.check()
            if getattr(args, "record", False):
                from .. import replay as replay_mod
                rpath = replay_mod.record_path(_root(args))
                client = replay_mod.Recorder(client, rpath)
                print(f"[recording model responses to {rpath}]", file=sys.stderr)

        # `new` runs before indexing: the project directory usually does not
        # exist yet, and the skeleton gets its own in-memory index.
        if args.cmd == "new":
            from .. import scaffold
            try:
                cli_images = _load_cli_images(args)
            except (OSError, ValueError) as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 2
            root = _new_project_path(args.project, cfg)
            spec = scaffold.load_spec(
                prompt=args.task, spec_file=args.spec,
                max_chars=cfg.max_spec_chars)
            _cli_evict_other_local_servers(cfg)
            # One run-scoped collector covers refine + plan + skeleton +
            # implementation, so the closing line aggregates the whole build.
            events_mod.begin_run()
            if cli_images:
                cfg._task_images = cli_images
            try:
                if getattr(args, "refine", False):
                    spec.text = _refine_task_text(cfg, client, root, spec.text,
                                                  "new")
                _new_verify = (args.verify
                               if getattr(args, "verify", None) is not None
                               else cfg.auto_verify)
                if _new_verify and loop._task_named_tests(_new_verify):
                    # BUG-1006: same consent stamp as `auto` above.
                    cfg._tests_user_consent = True
                if getattr(args, "verify", None) is not None \
                        and str(args.verify).strip():
                    # B-06: an explicit `--verify CMD` is the granted test
                    # command for the autonomous loop -- set it so the
                    # per-task impacted tests actually run via the internal
                    # runner even when allow_shell=false (never dropped).
                    cfg.test_command = str(args.verify).strip()
                    cfg.verify_tests = True
                    try:
                        cfg.sources["test_command"] = "--verify"
                    except Exception:
                        pass
                code = scaffold.run_new(
                    root, cfg, client, spec,
                    apply=args.apply, review=args.review,
                    plan_only=args.plan_only, force=args.force,
                    verbose=True, complex=args.complex,
                    verify=_new_verify,
                    repair_rounds=args.repair if getattr(args, "repair", None) is not None
                    else cfg.auto_repair_rounds,
                    max_tasks=args.max_tasks if getattr(args, "max_tasks", None) is not None
                    else cfg.auto_max_tasks,
                    max_minutes=args.max_minutes
                    if getattr(args, "max_minutes", None) is not None
                    else cfg.auto_max_minutes,
                    keep_going=args.keep_going,
                    design=bool(getattr(args, "design", False)),
                    no_complex=bool(getattr(args, "no_complex", False)),
                    no_git=bool(getattr(args, "no_git", False)),
                    auto_install=bool(getattr(args, "auto_install", False)
                                      or cfg.auto_install_deps),
                    log_command="command: " + " ".join(sys.argv))
            finally:
                if cli_images and hasattr(cfg, "_task_images"):
                    delattr(cfg, "_task_images")
                run_summary = events_mod.end_run()
            line = events_mod.run_line(run_summary)
            sys.stdout.flush()
            sys.stderr.flush()
            if line:
                print("\n" + line, file=sys.stderr)
            else:
                s = client.stats
                print(f"\n[{s['calls']} calls, "
                      f"{s['completion_tokens']} tokens out, "
                      f"{s['seconds']:.0f}s]", file=sys.stderr)
            # H5-05: a `new --complex` build that left failed ([!]) or
            # unverified ([?]) task boxes in the plan must exit non-zero,
            # never silently 0 -- the caller relied on the run "finishing".
            if code == 0 and args.complex and args.apply:
                plan_file = root / getattr(cfg, "auto_plan_file", "PLAN.md")
                try:
                    if plan_file.is_file():
                        for _ln in plan_file.read_text(
                                encoding="utf-8").splitlines():
                            if _ln.strip().startswith(("- [!]", "- [?]")):
                                code = 1
                                break
                except OSError:
                    pass
            return code

        if args.cmd == "index":
            root = _root(args)
            wait_lock = float(getattr(args, "wait_lock", 0.0) or 0.0)
            try:
                workspace.acquire_lock(root, wait_timeout=wait_lock)
            except workspace.ProjectBusy as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 2
            _LOCKED.append(root)
            try:
                workspace.ensure(root, cfg.manage_gitignore,
                                 cfg.create_ignore_file)
                idx = index_mod.build(
                    args.paths, cfg,
                    client=None if args.no_summaries
                    else roles_mod.client_for(cfg, "summarizer", client),
                    root=root, summarise=not args.no_summaries,
                    matcher=_matcher(args, root),
                    resummarise=args.resummarise)
            except sqlite3.Error as e:
                busy = _cli_sqlite_busy_message(e)
                if busy is not None:
                    print(f"ERROR: {busy}", file=sys.stderr)
                else:
                    print(f"ERROR: index database error: {e}", file=sys.stderr)
                return 1
            print(f"Indexed {len(idx.chunks)} units across {len(idx.files)} files "
                  f"({len(idx.code_files)} code, {len(idx.reference_files)} reference) "
                  f"-> {index_mod.state_dir(root)}", file=sys.stderr)
            return 0

        # `acp` builds a static index (no summaries) so the protocol can answer
        # initialize/session/new with no model server; a prompt turn still runs
        # through the same engine and the already-built LLMClient (DF-015).
        defer_model = args.cmd == "acp"
        # RPC/chat-RPC resolve strict_cost/max_cost per request, after startup
        # has already finished. Never spend startup model summaries outside a
        # task ledger/receipt: build the static index (reusing cached
        # summaries) and let each request's budgeted ledger own its calls.
        rpc_surface = args.cmd == "rpc" or bool(getattr(args, "rpc", False))
        defer_summaries = defer_model or rpc_surface
        task_summaries_ok = not defer_summaries
        if not defer_model and args.cmd in ("ask", "auto") \
                and not getattr(args, "replay", None):
            _task_pre = str(getattr(args, "task", "") or "").strip()
            if _task_pre:
                _proceed, task_summaries_ok = _cli_task_context_preflight(
                    args, cfg, client, _task_pre)
        idx = _get_index(args, cfg, None if defer_summaries else client,
                         rebuild=getattr(args, "reindex", False),
                         summarise=not defer_summaries and task_summaries_ok)
        # Evict resident models on other local servers (e.g. Strata <-> Lemonade)
        # before loading this profile so they never fight for VRAM/RAM.
        if not defer_model and _cli_evict_other_local_servers(cfg):
            cfg = _refit_after_evict(args, cfg)
            # WP-9701 Slice 1B: same blocked-before-dispatch treatment as the
            # primary client construction above.
            from .. import model_policy as _model_policy
            try:
                client = LLMClient(cfg)
            except _model_policy.ModelPolicyError as e:
                err_msg = _redact_cli_text(str(e), cfg)
                print(f"\nERROR: {err_msg}", file=sys.stderr)
                for line in _predispatch_cli_lines(err_msg):
                    print(line, file=sys.stderr)
                return _emit_ask_json_early_error(err_msg, 1, cfg)
        # Load the model here with a clear message rather than stalling
        # silently inside the first gather step.
        if not defer_model:
            client.warmup()
        if not defer_summaries and task_summaries_ok \
                and args.cmd in ("ask", "chat", "auto", "rpc") \
                and cfg.refresh_summaries:
            index_mod.refresh_summaries(
                idx, roles_mod.client_for(cfg, "summarizer", client), cfg,
                limit=int(cfg.refresh_summaries))
        agent = Agent(idx, client, cfg)
        # Quiet release check on a daemon thread (pedacito.update): warms the
        # 24 h cache for `pdc update`; never blocks the task, silent when
        # offline or opted out.
        update_mod.check_for_update_async(cfg)
        from .. import steering
        if args.cmd in ("ask", "chat") and steering.Steering.available() \
                and not getattr(args, "json", False):
            cfg._interactive = True
            cfg._ask_user = steering.terminal_question
        elog = events_mod.get(_root(args), cfg)
        if getattr(args, "jsonl", False):
            elog.tee = sys.stdout
            sys.stdout = sys.stderr
        events_mod.attach(client, elog)
        elog.emit("session_start", cmd=args.cmd, model=cfg.model,
                  tier=cfg.active_tier, pack=prompts_pack(cfg),
                  fingerprint=prompts_fingerprint(cfg),
                  # WP-8106: record whether auto-fit sized this run's budgets
                  # and the effective context window + its provenance.
                  auto_fit=bool(getattr(cfg, "auto_fit", True)),
                  context_tokens=int(getattr(cfg, "context_tokens", 0) or 0),
                  context_origin=(getattr(cfg, "sources", None) or {}).get(
                      "context_tokens", "default"))
        hooks_mod.fire(cfg, _root(args), "session_start", cmd=args.cmd) \
            if hooks_mod.has_hooks(cfg, "session_start", _root(args)) else None

        root = _root(args)
        from .. import checkpoint
        resume_context = ""
        if args.cmd == "ask" and getattr(args, "continue_", False):
            resume_context = _resume_from_session_store(root, "ask", "latest")
            if not resume_context:
                cp = checkpoint.latest(root, "ask")
                if cp is None:
                    msg = ("No ask checkpoint to continue. Run `pedacito ask` "
                           "once first, or omit --continue.")
                    print(msg, file=sys.stderr)
                    return _emit_ask_json_early_error(msg, 2, cfg)
                resume_context = checkpoint.render(cp)
        elif args.cmd == "chat" and getattr(args, "resume", None):
            resume_context = _resume_from_session_store(
                root, "chat", args.resume or "latest")
            if not resume_context:
                cp = checkpoint.latest(root, "chat")
                if cp is None:
                    print("No chat checkpoint to resume.", file=sys.stderr)
                    return 2
                resume_context = checkpoint.render(cp)
            print("\n" + resume_context, file=sys.stderr)
        wait_lock = float(getattr(args, "wait_lock", 0.0) or 0.0)
        if args.cmd in ("ask", "chat", "auto") and getattr(args, "apply", False):
            try:
                workspace.acquire_lock(root, wait_timeout=wait_lock)
            except workspace.ProjectBusy as e:
                msg = f"ERROR: {e}"
                print(msg, file=sys.stderr)
                return _emit_ask_json_early_error(msg, 2, cfg)
            _LOCKED.append(root)
        # Slash commands rebind these, so share them through a dict.
        locals_ref = {"cfg": cfg, "client": client, "agent": agent, "idx": idx,
                      "resume_context": resume_context}

        if args.cmd in ("ask", "auto"):
            # --allow-tool: task-local, validated, and cleared after the run.
            forced = _allow_tool_names(args)
            if forced is None:
                return _emit_ask_json_early_error(
                    "unknown --allow-tool action", 2, cfg)
            cfg._force_tools = forced

        if args.cmd == "explain":
            return _resolve_handler("explain")(args, client, agent,
                                                 images=cli_images or None)

        def _run_task_inner(task: str, apply=None, refine=None, plan=None):
            """Execute one task end to end through the shared inner loop.
            `apply`/`refine`/`plan` override the command-line defaults (the
            `rpc` requests carry them per turn); None means "use the args"."""
            nonlocal idx, agent, cfg, client
            cfg, client, agent = locals_ref["cfg"], locals_ref["client"], locals_ref["agent"]
            idx = locals_ref["idx"]
            if refine:
                task = _refine_task_text(cfg, client, root, task, "ask")
            prior_context = str(locals_ref.get("resume_context", "") or "")
            if prior_context:
                locals_ref["resume_context"] = ""
            locals_ref["last_result"] = None
            want_apply = bool(args.apply) if apply is None else bool(apply)
            from .. import plan as plan_mod
            if plan is None:
                want_plan = getattr(args, "plan", False) or (
                    not getattr(args, "no_plan", False)
                    and plan_mod.should_plan(task, idx, cfg))
            else:
                want_plan = bool(plan)
            from .cmd_run import (_loop_summary_line,
                                  _select_loop_decision)
            _loop_decision = _select_loop_decision(cfg, task=task)
            locals_ref["loop_decision"] = _loop_decision
            if args.cmd == "ask" and not locals_ref.get("_loop_line_printed"):
                _loop_line = _loop_summary_line(_loop_decision)
                if _loop_line:
                    print(_loop_line, file=sys.stderr)
                    locals_ref["_loop_line_printed"] = True
            if want_plan and not _wants_review(args, cfg):
                if (getattr(args, "review_plan", False)
                        and (sys.stdin is None
                             or getattr(sys.stdin, "closed", False))):
                    raise ConfigError(
                        "ERROR: --review-plan requires interactive stdin "
                        "(missing interactive capability: stdin is closed).")
                if cli_images:
                    cfg._task_images = list(cli_images)
                from .cmd_run import (_capture_terminal_results,
                                      _consume_terminal_result)
                _tevents: list = []
                try:
                    with _with_prior_context(cfg, prior_context):
                        with _capture_terminal_results(
                                root, cfg) as _tevents:
                            code = plan_mod.run_planned(
                                root, cfg, client, idx, task, apply=want_apply,
                                confirm=_confirm_plan
                                if getattr(args, "review_plan", False)
                                else None,
                                strict=bool(getattr(args, "strict", False)))
                finally:
                    if cli_images and hasattr(cfg, "_task_images"):
                        delattr(cfg, "_task_images")
                fresh = index_mod.Index.load(root)
                if fresh is not None:
                    idx = fresh
                    agent.index = idx
                    locals_ref["idx"] = idx
                if isinstance(code, int):
                    # the planned path reports an exit code; give `rpc` a
                    # result-shaped object so its summary frame is uniform
                    from types import SimpleNamespace
                    tr = SimpleNamespace(reply=None, applied=False, results=[],
                                         steps=[], stats={}, tests_ok=None,
                                         ok=(code == 0), idx=idx)
                    _consume_terminal_result(
                        tr, agent, _tevents, args=args,
                        apply=want_apply, review=_wants_review(args, cfg),
                        task=task)
                    locals_ref["last_result"] = tr
                    return tr
                return code
            echo_stream = getattr(client, "echo_stream", None)
            suppress_protocol_stream = bool(
                args.cmd == "ask" and want_apply and echo_stream
                and not getattr(args, "rpc", False))
            if suppress_protocol_stream:
                # Applied edit blocks are protocol, not user-facing prose.
                # Buffer the answer so a clean apply cannot leak raw markers
                # before the parser has a chance to consume them.
                client.echo_stream = False
            from .cmd_run import (_capture_terminal_results,
                                  _consume_terminal_result)
            try:
                with _with_prior_context(cfg, prior_context):
                    with _capture_terminal_results(root, cfg) as _tevents:
                        tr = loop.run_task(
                            root, cfg, client, agent, idx, task,
                            apply=want_apply,
                            review=_wants_review(args, cfg),
                            images=cli_images or None)
            finally:
                if suppress_protocol_stream:
                    client.echo_stream = echo_stream
            _consume_terminal_result(
                tr, agent, _tevents, args=args, apply=want_apply,
                review=_wants_review(args, cfg), task=task)
            if suppress_protocol_stream and not getattr(args, "json", False):
                reply = _ask_reply_for_stdout(
                    getattr(tr, "reply", ""),
                    bool(getattr(tr, "applied", False)))
                if reply:
                    print(reply)
            elif args.cmd == "ask" and not getattr(args, "json", False) \
                    and _interleaved_ask(cfg) \
                    and not (getattr(tr, "results", None) or []):
                # B-19: the interleaved engine speaks over the native tool
                # channel (no stdout echo_stream sink), so a read-only
                # question with 0 edit blocks would otherwise print only
                # "[no edit blocks in the reply]" and drop the prose answer.
                # Print the assistant's prose answer here, never swallow it.
                reply = (getattr(tr, "reply", "") or "").strip()
                if reply:
                    print(reply)
            locals_ref["last_result"] = tr
            idx = tr.idx
            agent.index = idx
            locals_ref["idx"] = idx
            return tr

        def run(task: str, apply=None, refine=None, plan=None):
            """One task end to end, then the telemetry ribbon on stderr
            (config `show_telemetry`; suppressed in --jsonl / rpc modes)."""
            try:
                return _run_task_inner(task, apply=apply, refine=refine,
                                       plan=plan)
            finally:
                _print_telemetry_ribbon(args, locals_ref)
                _clear_forced_tools(locals_ref.get("cfg"))

        def save_checkpoint(task: str):
            """Persist what the last task actually said, for --continue/--resume."""
            tr = locals_ref.get("last_result")
            if tr is None:
                return
            msgs = getattr(agent, "_messages", None) or []
            checkpoint.save(
                root, args.cmd, task, msgs,
                getattr(tr, "reply", "") if tr is not None else "", cfg,
                extra={"steps": list(getattr(tr, "steps", []) or [])[:60],
                       "applied": bool(getattr(tr, "applied", False))})
            post_cp, pre_cp = _tr_checkpoints(tr)
            mirror = locals_ref.get("mirror")
            if mirror is not None:
                # The incremental mirror already owns this session; just
                # flush what the task produced (BUG-5106/5107). Keep its
                # model/profile identity in sync with a live /profile switch.
                _cur_cfg = locals_ref.get("cfg") or cfg
                if _cur_cfg is not None:
                    mirror.set_identity(_cur_cfg)
                mirror.capture(msgs, str(getattr(tr, "reply", "") or ""),
                               checkpoint_id=post_cp,
                               pre_checkpoint_id=pre_cp)
            else:
                _persist_session_store(
                    root, args.cmd, task, tr, msgs,
                    checkpoint_id=post_cp, pre_checkpoint_id=pre_cp,
                    model=str(getattr(cfg, "model", "") or ""),
                    profile=str(getattr(cfg, "active_profile", "") or ""))

        if args.cmd == "acp":
            # Agent Client Protocol bridge over the exact same warm engine.
            from .. import rpc as _rpc_mod
            _rpc_tok = _rpc_mod.bind_run_context(
                cfg=cfg, root=root, args=args)
            try:
                return _resolve_handler("acp")(args, cfg, client, idx, root,
                                               locals_ref, run,
                                               save_checkpoint, elog)
            finally:
                _rpc_mod.reset_run_context(_rpc_tok)
        if args.cmd == "rpc" or getattr(args, "rpc", False):
            # machine-client transport instead of the terminal REPL
            from .. import rpc as _rpc_mod
            _rpc_tok = _rpc_mod.bind_run_context(
                cfg=cfg, root=root, args=args)
            try:
                return _resolve_handler("rpc")(args, cfg, client, idx, root,
                                               locals_ref, run,
                                               save_checkpoint, elog)
            finally:
                _rpc_mod.reset_run_context(_rpc_tok)

        if args.cmd == "auto" and _auto_mode_nudge(args, root):
            # The user accepted the nudge: run the very same prompt as a
            # single-pass Task. `auto --plan FILE` is a checklist path, not
            # the ask boolean, so reset the planning knobs before falling
            # through to the ask branch (a true one-pass run, no PLAN.md).
            args.cmd = "ask"
            args.task = str(args.task).strip()
            args.plan = False
            args.no_plan = True
            print("  [running as a single-pass Task (ask)]", file=sys.stderr)

        if args.cmd == "ask":
            json_mode = bool(getattr(args, "json", False))
            ask_task = args.task
            if getattr(args, "max_minutes", None) is not None:
                # BUG-218: a per-task wall-clock cap the caller can set
                # without editing config (0 = no limit).
                import math
                val = float(args.max_minutes)
                if not math.isfinite(val) or val < 0:
                    raise ConfigError(
                        "ERROR: --max-minutes must be a finite number >= 0, "
                        f"got {args.max_minutes!r}")
                cfg.max_task_seconds = (
                    max(1, int(round(val * 60.0))) if val > 0 else 0
                )
            if getattr(args, "verify_dom", False):
                cfg.verify_dom = True
                # BUG-1004: the flag is the user's per-run consent to load
                # this project's page in the headless browser (the docs sell
                # `ask --verify-dom` as standing alone); allow_shell stays the
                # boundary for gates armed by config or task text instead.
                cfg._dom_user_consent = True
            # --verify-cmd is an in-memory `auto_verify` override for this run
            # (source: --verify-cmd); no config file is written.
            verify_cmd = _ask_verify_command(args, cfg)
            if getattr(args, "save_trajectory", False):
                # One-run override; the config key itself is untouched.
                cfg._save_trajectory = True
                cfg.sources["record_trajectories"] = "--save-trajectory"
            if verify_cmd and loop._task_named_tests(verify_cmd):
                cfg._tests_user_consent = True
            if json_mode:
                # One run-scoped collector covers refine + the task, so turns/
                # elapsed/tokens are exactly this run's model calls.
                events_mod.begin_run()
            if getattr(args, "refine", False):
                ask_task = _refine_task_text(cfg, client, root, ask_task,
                                             "ask")
            run_summary: dict = {}
            snapshot = _ask_workspace_snapshot(root) if json_mode else None
            state = {"changed": None, "diff": "", "verify": None,
                     "verify_ran": False, "emitted": False}

            def _changes():
                """Applied file changes, from the edit results when the run
                applied them and from the pre-run workspace snapshot for the
                planned path (which returns no per-edit records)."""
                if state["changed"] is None:
                    snap_changed, snap_diff = _ask_diff_since(root, snapshot)
                    tr_now = locals_ref.get("last_result")
                    res_changed, res_diff = _ask_result_changes(
                        tr_now, bool(getattr(tr_now, "applied", False)))
                    state["changed"] = sorted(set(snap_changed)
                                              | set(res_changed))
                    state["diff"] = res_diff or snap_diff
                return state["changed"], state["diff"]

            def _finish(code, ok=None, error: str = ""):
                """Emit the one --json object (once) and return the exit code;
                exit-code semantics stay exactly as they were."""
                nonlocal ask_json_emitted
                if json_mode and not state["emitted"]:
                    state["emitted"] = True
                    ask_json_emitted = True
                    try:
                        changed, diff = _changes()
                        tr_now = locals_ref.get("last_result")
                        if ok is None:
                            ok = _ask_task_ok(args, cfg, tr_now,
                                              state["verify"],
                                              state["verify_ran"])
                        # BUG-003: `verify_passed` reports ONLY an explicit
                        # --verify-cmd outcome. When no verify command ran it
                        # is null (never the impacted-test verdict, which used
                        # to leak a false `verify_passed: false` beside
                        # `ok: true`); the impacted-test verdict rides the
                        # separate additive `tests_status` field instead.
                        payload = _ask_json_report(
                            cfg, run_summary, ok=ok, files_changed=changed,
                            diff=diff,
                            verify_passed=(state["verify"]
                                           if state["verify_ran"] else None),
                            tests_status=_tests_status(
                                tr_now, state["verify"], state["verify_ran"]))
                        try:
                            from .cmd_run import (_attach_loop_json_fields,
                                                  _should_expose_loop_fields)
                            _loop_dec = locals_ref.get("loop_decision")
                            if _loop_dec is not None and \
                                    _should_expose_loop_fields(args, _loop_dec):
                                payload = _attach_loop_json_fields(
                                    payload, _loop_dec)
                        except Exception:
                            pass
                        if not ok:
                            err_text = str(error or "").strip()
                            if not err_text and tr_now is not None:
                                err_text = str(
                                    getattr(tr_now, "budget_reason", "") or ""
                                ).strip()
                            if not err_text and state["verify_ran"] \
                                    and state["verify"] is False:
                                err_text = "verification failed: --verify-cmd returned nonzero"
                            if err_text:
                                payload["error"] = loop.safe_text(err_text, cfg)
                        if tr_now is not None and not getattr(tr_now, "applied", False):
                            reply_text = str(getattr(tr_now, "reply", "") or "")
                            if reply_text:
                                payload["reply"] = loop.safe_text(
                                    _ask_reply_for_stdout(reply_text, False), cfg)
                        try:
                            from .cmd_run import _attach_budget_json_fields
                            payload = _attach_budget_json_fields(
                                payload, budget_scope, cfg, args)
                        except Exception:
                            pass
                        json_stdout.write(
                            json.dumps(payload, ensure_ascii=False) + "\n")
                        json_stdout.flush()
                    finally:
                        if snapshot is not None:
                            snapshot.cleanup()
                _close_session_mirror(locals_ref)
                return code

            # BUG-5106: write the user turn NOW, before the first model call,
            # and stream each turn into the store as it is produced. An
            # interrupted run then still has its transcript for --continue,
            # tree, export and rewind.
            mirror = _SessionMirror(
                root, "ask", str(ask_task or ""),
                model=str(getattr(cfg, "model", "") or ""),
                profile=str(getattr(cfg, "active_profile", "") or "")).start()
            locals_ref["mirror"] = mirror
            if mirror.session_id:
                cfg._session_id = mirror.session_id

            try:
                outcome = run(ask_task)
            except KeyboardInterrupt:
                _cancel_client(locals_ref)
                mirror.capture(getattr(agent, "_messages", None) or [])
                if json_mode:
                    run_summary.update(events_mod.end_run())
                print("\nCancelled. Nothing further was applied; "
                      "`pedacito restore` undoes anything already written.",
                      file=sys.stderr)
                return _finish(130, ok=False, error="cancelled")
            except RateLimitPausedError as e:
                _cancel_client(locals_ref)
                mirror.capture(getattr(agent, "_messages", None) or [])
                if json_mode:
                    run_summary.update(events_mod.end_run())
                print(f"\n{_rate_limit_banner(e, cfg)}", file=sys.stderr)
                try:
                    e._cli_banner_emitted = True
                except Exception:
                    pass
                elog.emit("exit", code=1)
                _finish(1, ok=False, error=str(e))
                raise
            except LLMError as e:
                mirror.capture(getattr(agent, "_messages", None) or [])
                if json_mode:
                    run_summary.update(events_mod.end_run())
                elog.emit("exit", code=1)
                _finish(1, ok=False, error=str(e))
                raise
            except BrokenPipeError:
                _cancel_client(locals_ref)
                mirror.capture(getattr(agent, "_messages", None) or [])
                _close_session_mirror(locals_ref)
                if snapshot is not None:
                    snapshot.cleanup()
                raise
            except BaseException as exc:
                # Unexpected failure: keep whatever turns happened.
                mirror.capture(getattr(agent, "_messages", None) or [])
                if json_mode and not isinstance(exc, ConfigError):
                    run_summary.update(events_mod.end_run())
                    _finish(2 if isinstance(exc, ConfigError) else 1,
                            ok=False, error=str(exc))
                else:
                    _close_session_mirror(locals_ref)
                raise
            else:
                if json_mode:
                    run_summary.update(events_mod.end_run())
            try:
                save_checkpoint(ask_task)
            except (OSError, ValueError):
                pass                 # checkpointing must not lose the task
            except KeyboardInterrupt:
                _cancel_client(locals_ref)
                mirror.capture(getattr(agent, "_messages", None) or [])
                print("\nCancelled. Nothing further was applied; "
                      "`pedacito restore` undoes anything already written.",
                      file=sys.stderr)
                return _finish(130, ok=False, error="cancelled")
            print("\n" + _usage_line(client), file=sys.stderr)
            from .. import replay as replay_mod
            replay_mod.report(client)
            tr = locals_ref.get("last_result")
            from .cmd_run import (_is_budget_refusal_result,
                                  _budget_refusal_detail,
                                  _budget_refusal_banner)
            if _is_budget_refusal_result(tr):
                msg = _budget_refusal_banner(
                    cfg, _budget_refusal_detail(tr, budget_scope))
                print(f"\nERROR: {msg}", file=sys.stderr)
                # WP-9701 Slice 1B: spend-cap refusal blocked before dispatch.
                for line in _predispatch_cli_lines(msg):
                    print(line, file=sys.stderr)
                elog.emit("exit", code=1)
                return _finish(1, ok=False, error=msg)
            if _safe_mode_policy_refusal(cfg, tr):
                msg = ("SAFE MODE REFUSAL: the requested edit/apply was blocked "
                       "by policy; no changes were applied.")
                print(msg, file=sys.stderr)
                elog.emit("exit", code=1)
                return _finish(1, ok=False, error=msg)
            changed, diff = _changes() if snapshot is not None else ([], "")
            applied_work = bool(
                getattr(args, "apply", False)
                and (bool(changed) or getattr(tr, "applied", False)
                     or (isinstance(outcome, int) and outcome == 0)))
            state["verify"], state["verify_ran"] = _ask_verify_outcome(
                root, cfg, verify_cmd, tr, applied=applied_work)
            note = _red_verdict_note(args, tr)
            if note:
                print("\n" + note, file=sys.stderr)
            strict = (_strict_replay_error(args, client)
                      or _strict_task_error(args, tr))
            if strict:
                print(f"ERROR: {strict}", file=sys.stderr)
                elog.emit("exit", code=1)
                return _finish(1, ok=False, error=strict)
            # BUG-212: reserve exit 0 for runs that landed work. An --apply
            # run whose every edit block failed used to exit 0 with only
            # [FAIL] lines as the signal; an autonomous caller had no cheap
            # verdict. An honest "No changes:" declaration still passes,
            # report-only tasks have no unaccepted edit clauses, and review
            # sign-off stays a human decision, not a CI failure.
            terminal_error = str(getattr(tr, "terminal_error", "") or "")
            if tr is not None and not _wants_review(args, cfg):
                if getattr(tr, "ok", None) is False:
                    # BUG-313: the planned path can exit 1 with ZERO failed
                    # tasks when --strict rejects a task's edits/tests; the
                    # old "reported failed tasks" text contradicted the
                    # loop's own "[N done, 0 failed]" summary.
                    msg = ("ERROR: the planned run did not finish cleanly "
                           "(failed tasks, or --strict rejected a task's "
                           "edits/tests)")
                    print(msg, file=sys.stderr)
                    elog.emit("exit", code=1)
                    return _finish(1, ok=False, error=msg)
                if getattr(tr, "budget_hit", False):
                    reason = str(getattr(tr, "budget_reason", "") or "")
                    stopped = _task_budget_stop_label(reason)
                    msg = f"stopped: {stopped} (task budget exhausted)"
                    print(msg, file=sys.stderr)
                    # WP-91104: never an opaque "cancelled" — the explicit
                    # timeout copy plus the one-step Resume hint.
                    explicit = _timeout_stop_text(reason)
                    if explicit:
                        print(explicit, file=sys.stderr)
                        hint = i18n.t("resume.hint")
                        print(hint if hint != "resume.hint" else
                              "Resume: re-run the same task to continue from "
                              "the saved turn context and checkpoint.",
                              file=sys.stderr)
                    elog.emit("exit", code=1)
                    return _finish(1, ok=False, error=explicit or msg)
                landed = bool(getattr(tr, "applied", False)
                              or getattr(tr, "settled", False))
                if (getattr(args, "apply", False)
                        and not landed
                        and not loop._is_noop(getattr(tr, "reply", "") or "")):
                    results = getattr(tr, "results", []) or []
                    if results:
                        msg = (f"ERROR: NOTHING APPLIED: {len(results)}/"
                               f"{len(results)} edit block(s) failed; zero "
                               "files were changed")
                        if terminal_error:
                            msg = f"{msg} ({terminal_error})"
                        print(msg, file=sys.stderr)
                        rejection = _schema_rejection_note(cfg, tr)
                        if rejection:
                            print(rejection, file=sys.stderr)
                        elog.emit("exit", code=1)
                        return _finish(1, ok=False, error=msg)
                    if getattr(tr, "unaccepted", None):
                        msg = ("ERROR: NOTHING APPLIED: no task clause was "
                               "addressed by an edit")
                        if terminal_error:
                            msg = f"{msg} ({terminal_error})"
                        print(msg, file=sys.stderr)
                        rejection = _schema_rejection_note(cfg, tr)
                        if rejection:
                            print(rejection, file=sys.stderr)
                        elog.emit("exit", code=1)
                        return _finish(1, ok=False, error=msg)
            if terminal_error:
                print(f"ERROR: {terminal_error}", file=sys.stderr)
                elog.emit("exit", code=1)
                return _finish(1, ok=False, error=terminal_error)
            try:
                from .cmd_run import (_dry_run_apply_hint,
                                      _dry_run_apply_hint_needed)
                if _dry_run_apply_hint_needed(args, cfg, tr):
                    print("\n" + _dry_run_apply_hint(), file=sys.stderr)
            except Exception:
                pass
            elog.emit("exit", code=0)
            return _finish(0)

        if args.cmd == "auto":
            # One run-scoped collector covers refine + planning + every task
            # + post-run verification; the closing line aggregates the run.
            events_mod.begin_run()
            if cli_images:
                cfg._task_images = list(cli_images)
            mirror = _SessionMirror(
                root, "auto",
                str(getattr(args, "task", "") or "auto plan run"),
                model=str(getattr(cfg, "model", "") or ""),
                profile=str(getattr(cfg, "active_profile", "") or "")).start()
            locals_ref["mirror"] = mirror
            if mirror.session_id:
                cfg._session_id = mirror.session_id
            try:
                auto_handler = _resolve_handler("auto")
                try:
                    code = auto_handler(args, cfg, client, idx, root,
                                        mirror=mirror)
                except TypeError as exc:
                    if "mirror" not in str(exc):
                        raise
                    code = auto_handler(args, cfg, client, idx, root)
            finally:
                _close_session_mirror(locals_ref)
                _clear_forced_tools(cfg)
                if cli_images and hasattr(cfg, "_task_images"):
                    delattr(cfg, "_task_images")
                run_summary = events_mod.end_run()
            line = events_mod.run_line(run_summary)
            if line:
                print("\n" + line, file=sys.stderr)
            strict = _strict_replay_error(args, client)
            if strict:
                print(f"ERROR: {strict}", file=sys.stderr)
                return 1
            return code

        if args.cmd == "goal":
            events_mod.begin_run()
            mirror = _SessionMirror(
                root, "goal",
                str(getattr(args, "condition", "") or "goal"),
                model=str(getattr(cfg, "model", "") or ""),
                profile=str(getattr(cfg, "active_profile", "") or "")).start()
            locals_ref["mirror"] = mirror
            if mirror.session_id:
                cfg._session_id = mirror.session_id
            try:
                code = _resolve_handler("goal")(args, cfg, client, idx, root,
                                                mirror=mirror)
            finally:
                _close_session_mirror(locals_ref)
                run_summary = events_mod.end_run()
            line = events_mod.run_line(run_summary)
            if line:
                print("\n" + line, file=sys.stderr)
            return code

        # chat: interactive loop with the index kept warm between tasks
        try:
            import readline  # noqa: F401  (arrow-key history/editing)
        except ImportError:       # Windows without pyreadline: plain input
            pass
        def banner():
            """One-line status shown at the start of a chat session."""
            bits = [f"model {cfg.model}"]
            if cfg.active_profile:
                bits.insert(0, f"profile {cfg.active_profile}")
            bits.append("writes ON" if args.apply else "dry run")
            return " | ".join(bits)

        print(f"Index is warm. {banner()}", file=sys.stderr)
        print("Type a task, or /help for commands.", file=sys.stderr)

        # CORE-05: ONE durable SessionStore session for the whole interactive
        # chat, instead of `store.create_session()` per turn (which split every
        # prompt into its own session). `save_checkpoint` flushes each turn's
        # assistant output into this same session via `locals_ref["mirror"]`.
        mirror = _SessionMirror(
            root, "chat", "",
            model=str(getattr(cfg, "model", "") or ""),
            profile=str(getattr(cfg, "active_profile", "") or "")).start()
        locals_ref["mirror"] = mirror
        if mirror.session_id:
            cfg._session_id = mirror.session_id

        while True:
            if sys.stdin is None or getattr(sys.stdin, "closed", False):
                print(file=sys.stderr)
                break
            try:
                task = input("\n> ").strip()
            except (EOFError, KeyboardInterrupt, OSError, ValueError, RuntimeError):
                print(file=sys.stderr)
                break
            if not task:
                continue
            if task.lower() in {"quit", "exit", "q"}:
                break
            if task.startswith("/"):
                if _chat_command(task, args, cfg, locals_ref) is False:
                    break
                cfg, client, agent = locals_ref["cfg"], locals_ref["client"], locals_ref["agent"]
                continue
            try:
                _mirror_cfg = locals_ref.get("cfg")
                if _mirror_cfg is not None:
                    mirror.set_identity(_mirror_cfg)
                mirror.new_user_turn(task)
                if steering.Steering.available() and cfg.allow_steering:
                    with steering.Steering() as steer:
                        locals_ref["cfg"]._steer = steer.queue
                        try:
                            run(task)
                        finally:
                            locals_ref["cfg"].__dict__.pop("_steer", None)
                else:
                    run(task)
                try:
                    save_checkpoint(task)
                except (OSError, ValueError):
                    pass                 # checkpointing must not end the session
            except KeyboardInterrupt:
                # Ctrl-C stops the current task, never the whole session.
                try:
                    c = locals_ref["client"]
                    c.cancel()
                    if hasattr(c, "_cancel"):
                        c._cancel.clear()
                    ev = getattr(c, "cancel_event", None)
                    if ev is not None and callable(getattr(ev, "clear", None)):
                        ev.clear()
                except Exception:
                    pass
                print("\n  [cancelled; the session is still open -- edits "
                      "already written can be undone with `pedacito restore`]",
                      file=sys.stderr)
            except RateLimitPausedError as e:
                # WP-9105 5C: surface the pause, never re-run the prompt. The
                # interactive loop stays open so the user can re-run later.
                try:
                    c = locals_ref["client"]
                    c.cancel()
                    if hasattr(c, "_cancel"):
                        c._cancel.clear()
                    ev = getattr(c, "cancel_event", None)
                    if ev is not None and callable(getattr(ev, "clear", None)):
                        ev.clear()
                except Exception:
                    pass
                print(f"\n{_rate_limit_banner(e, cfg)}", file=sys.stderr)
            except LLMError as e:
                print(f"\nERROR: {e}", file=sys.stderr)
        _close_session_mirror(locals_ref)
        if (sys.stdin.isatty() and sys.stdout.isatty()
                and bool(getattr(cfg, "show_update_reminder", True))):
            reminder = update_mod.active_dev_reminder(
                cfg, lang=getattr(cfg, "language", "en"))
            if reminder:
                print(reminder, file=sys.stderr)
        strict = _strict_replay_error(args, client)
        if strict:
            print(f"ERROR: {strict}", file=sys.stderr)
            return 1
        return 0

    except ConfigError as e:
        err_msg = _redact_cli_text(str(e), cfg)
        print(err_msg, file=sys.stderr)
        # WP-9701 Slice 1B: a config/policy refusal blocked before dispatch.
        for line in _predispatch_cli_lines(err_msg):
            print(line, file=sys.stderr)
        return _emit_ask_json_early_error(err_msg, 2, cfg)
    except sqlite3.OperationalError as e:
        busy = _cli_sqlite_busy_message(e)
        if busy is None:
            raise
        err_msg = _redact_cli_text(busy, cfg)
        print(f"ERROR: {err_msg}", file=sys.stderr)
        return _emit_ask_json_early_error(err_msg, 1, cfg)
    except BrokenPipeError:
        _cancel_client(locals_ref)
        if locals_ref is not None:
            _close_session_mirror(locals_ref)
        raise
    except KeyboardInterrupt:
        _cancel_client(locals_ref)
        if locals_ref is not None:
            _close_session_mirror(locals_ref)
        print("\n" + i18n.t("cli.cancelled"), file=sys.stderr)
        return _emit_ask_json_early_error("cancelled", 130, cfg)
    except RateLimitPausedError as e:
        banner = _redact_cli_text(_rate_limit_banner(e, cfg), cfg)
        if not getattr(e, "_cli_banner_emitted", False):
            print(f"\n{banner}", file=sys.stderr)
        try:
            workspace.log_event(_root(args), f"ERROR: {banner}", "ERROR")
        except Exception:
            pass                       # no project root yet; nothing to log to
        return _emit_ask_json_early_error(banner, 1, cfg)
    except LLMError as e:
        err_msg = _redact_cli_text(str(e), cfg)
        try:
            from .cmd_run import (_budget_refusal_banner,
                                  _is_budget_refusal_text)
            if _is_budget_refusal_text(err_msg) or (
                    budget_scope is not None
                    and getattr(budget_scope, "preflight_error", "")):
                err_msg = _budget_refusal_banner(cfg, err_msg)
        except Exception:
            pass
        print(f"\nERROR: {err_msg}", file=sys.stderr)
        # WP-9701 Slice 1B: a blocked-before-dispatch refusal shows the
        # honest zeroed telemetry + fix hint (exit code stays nonzero).
        for line in _predispatch_cli_lines(err_msg):
            print(line, file=sys.stderr)
        try:
            workspace.log_event(_root(args), f"ERROR: {err_msg}", "ERROR")
        except Exception:
            pass                       # no project root yet; nothing to log to
        return _emit_ask_json_early_error(err_msg, 1, cfg)
    finally:
        try:
            if getattr(cfg, "_cli_run_budget_bound", False):
                cfg.__dict__.pop("_run_budget", None)
                cfg.__dict__.pop("_cli_run_budget_bound", None)
        except Exception:
            pass
        try:
            if budget_scope is not None and _budget_owned:
                from .cmd_run import _end_budget_scope
                if _end_budget_scope(budget_scope, True):
                    globals()["_LAST_BUDGET_EXPORT_FAILURE"] = (
                        str(getattr(budget_scope, "_export_error", "")
                            or "requested receipt export failed"))
        except Exception:
            pass
        _restore_tty_broker()

