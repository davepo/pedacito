"""Slash-command handlers and task runners."""
from __future__ import annotations

import copy
import difflib
import hashlib
import inspect
import ipaddress
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from .. import btw as btw_mod
from .. import checkpoints as checkpoints_mod
from .. import events as events_mod
from .. import gitinfo
from .. import gitops
from .. import how as how_mod
from .. import i18n
from .. import index as index_mod
from .. import llm as llm_mod
from .. import loop
from .. import memory as memory_mod
from .. import modelcard
from .. import personas as personas_mod
from .. import plan as plan_mod
from .. import processes
from .. import profiles as profiles_mod
from .. import prompts as prompts_mod
from .. import roles as roles_mod
from .. import runner as runner_mod
from .. import safety
from .. import security
from .. import select as select_mod
from .. import servers as servers_mod
from .. import skills as skills_mod
from .. import testsel
from .. import themes as themes_mod
from .. import update as update_mod
from .. import workspace
from .. import agent as agent_mod
from ..command_aliases import TUI_COMMAND_ALIASES, resolve_tui_command
from . import common as _tui_common
from .common import sr_rows
from .common import _untrusted_text
from .common import _ALT_SCREEN_OFF, _ALT_SCREEN_ON, _MOUSE_SGR_ON, _FILES_LIMIT, _MAP_FILE_LIMIT, _MAP_SYMBOL_KINDS, _MAP_SYMBOL_LIMIT, _SWAP_ARROW, _active_label, _as_int, _fit, _meter, _safe_glyph, _truncate_visible

if "/create-skill" not in _tui_common._SLASH_COMMANDS:
    _tui_common._SLASH_COMMANDS.append("/create-skill")
# WP-9802: the Spanish skills alias lives beside the canonical /skills entry
# so the slash popup offers it too (the shared alias table stays frozen here).
if "/habilidades" not in _tui_common._SLASH_COMMANDS:
    _tui_common._SLASH_COMMANDS.append("/habilidades")
for _chat_cmd in ("/ask", "/how", "/chat-mode", "/resume", "/copy", "/auth",
                  "/ignore", "/bell", "/think-view", "/agents", "/cutover",
                  "/control", "/hunks", "/revise-hunk", "/steer", "/pause",
                  # WP-9805A: offline failure diagnosis and the redacted,
                  # manually shared bug report (zero model calls by default).
                  "/autopsy", "/debug-report",
                  # WP-9902: unified project inbox (summary cards, lazy detail,
                  # locate/revise/resume, supervision observe/promote, compare).
                  "/inbox",
                  # WP-9904: rationale recipes, rule->sensor promotion, import.
                  "/recipes", "/import",
                  # WP-91001B: paired-device grant status & revocation (the
                  # host-side loopback admin surface, beside the CLI `pdc
                  # remote` commands; distinct from the /control session
                  # remoting concept).
                  "/remote",
                  # WP-91002A: the offline extensions manager (list / install
                  # / enable / disable / rollback / remove / test). Extensions
                  # stay invisible on the default screen (Invariant 7); this
                  # only adds the slash command to the composer popup.
                  "/extensions",
                  # WP-91002B: sanitized Pedacito-format trajectory export
                  # (opt-in, explicit subcommand only — nothing on the default
                  # screen, nothing exported without /trajectories export).
                  "/trajectories",
                  # WP-91004 Invariant 7: enterprise providers (Azure OpenAI,
                  # AWS Bedrock, Google Vertex AI) are configured only through
                  # this explicit advanced command — the default provider
                  # surfaces never list them.
                  "/enterprise"):
    if _chat_cmd not in _tui_common._SLASH_COMMANDS:
        _tui_common._SLASH_COMMANDS.append(_chat_cmd)
# WP-91003: on-demand editor / local-MCP / runtime detection (the /ide alias
# sits beside it). Detection and one-click opt-in only — nothing on the
# default screen (Invariant 7), nothing enabled without an explicit command.
for _integ_cmd in ("/integrations", "/ide"):
    if _integ_cmd not in _tui_common._SLASH_COMMANDS:
        _tui_common._SLASH_COMMANDS.append(_integ_cmd)
for _prefix, _completion in (("/as", "/ask "),
                             ("/ho", "/how "),
                             ("/ag", "/agents "),
                             # WP-91002A: /ext is unambiguous (/expand is
                             # "/exp", /exit is "/exi").
                             ("/ext", "/extensions "),
                             # WP-91002B: /traj is unambiguous (/tree is
                             # "/tre", /tools is "/too").
                             ("/traj", "/trajectories "),
                             # WP-91004: /ent is unambiguous (/expand is "/exp",
                             # /exit is "/exi", /effort is "/eff").
                             ("/ent", "/enterprise ")):
    _tui_common._TAB_PREFIX.setdefault(_prefix, _completion)


# --- WP-9903: /visual on-demand visual debugging ------------------------------
# English fallbacks for `tui.visual.*` used until the locale catalogs carry
# them (i18n.t degrades to the raw key when a translation is missing; these
# keep the English text readable in every catalog state, then 4D parity adds
# the translations).
_TUI_VISUAL_FALLBACKS = {
    "help": ("Visual debugging: capture a selected element with a real browser "
             "viewport, preview the redacted outbound payload, and replay "
             "before/after to verify a responsive repair."),
    "usage": (
        "Usage:\n"
        "  /visual capture URL [--selector S] [--viewport WxH] "
        "[--actions \"...\"] [--out path.png]\n"
        "  /visual replay [CAPTURE_JSON] [--viewport WxH] [--selector S] "
        "[--out path.png]\n"
        "  /visual preview [CAPTURE_JSON] [--preview-out path.json]\n"
        "  /visual send [TOKEN] --consent\n"
        "  /visual help"),
    "captured": ("Captured {url} (viewport {viewport}, selector {selector}). "
                 "Stored as the last capture for /visual replay."),
    "replayed": "Replayed capture (viewport {viewport}); before/after below.",
    "capture_failed": "Visual capture failed: {err}",
    "replay_failed": "Visual replay failed: {err}",
    "preview": ("Redacted outbound payload preview (NOTHING has been sent). "
                "Dispatch requires /visual send [TOKEN] --consent."),
    "sent": "Dispatched with explicit consent (token {token}).",
    "declined": "Declined \u2014 nothing was sent (zero outbound calls).",
    "consent_required": ("Consent required: rerun \"/visual send [TOKEN] "
                         "--consent\" to dispatch. Without --consent nothing "
                         "is sent."),
}


# --- WP-9806A: shared rate formatting (TUI side) ------------------------------
# A rate renders only for a real number: an explicit 0.0 is a valid price,
# while None/'' mean "unknown" and must never read as $0.
_RATE_SOURCES = ("explicit", "provider", "signed_catalog", "models_dev",
                 "builtin_estimate", "unknown", "flat_rate_quota")

# WP-91001B: device grant presets accepted by the host-side loopback admin
# (`/remote grant DEVICE PRESET` and the GUI preset picker). `view_only` is
# the default for every new pairing; the finer-grained Advanced toggles live
# on the host GUI, not here.
_REMOTE_GRANT_PRESETS = ("view_only", "pause_approve", "followup_approve")


def _split_tui_args(rest: str) -> list[str]:
    """Split TUI arguments without eating Windows path backslashes."""
    text = str(rest or "")
    if os.name != "nt":
        return shlex.split(text)
    tokens = shlex.split(text, posix=False)
    out: list[str] = []
    for tok in tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
            tok = tok[1:-1]
        out.append(tok)
    return out


def _rate_num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _fmt_rate(value) -> str:
    n = _rate_num(value)
    if n is None:
        return "\u2014"
    # Mirror billing._format_rate_number so GUI/TUI/CLI agree: 2 decimals at
    # or above $0.10, 4-significant decimals below with trailing zeros
    # stripped ($0.15, $0.60, $0.003, $0.0001; explicit zero stays $0).
    if n == 0.0:
        return "$0"
    if n >= 0.1:
        return f"${n:.2f}"
    text = f"{n:.4f}".rstrip("0").rstrip(".")
    return "$" + text


# WP-91000 Slice 1B: honest model-fit badge labels for TUI surfaces. A
# RAM-basis verdict must never render "Fits VRAM" — the basis decides the
# label, mirroring the CLI's `_honest_fit_label` (cmd_models.py). The
# localized `tui.fit.<cls>_<basis>` catalogue value wins in every language;
# the inline English defaults only cover a missing key, and the backend's
# own basis-specific `fit_label` (e.g. "Fits RAM" from annotate_model_record)
# is the last resort so a RAM budget never claims VRAM fit.
_FIT_LABEL_DEFAULTS = {
    "fits_vram": "Fits VRAM",
    "fits_ram": "Fits RAM",
    "tight_vram": "Tight in VRAM",
    "tight_ram": "Tight in RAM",
    "too_large_vram": "Too large for VRAM",
    "too_large_ram": "Too large for RAM",
}


def _honest_fit_label(fit, lang: str = "") -> str:
    """The honest fit badge text for one `model_fit_classification` payload.

    Empty when the verdict is unknown/not a mapping (a "Fit unknown" badge is
    noise in the transcript, so it renders nothing instead). The badge is
    localized first (`tui.fit.<classification>_<basis>`), so a RAM-basis
    verdict renders the translated RAM label in every language instead of the
    backend's English `fit_label`; the honest English default (and then the
    backend's basis-specific label like "Fits RAM" / "Tight (RAM)") only
    covers a missing catalogue key. A RAM budget never claims VRAM fit.
    """
    if not isinstance(fit, dict):
        return ""
    cls = str(fit.get("classification") or fit.get("fit_class") or "").lower()
    if cls not in ("fits", "tight", "too_large"):
        return ""
    basis = str(fit.get("fit_basis") or fit.get("basis") or "").lower()
    basis = "ram" if basis == "ram" else "vram"
    key = "tui.fit." + cls + "_" + basis
    default = _FIT_LABEL_DEFAULTS[cls + "_" + basis]
    try:
        got = i18n.t(key, lang=lang)
        if got != key:
            return got
    except Exception:
        pass
    label = str(fit.get("fit_label") or "")
    # Last resort when the key is missing: only a backend label that already
    # names the basis ("Fits RAM" / "Tight (RAM)" / "Too large for RAM") is
    # honest; the old default "Fits VRAM" / "Tight" / "Too large for VRAM"
    # would lie about a RAM verdict, so the English default wins instead.
    if label.startswith(("Fits RAM", "Tight (RAM)", "Tight in RAM",
                         "Too large for RAM")):
        return label
    return default


def _rates_summary_text(rates, local: bool, tr) -> str:
    """Compact `in / out /Mtok · cached $x` summary, or the explicit
    Unknown/unverified / `$0 local` placeholder (WP-9806A)."""
    local_txt = tr("settings.rates.local")
    unknown_txt = tr("settings.rates.unknown")
    if not isinstance(rates, dict):
        return local_txt if local else tr("settings.rates.unknown_rate")
    source = str(rates.get("rate_source") or "")
    mode = str(rates.get("billing_mode") or "")
    # A local GPU endpoint is free, never "unknown": the Slice 4A contract
    # resolves it as billing_mode="local_gpu" with rate_source="explicit" and
    # all-zero rates, which must still read "$0 local" (not "$0 / $0 /Mtok").
    # A flat-rate quota keeps its explicit zero shown as a real rate.
    if source == "local_gpu" or mode == "local_gpu":
        return local_txt
    explicit = source in ("explicit", "config", "flat_rate_quota")
    status_unknown = (rates.get("unknown") is True
                      or str(rates.get("price_status") or "").lower() == "unknown")
    unverified = ((status_unknown and not explicit)
                  or source == "unverified_host_estimate")
    inp = _rate_num(rates.get("input_per_mtok"))
    out = _rate_num(rates.get("output_per_mtok"))
    cached = _rate_num(rates.get("cached_per_mtok"))
    if unverified or (inp is None and out is None):
        if local and not unverified and inp is None and out is None:
            return local_txt
        return unknown_txt
    text = tr("settings.rates.pill.in_out", inp=_fmt_rate(inp),
              out=_fmt_rate(out))
    if cached is not None:
        text += " \u00b7 " + tr("settings.rates.pill.cached",
                               val=_fmt_rate(cached))
    return text


def _rates_verified(rates) -> bool:
    if rates.get("verified") is not None:
        return bool(rates["verified"])
    pstat = str(rates.get("price_status") or "").lower()
    if pstat:
        return pstat != "unknown"
    return False


def _rates_provenance_text(rates, tr) -> str:
    if not isinstance(rates, dict):
        return tr("settings.rates.unknown")
    source = str(rates.get("rate_source") or "")
    # Backend resolver aliases (WP-9806A Slice 4A): a config override is the
    # user's explicit rate; a local GPU endpoint is free, not unverified.
    if source == "config":
        source = "explicit"
    if source == "local_gpu":
        return tr("settings.rates.local")
    if source == "unverified_host_estimate":
        source = "unknown"
    src_key = ("settings.rates.src." + source if source in _RATE_SOURCES
               else "")
    src_label = tr(src_key) if src_key else (
        source or tr("settings.rates.src.unknown"))
    parts = [src_label]
    eff = str(rates.get("effective_date") or "").strip()
    parts.append(tr("settings.rates.effective", date=eff) if eff
                 else tr("settings.rates.effective_unknown"))
    verified = _rates_verified(rates)
    # Don't repeat "unverified" when the source label already says it.
    if verified or (source != "unknown"
                    and src_label != tr("settings.rates.unverified")):
        parts.append(tr("settings.rates.verified") if verified
                     else tr("settings.rates.unverified"))
    mode = str(rates.get("billing_mode") or "").strip()
    if mode:
        parts.append(tr("settings.rates.billing_mode", mode=mode))
    return " \u00b7 ".join(parts)


# WP-9806B: `/models catalog` adapter names, pinned to the real signed catalog
# core (Slice 5A) `pedacito.model_catalog` API. `preview`/`apply` split by
# source: `*_catalog_bundle` takes a local signed bundle text, the bare
# `*_catalog_update`/`check_catalog_update` forms fetch the configured URL.
_CATALOG_FN_CANDIDATES: dict[str, tuple[str, ...]] = {
    "status": ("catalog_status",),
    "check": ("check_catalog_update",),
    "preview": ("preview_catalog_bundle",),
    "preview_check": ("check_catalog_update",),
    "apply": ("apply_catalog_update",),
    "apply_bundle": ("apply_catalog_bundle",),
    "import": ("import_catalog_bundle",),
    "pin": ("pin_catalog_revision",),
    "rollback": ("rollback_catalog",),
}


def _resolve_catalog_fn(mod, names) -> object | None:
    """The first callable `pedacito.model_catalog` member named in `names`."""
    for name in names:
        fn = getattr(mod, name, None)
        if callable(fn):
            return fn
    return None


def _call_catalog_fn(fn, *args, **kwargs):
    """Call a catalog lifecycle function, tolerating either a `(cfg)`-only or a
    `(*args, cfg)`-style signature: the longest prefix of `args` that the
    signature accepts wins (inspect-verified, so a TypeError raised inside the
    callee is never mistaken for an arity mismatch)."""
    import inspect
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    for size in range(len(args), -1, -1):
        try:
            sig.bind(*args[:size], **kwargs)
        except TypeError:
            continue
        return fn(*args[:size], **kwargs)
    return fn(*args, **kwargs)


def _catalog_offline(cfg) -> bool:
    """True when PEDACITO_OFFLINE (or the auto-refresh opt-out) must keep the
    catalog from touching the network."""
    if str(os.environ.get("PEDACITO_OFFLINE") or "").strip().lower() in (
            "1", "true", "yes", "on"):
        return True
    try:
        from .. import model_catalog
        return not model_catalog.catalog_enabled(cfg)
    except Exception:
        return False


def _catalog_price_brief(brief) -> str:
    """Compact `in $x / out $y /Mtok` text for a pricing brief dict (falls
    back to a short stable dump for unexpected shapes)."""
    if isinstance(brief, dict):
        inp = brief.get("input")
        out = brief.get("output")
        if (_rate_num(inp) is not None and _rate_num(out) is not None):
            return (f"in {_fmt_rate(inp)} / out {_fmt_rate(out)} /Mtok")
        return json.dumps(brief, sort_keys=True, default=str)[:80]
    return str(brief)[:80]


def _catalog_diff_lines(res, tr) -> list[str]:
    """Human-readable diff lines for a preview/apply/import result: counts,
    changed model keys and per-model pricing moves (lists, not numbers, in the
    Slice 5A core)."""
    def count(key: str) -> int:
        val = res.get(key)
        if isinstance(val, list):
            return len(val)
        try:
            return int(res.get(key + "_count")
                       or (val if isinstance(val, (int, float)) else 0))
        except (TypeError, ValueError):
            return 0

    lines = [tr("diff_line", added=count("added"), changed=count("changed"),
                removed=count("removed"), aliases=count("aliases_retired"),
                pricing=count("pricing_changes"))]
    for key, label_key in (("added", "diff_label_added"),
                           ("changed", "diff_label_changed"),
                           ("removed", "diff_label_removed"),
                           ("aliases_retired", "diff_label_aliases")):
        items = res.get(key) or []
        if not isinstance(items, list) or not items:
            continue
        text = ", ".join(str(x) for x in items[:12])
        if len(items) > 12:
            text += ", \u2026"
        lines.append(tr("diff_items", label=tr(label_key), items=text))
    for change in res.get("pricing_changes") or []:
        if not isinstance(change, dict):
            continue
        lines.append(tr("pricing_change", key=str(change.get("key") or "?"),
                        old=_catalog_price_brief(change.get("old")),
                        new=_catalog_price_brief(change.get("new"))))
    return lines



HELP_TEXT = """\
Pedacito TUI commands
  /help                     this list and the keyboard shortcuts
  /keys                     detailed keybindings and mouse modes
  /update [run]             check PyPI for a newer Pedacito and offer the
                             upgrade (run skips the confirmation; editable
                             installs get git-pull instructions)
  /status  /telemetry       full telemetry table and per-call-site tokens
  /cost                     usage/cost evidence with the full status report
  /cost session|tree [ID]   read-only session or task-tree usage drill-down
  /cutover [status|refresh] owner-only cutover status (zero inference)
  /cutover preview|save|edit JSON|@FILE
                            preview consequences; confirm/cancel the draft
  /cutover disable|resume   disable or resume with revision checks
  /new DIR PROMPT           scaffold a brand-new project in DIR and switch
                            this session into it before the build starts
                            (Complex scaffolding auto-detected from PROMPT)
  /auto GOAL                plan GOAL, then run every task with live updates
                            (single-pass edits get a Task-mode suggestion
                            first; Enter/y accepts, n keeps Auto)
  /auto! GOAL               force the multi-step Auto loop (skip the
                            Task-mode suggestion)
  /goal <condition>         continuous /goal loop: iterate until the condition
                            holds, with deterministic gates and a bounded budget
  /plan [GOAL|execute]      review a diffable plan, or execute the reviewed plan
  /plan clear               archive and remove the active plan (U-05)
  /ask QUESTION             Q&A about the code; /undo reverses approved edits
  /chat-mode [MODE]         composer mode: auto-route (default; Build/Edit),
                            ask (Plan/Ask: strictly read-only), task, auto or
                            plan; Power Options unchanged; status-bar pill
  /how QUESTION             ephemeral help overlay (CLI/GUI/settings); /how
                            reopens, /how clear; never enters the transcript
  /consolidate /compact     compact the live context and save a handoff
  /profile [NAME]           list profiles, or switch to NAME
  /profiles                 list all configured profiles
  /profile show|run|reset   hardware snapshot + last probe + active auto-tune;
                            run forces a probe, reset drops cached measurements
  /profile lora_adapter [ID|none]
                            show, attach or clear the LoRA adapter on the
                            active profile (auto-discovered server adapters
                            and local .gguf files; swapping invalidates
                            calibration)
  /model ID                 switch to a model id directly
  /models                   list the active model and configured profiles
  /models catalog [status|check|preview|apply|pin REV|import FILE|rollback]
                            signed out-of-band model catalog lifecycle
  /control [attach ID|local|status]  inspect session controls and pending commands
  /control steer TEXT | queue-next TEXT | pause | resume | cancel
  /control branch NAME CHECKPOINT | compare A B | retry STRATEGY
  /hunks                    list staged review and Git hunk IDs and bases
  /revise-hunk ID BASE REPLACEMENT  request a revision at the next step
  /inbox                    unified project inbox: blocked work, approvals,
                            agents, sessions, worktrees, notes, spend, results
  /inbox detail ID          lazy detail for one inbox card (loads on demand)
  /inbox locate REQ         locate a failed requirement from this client
  /inbox revise REVIEW REQ REL HUNK [REPLACEMENT]
                            revise exactly one hunk; server truth re-read after
  /inbox resume [SESSION]   resume blocked work
  /inbox supervision        supervision mode (observe default) + observe log;
                            proposed triggers logged with zero side effects
  /inbox promote TRIGGER    explicitly promote one logged trigger to active
  /inbox compare preview PROMPT [--attempts N]
                            combined maximum spend shown BEFORE dispatch
  /inbox compare confirm    dispatch isolated attempts (needs the preview)
  /inbox compare select|integrate ATTEMPT_ID
                            pick a winner or request a separately verified
                            integration (history/edits/budget preserved)
  /remote                   paired-device grant status: preset, capabilities,
                            grant id, expiry, active/revoked per device
  /remote revoke DEVICE_ID | --all
                            revoke one paired device (or every active one)
  /remote grant DEVICE PRESET
                            apply a scoped grant preset to a device
                            (view_only, pause_approve, followup_approve)
  /control update-criteria TEXT
  /auto-delegate [on|off]   specialist auto-delegation on/off
                            (/auto-route is the compatibility alias)
  /hybrid [off | PROVIDER MODEL]
                            split-stage routing: an architect model plans
                            (Stage 1), the active editor implements (Stage 2);
                            off disables it for this session
  /arena A:B PROMPT         run PROMPT on two contestants (profile names or
                            provider:model) in isolated sandboxes, compare
  /arena apply a|b          adopt a winner's changes (checkpointed, undoable)
  /think [LEVEL]            thinking level: default, off, on, low, medium,
                            high, or xhigh (no argument shows model support)
  /effort [LEVEL]           compatibility alias for /think (default, off,
                            minimal, low, medium, high, max)
  /mode [MODE]              execution loop: two_phase, interleaved, auto,
                            direct, micro_step or deep_refactor
                            (alias /exec-mode; no argument shows the active
                            and the resolved loop)
  /loop [MODE]              show the active loop and why it was picked, or
                            set an explicit override for this session:
                            auto, two_phase, interleaved, direct,
                            micro_step or deep_refactor (alias /bucle)
  /servers                  live VRAM/RAM and each local server's status
  /servers pin|unpin SERVER [MODEL]
                            pin/unpin a loaded Lemonade model; LRU eviction
                            skips pinned models (other servers: no-op)
  /unload [SERVER]          unload models on SERVER, or every idle local server
  /creative [on|off|auto]   design mode: on=every task, auto=detect design tasks,
                            off=surgical edits (warmer sampling + whole-file CSS/HTML)
  /critic [on|off|status|PROFILE]
                            opt-in read-only critic pass before finishing;
                            PROFILE names the reviewer profile (empty = the
                            active profile); persisted to the user config
  /issue [list|start REF [--offline] [--brief PATH]|show ID|resume ID|
        approve ID REVISION HEAD_SHA --authorize|deny ID|interrupt ID]
                            revision-bound issue-to-PR workflow tasks:
                            stage/CI status, hunk review, draft PR; approval
                            is a remote mutation and needs explicit
                            --authorize (stale revisions are refused)
  /theme [NAME]             list color themes, or switch to NAME and save it
  /theme high-contrast [on|off]  WCAG AAA contrast for any theme (GUI + TUI)
                            (shared with the GUI Theme Manager)
  /lang [en|es]             switch interface language (F3 toggles EN/ES)
  /preset [read-only|standard|full-dev]
                            show or apply the capability preset (alias
                            /presets; also standard-coding, full-dev-browser)
  /persona [ID|list|default]
                            switch Persona Pack (alias: /picard [on|off])
  /image PROMPT [--out FILE] [--size WxH]
                            generate an image with the configured image profile
  /voice [status|WAV]       report the local voice backend (bare /voice too)
                            or transcribe a local WAV file with an available
                            offline backend; /voice help shows usage
  /attach [PATH|list|clear] attach an image (PNG/JPEG/WebP/GIF, <=10 MB, max 4)
                            to the next task, list staged images, or clear them
                            (also auto-detects @path/to/image.png in prompts)
  /apply [on|off]           write edits to disk, or preview them
  /verify [on|off|status]   post-edit verification: on detects the project's
                            test command, off clears it, status shows the
                            gates, repair rounds and ratchet
  /skills [list|show NAME|draft TEXT]
  /skills override NAME [clear]
                            tier status per skill; override forces a gated
                            skill active for this session only (alias
                            /habilidades; never touches config or profiles)
  /skill-doctor             audit skill token cost, triggers and usage
  /skill NAME               load a skill's full checklist into the next
                            task through the pinned-context block; /pin
                            remove skill:NAME or /pin clear unpins it
  /memory [list|add FACT|forget TEXT]
  /procs [list|logs NAME|follow NAME|stop NAME]
                            manage background tasks (follow = bounded live tail)
  /agents [list|inspect ID|cancel ID|all|retry ID|followup ID MSG]
                            inspect, cancel, retry or continue child subagents
  /campaign [ID|list]       live campaign DAG: status, leases, spend and time burn
  /campaign plan GOAL       plan a campaign (unapproved); approve it before running
  /campaign approve|pause|resume ID
  /campaign run ID           run the campaign's pending packages (real agent)
  /campaign steer ID WP NOTE
  /campaign reassign ID WP PROFILE
  /campaign gate ID WP approve|reject [REASON]
  /campaign restore ID WP   roll WP back to its pre-run checkpoint
  /campaign takeover ID WP  pause and hand WP to you (Task/Diff), then resume
  /pin [list|add REF|remove REF|clear]
                            explicit context pins for this session; REF is
                            a file path or indexed symbol (Class.method)
  /rules [list|set TEXT|clear]
                            show or edit persistent .pedacito/rules.md
  /rules promote-sensor RULE [--kind pytest|ruff|typecheck] [--dry-run]
                            promote one mechanical rule to a deterministic,
                            fail-closed sensor that runs outside the model
  /recipes [list|show ID|verify ID|retire ID REASON]
                            project recipes (rationale memory): the problem,
                            fix and verification rationale behind each stored
                            repair; stale/retired ones are shown quietly
  /recipes promote problem=... fix=... verification=... [model_tier=...|
        model_version=...|prerequisites=a,b|scope=a,b|source_sha=...|
        rollback_ref=...|target_files=a,b]
                            promote a verified fix into the recipe memory
  /import --dry-run PATH | --apply PATH | --rollback [ID]
                            import Claude/Cursor/MCP settings with a mandatory
                            dry-run preview; refused secrets (masked) and
                            execution grants are never imported; apply asks
                            first and prints the rollback id
  /security [ack|gitignore|scan|lan|diff|export|remediate|review]
                            scan secrets, diff baselines, preview remediation
  /security ack             acknowledge every current secret finding
  /security gitignore       add .env patterns to .gitignore
  /security scan [--local] [--targets T --cidr C] [--confirm-scope]
                            [--offline] [--json]
                            defensive Security Mode scan of loopback / RFC1918
                            / Tailscale targets only; non-loopback targets
                            need an explicit --confirm-scope
  /security lan [--targets T] [--confirm-scope] [--offline|--no-offline]
                            [--json]
                            authorized LAN scan; public or unconfirmed scope
                            is refused outright
  /security diff [--baseline PATH] [--json]
                            diff the current surface against the saved
                            baseline (new hosts / ports, changed certs)
  /security export [--out PATH] [--consent] [--redacted]
                            redacted export; preview-only without --consent
                            (nothing written or sent)
  /security remediate [--preview] [--consent]
                            show the remediation plan; nothing is applied
                            without an explicit --consent
  /security review [--consent]
                            redacted hosted-review preview; without --consent
                            nothing is sent (0 network calls)
  /extensions [list]        installed extensions: name, version and state
  /extensions install PATH|NAME [--trust]
                            install from a local path or bundled name
  /extensions enable|disable|rollback|remove NAME
                            lifecycle actions (remove unwinds registrations)
  /extensions test PATH     offline extension test harness (no network)
  /integrations [list]      detected editors, local MCP servers and the
  /ide                      optional Node/TypeScript runtime status with
                            plain-language guidance (opt-in only)
  /integrations enable KIND ID
                            one-click opt-in: KIND is editor|mcp|runtime
  /autopsy [RUN_ID]         offline typed-event diagnosis (0 model calls)
  /debug-report [json|recheck]  redacted local bug report
  /bench intelligence       Ability/Speed/Cost scorecard for the curated task
                            suite (offline summary; a live run needs --run and,
                            for hosted profiles, --allow-hosted --max-cost)
  /bench cost [fixture]     Real-world vs. advertised cost benchmark summary
                            (deterministic loopback fixture; never calls hosted
                            networks; --format json prints the raw report)
  /diff                     git status and working-tree diff
  /diff pane|live|off       live fullscreen diff pane (width >= 100)
  /btw QUESTION             ephemeral side question; /btw reopens, /btw clear
  /git [status|stage PATH|unstage PATH|commit [MSG] [--signoff] [--sign gpg|ssh]|branch NAME]
                            guided local git: stage, scan for secrets and
                            commit (never pushes), or create a branch
  /checkpoints [N|--all]    last 10 checkpoints (N for more, --all for every one)
  /export [html|md|json] [FILE]
                            export the last session log, secrets masked
                            (default file: session-<name>.<ext> in the project)
  /trajectories export [PATH]
                            export sanitized Pedacito-format JSONL trajectories
                            (redacted; secrets and private paths never leak)
  /enterprise [azure|bedrock|vertex]
                            advanced enterprise providers (Azure OpenAI, AWS
                            Bedrock, Google Vertex AI; never in the default
                            pickers) and managed spend ceilings; set KEY VALUE
                            or clear KEY configures (credentials via /auth)
  /tools [TASK]             show which tools the model is offered for a task,
                            the reason each is on or off, and its permission
  /undo                     restore the state before the last run (or the
                            newest .pedacito/backups snapshot on old projects)
  /checkout ID              restore the whole workspace from a checkpoint
                            (a unique id prefix works)
  /checkout baseline        restore the PRISTINE workspace baseline (undo
                            every run, not just the last one)
  /tree [ID]                render the branching session tree (SessionStore)
  /sessions                 grouped session browser: type to filter, Tab/g
                            cycles folder/tag/status, Enter opens, p pin,
                            a archive, Esc closes
  /context [list|import ID] list session pins, or pin a closed session's
                            bounded distilled summary as session:ID
  /queue [list|add TEXT|edit N TEXT|cancel N|clear]
                            prompts parked while a task runs, run in order
  /worktree list|diff NAME|merge NAME|cherry-pick NAME|delete NAME|prune
                            preview or merge/cherry-pick a worktree branch,
                            delete one safely, or prune orphaned worktrees
                            (flags: merge/cherry-pick --delete-after,
                            delete --force, prune [--dry-run] [--force])
  /branch [NAME]            list session branches, or switch to NAME
                            (alias /switch NAME); /fork also switches
  /fork BRANCH [TURN]       fork a new session branch and switch to it
                            (optionally with a worktree when
                            session_worktree_per_branch is on)
  /clone [TURN]             copy a session's lineage up to TURN into a new id
  /rewind TURN              restore the workspace + transcript to TURN
                            (lockstep with its checkpoint)
  /resume [ID]              load a stored session into the transcript and
                            continue from its distilled summary
  /copy [code]              copy the last assistant reply (or its last code
                            block) to the clipboard (OSC 52 + OS fallback)
  /auth [list|delete ID]    manage named credential slots via the OS keyring
                            (secrets are never printed)
  /ignore [list|add PATTERN|remove PATTERN|include PATH]
                            manage .pedacitoignore and reindex the scope
  /bell [on|off]            terminal attention bell on long-run finish and
                            permission prompts (on by default)
  /run [CMD]                run the detected entrypoint or CMD, show output
  /fix                      send the last /run crash traceback into a repair
                            task
  /reload                   refresh installed package metadata and themes
  /create-skill NAME [--kind skill|command|hook|codemod] [--scope project|user]
                            write, audit, evaluate and safely reload an artifact
  /NAME [ARGS...]           run a trusted package command template as a task
  /reset                    wipe .pedacito state (keeps memory and config)
  /sidebar                  toggle the activity / plan pane
  /scroll up|down|top|bottom|N
                            scroll the transcript (also works in --headless)
  /expand [N|all]           expand collapsible tool-call card N (or all)
  /collapse [N|all]         collapse tool-call card N (or all)
  /mouse [on|off]           SGR mouse wheel capture (F2); off keeps native
                            text selection and OS copy/paste
  /a11y [on|off|status]     screen-reader mode: linear [STATUS] [TOOL] [DIFF]
                            [PERMISSION] lines, no full-screen frame
  /map                      compact project map: indexed files and top symbols
  /files                    indexed files, with skipped and hidden counts
  /clear                    clear the transcript pane
  /quit  /exit              leave and restore the terminal

Enter: send | PgUp/PgDn/Wheel: scroll | Up/Down: history | Tab: complete
F2: mouse mode | F3: [EN|es] | Shift+Tab: Plan/Code | Esc/End: live bottom | Ctrl+C: cancel | /help | /quit
Plain text is auto-routed (Ask/Task/Auto/Plan) unless /chat-mode pins a mode.
Web: https://www.pedacito.dev · Contact: contact@pedacito.dev"""

KEYS_TEXT = """\
Pedacito TUI keybindings
  Enter                 send the task or slash command
  Shift+Enter / Alt+Enter / \\+Enter
                        insert a newline (Ctrl+J also inserts a newline)
  Bracketed paste       paste multi-line text into the draft without sending
  PgUp / PgDn           transcript half a page up / down
  Shift+Up / Shift+Down transcript 3 lines up / down
  Ctrl+U / Ctrl+D       half-page scroll when the prompt is empty
  Alt+PgUp / Alt+PgDn   scroll the Activity / Plan sidebar
  Mouse wheel           transcript 3 lines, or the sidebar under pointer
  Up / Down             move across draft lines, or command history / scroll
  Left / Right          move the prompt cursor
  Home / End            start / end of the current line (End returns to live)
  Esc                   jump to the live bottom
  Backspace / Delete    edit the prompt; Ctrl+W deletes a word
  Ctrl+K                fuzzy session switcher
  Ctrl+P / Ctrl+L       cycle to next / previous configured profile (at idle)
  Ctrl+O                toggle expand/collapse on the latest tool-call card
  @                     open interactive fuzzy picker for files, symbols, images
  Tab                   complete slash commands, profiles, or @ fuzzy match
  F2                    toggle SGR mouse mode (native selection default)
  F3                    toggle interface language (EN <-> ES)
  Shift+Tab             toggle Plan Mode and the previous permission mode
  Ctrl+C                cancel the running task
  /quit or /exit        leave and restore the terminal"""

KEYS_TEXT_ES = """\
Atajos de teclado de Pedacito TUI
  Enter                 enviar la tarea o comando con barra
  Shift+Enter / Alt+Enter / \\+Enter
                        insertar nueva línea (Ctrl+J también inserta salto)
  Pegado delimitado     pegar texto multilínea en el borrador sin enviar
  PgUp / PgDn           desplazar transcripción media página arriba / abajo
  Shift+Up / Shift+Down desplazar transcripción 3 líneas arriba / abajo
  Ctrl+U / Ctrl+D       desplazamiento de media página con el prompt vacío
  Alt+PgUp / Alt+PgDn   desplazar el panel lateral de Actividad / Plan
  Rueda del ratón       transcripción 3 líneas, o el panel bajo el puntero
  Up / Down             mover entre líneas del borrador, historial o desplazar
  Left / Right          mover el cursor en el prompt
  Home / End            inicio / final de la línea actual (End vuelve en vivo)
  Esc                   ir al final en vivo
  Backspace / Delete    editar el prompt; Ctrl+W borra una palabra
  Ctrl+K                selector difuso de sesiones
  Ctrl+P / Ctrl+L       cambiar al perfil siguiente / anterior (en reposo)
  Ctrl+O                alternar expandir/contraer la última tarjeta de herramienta
  @                     abrir selector difuso de archivos, símbolos e imágenes
  Tab                   completar comandos con barra, perfiles o selección @
  F2                    alternar modo ratón SGR (selección nativa por defecto)
  F3                    alternar idioma de la interfaz (EN <-> ES)
  Shift+Tab             alternar Modo Plan y el modo de permisos anterior
  Ctrl+C                cancelar la tarea en ejecución
  /quit o /exit         salir y restaurar la terminal"""

HELP_TEXT_ES = """\
Comandos de Pedacito TUI
  /help                     esta lista y los atajos de teclado
  /keys                     atajos de teclado y modos de ratón detallados
  /update [run]             buscar actualizaciones en PyPI y actualizar
  /status  /telemetry       tabla de telemetría y tokens por etapa
  /cost                     evidencia de uso/coste con el estado completo
  /cost session|tree [ID]   detalle de uso de sesión o árbol (solo lectura)
  /cutover [status|refresh] estado de cutover solo para el propietario (sin inferencia)
  /cutover preview|save|edit JSON|@ARCHIVO
                            vista previa; confirm/cancel borrador
  /cutover disable|resume   desactivar o reanudar con control de revisión
  /new DIR PROMPT           crear un proyecto nuevo en DIR y cambiar a él
  /auto OBJETIVO            planificar OBJETIVO y ejecutar cada tarea en vivo
  /auto! OBJETIVO           forzar el ciclo multi-paso Auto sin sugerencia
  /goal <condición>         ciclo continuo /goal: iterar hasta que la condición
                            se cumpla, con puertas deterministas y presupuesto
  /plan [OBJETIVO|execute]  revisar el diff del plan o ejecutar el plan revisado
  /plan clear               archivar y eliminar el plan activo (U-05)
  /control [attach ID|local|status]  supervisar la sesión y ver sus controles
  /hunks                    listar cambios preparados, sus ID y bases
  /revise-hunk ID BASE TEXTO  solicitar una revisión en el siguiente paso
  /inbox                    bandeja unificada del proyecto: trabajo bloqueado,
                            aprobaciones, agentes, sesiones, worktrees, notas,
                            gasto y resultados (detalle bajo demanda)
  /inbox supervision        modo de supervisión (observe por defecto) y registro
                            de disparadores propuestos, sin efectos secundarios
  /inbox promote TRIGGER    promover explícitamente un disparador registrado
  /inbox compare preview PROMPT [--attempts N]
                            gasto máximo combinado mostrado ANTES de lanzar
  /inbox compare confirm    lanzar intentos aislados (requiere la vista previa)
  /inbox compare select|integrate ATTEMPT_ID
                            elegir ganador o solicitar integración verificada
  /ask PREGUNTA             preguntas sobre el código; /undo revierte los
                            cambios aprobados
  /chat-mode [MODO]         modo del compositor: auto-route (por defecto;
                            Build/Edit), ask (Plan/Ask: estrictamente de solo
                            lectura), task, auto o plan; las Opciones
                            avanzadas no cambian; píldora de la barra
  Dos intenciones primarias: el texto normal usa Build/Edit y /chat-mode
  ask es el Plan/Ask de solo lectura.
  /how PREGUNTA             superposición de ayuda efímera (CLI/GUI/ajustes);
                            /how reabre, /how clear; nunca entra en la transcripción
  /consolidate /compact     compactar el contexto y guardar un traspaso
  /profile [NOMBRE]         listar perfiles o cambiar a NOMBRE
  /profiles                 listar todos los perfiles configurados
  /profile show|run|reset   hardware + última sonda + auto-ajuste activo
  /profile lora_adapter [ID|none]
                            muestra, asigna o quita el adaptador LoRA del
                            perfil activo (adaptadores de servidor y archivos
                            .gguf locales; cambiarlo invalida la calibración)
  /model ID                 cambiar directamente a un id de modelo
  /models                   listar el modelo activo y los perfiles configurados
  /models catalog [status|check|preview|apply|pin REV|import ARCHIVO|rollback]
                            ciclo de vida del catálogo de modelos firmado
  /auto-delegate [on|off]   activar o desactivar la delegación a especialistas
                            (/auto-route es el alias de compatibilidad)
  /hybrid [off | PROV MOD]  ruteo híbrido: arquitecto planifica, editor edita
  /arena A:B PROMPT         comparar dos modelos en entornos aislados
  /arena apply a|b          aplicar los cambios del modelo ganador
  /think [NIVEL]            nivel de pensamiento: default, off, on, low, medium,
                            high o xhigh (sin argumento muestra soporte del modelo)
  /effort [NIVEL]           alias compatible de /think (default, off, minimal,
                            low, medium, high, max)
  /mode [MODO]              bucle de ejecución: two_phase, interleaved, auto,
                            direct, micro_step o deep_refactor
                            (alias /exec-mode; sin argumento muestra el bucle
                            activo y el resuelto)
  /loop [MODO]              muestra el bucle activo y por qué se eligió, o fija
                            una anulación explícita para esta sesión: auto,
                            two_phase, interleaved, direct, micro_step o
                            deep_refactor (alias /bucle)
  /servers                  VRAM/RAM en vivo y estado de servidores locales
  /servers pin|unpin SERVER [MODELO]
                            fijar/liberar un modelo Lemonade cargado; la
                            expulsión LRU omite modelos fijados (otros servidores: sin efecto)
  /unload [SERVIDOR]        descargar modelos del servidor local
  /creative [on|off|auto]   modo diseño/creativo para cambios de interfaz
  /critic [on|off|status|PERFIL]
                             pase de crítico de solo lectura opcional antes de
                             terminar; PERFIL nombra el perfil revisor (vacío =
                             el perfil activo); se guarda en la config de usuario
  /issue [list|start REF [--offline] [--brief RUTA]|show ID|resume ID|
        approve ID REVISIÓN HEAD_SHA --authorize|deny ID|interrupt ID]
                             tareas issue-to-PR ligadas a una revisión: estado
                             de etapas/CI, revisión de hunks, borrador de PR;
                             la aprobación muta en remoto y exige --authorize
                             explícito (las revisiones obsoletas se rechazan)
  /theme [NOMBRE]           listar temas de color o cambiar a NOMBRE
  /theme high-contrast [on|off]  contraste WCAG AAA para cualquier tema (GUI + TUI)
  /lang [en|es]             cambiar idioma de la interfaz (F3 alterna EN/ES)
  /preset [read-only|standard|full-dev]
                            mostrar o aplicar el preset de capacidades (alias
                            /presets, /preajuste; standard-coding, full-dev-browser)
  /persona [ID|list|default]
                            cambiar paquete de persona (alias: /picard [on|off] — 'Hágalo así.')
  /image PROMPT [--out ARCHIVO] [--size WxH]
                            generar una imagen con el perfil de imagen configurado
  /voice [status|WAV]       informa del backend de voz local (también /voice solo)
                            o transcribe un WAV local con un backend offline;
                            /voice help muestra el uso
  /attach [RUTA|list|clear] adjuntar una imagen (PNG/JPEG/WebP/GIF, <=10 MB, máx 4)
                            a la próxima tarea, listar adjuntas o limpiarlas
                            (también detecta @ruta/imagen.png en el prompt)
  /apply [on|off]           escribir cambios en disco o solo previsualizar
  /verify [on|off|status]   verificación posterior a la edición
  /skills [list|show|draft] listar, inspeccionar o redactar habilidades
  /skills override NOMBRE [clear]
                            estado de nivel por habilidad; override activa una
                            habilidad bloqueada solo en esta sesión
                            (alias: /habilidades; no toca config ni perfiles)
  /skill-doctor             auditar coste, activaciones y uso de habilidades
  /skill NOMBRE             cargar la lista de verificación de una habilidad
  /memory [list|add|forget] consultar o actualizar la memoria del proyecto
  /procs [list|logs|follow|stop]  administrar procesos en segundo plano
                            (follow = ver la salida en vivo)
  /agents [list|inspect ID|cancel ID|all|retry ID|followup ID MSG]
                            inspeccionar, cancelar, reintentar o continuar subagentes
  /campaign [ID|list]       DAG de la campaña: estado, leases, gasto y tiempo
  /campaign plan OBJETIVO   planificar una campaña (sin aprobar); apruébala antes
  /campaign approve|pause|resume ID
  /campaign run ID           ejecuta los paquetes pendientes (agente real)
  /campaign steer ID WP NOTA
  /campaign reassign ID WP PERFIL
  /campaign gate ID WP approve|reject [MOTIVO]
  /campaign restore ID WP   volver el WP a su punto de control previo
  /campaign takeover ID WP  pausar y tomar el WP (Task/Diff), luego reanudar
  /pin [list|add|remove|clear] fijar archivos o símbolos al contexto
  /rules [list|set|clear]   ver o editar .pedacito/rules.md
  /rules promote-sensor REGLA [--kind pytest|ruff|typecheck] [--dry-run]
                            promueve una regla mecánica a un sensor
                            determinista a prueba de fallos (fuera del modelo)
  /recipes [list|show ID|verify ID|retire ID MOTIVO]
                            recetas del proyecto (memoria de razonamiento):
                            problema, arreglo y justificación de verificación;
                            las obsoletas/retiradas se muestran sin avisos
  /recipes promote problem=... fix=... verification=... [model_tier=...|
        scope=a,b|source_sha=...|rollback_ref=...]
                            promueve un arreglo verificado a la memoria
  /import --dry-run RUTA | --apply RUTA | --rollback [ID]
                            importa ajustes de Claude/Cursor/MCP con vista
                            previa obligatoria; los secretos rechazados
                            (enmascarados) y los permisos de ejecución nunca
                            se importan; apply pide confirmación antes
  /security [ack|gitignore|scan|lan|diff|export|remediate|review]
                            escanear secretos, diferencias de línea base,
                            vista previa de remediación
  /security scan [--targets T --cidr C] [--confirm-scope] [--json]
                            escaneo defensivo solo local (bucle/RFC1918/
                            Tailscale); objetivos no-loopback exigen
                            --confirm-scope
  /security lan [--targets T] [--confirm-scope] [--offline|--no-offline]
                            [--json]
                            escaneo LAN autorizado; el alcance público o sin
                            confirmación se rechaza sin excepciones
  /security diff [--baseline RUTA] [--json]
                            diferencia el estado actual contra la línea base
                            guardada (hosts/puertos nuevos, certificados)
  /security export [--out RUTA] [--consent] [--redacted]
                            exportación redactada; sin --consent es solo
                            vista previa (nada se escribe ni envía)
  /security remediate [--preview] [--consent]
                            muestra el plan de remediación; nada se aplica
                            sin un --consent explícito
  /security review [--consent]
                            vista previa redactada de revisión alojada; sin
                            --consent nada se envía (0 llamadas de red)
  /extensions [list]        extensiones instaladas: nombre, versión y estado
  /extensions install RUTA|NOMBRE [--trust]
                            instalar desde una ruta local o nombre incluido
  /extensions enable|disable|rollback|remove NOMBRE
                            acciones de ciclo de vida (remove deshace los
                            registros de forma determinista)
  /extensions test RUTA     banco de pruebas offline de extensiones (sin red)
  /integrations [list]      editores, servidores MCP locales y estado del
  /ide                      runtime opcional Node/TypeScript con guía en tu
                            idioma (solo activación explícita)
  /integrations enable TIPO ID
                            activación opt-in: TIPO es editor|mcp|runtime
  /autopsy [RUN_ID]         diagnóstico offline por eventos tipados
  /debug-report [json|recheck]  informe local redactado de errores
  /bench intelligence       tarjeta de capacidad/velocidad/coste de la suite de
                            tareas (resumen sin conexión; una ejecución real
                            necesita --run y, para perfiles alojados,
                            --allow-hosted --max-cost)
  /bench cost [fixture]     resumen del benchmark de coste real frente al
                            anunciado (fixture determinista de bucle local; nunca
                            llama a redes alojadas; --format json muestra el
                            informe sin procesar)
  /diff                     estado de git y diff del árbol de trabajo
  /diff pane|live|off       panel de diff en vivo a pantalla completa (ancho >= 100)
  /btw PREGUNTA             pregunta lateral efímera; /btw reabre, /btw clear
  /git [status|stage RUTA|unstage RUTA|commit [MSG] [--signoff] [--sign gpg|ssh]|branch NOMBRE]
                            git local guiado: preparar, escanear secretos y
                            confirmar (nunca hace push) o crear una rama
  /checkpoints [N|--all]    últimos 10 checkpoints (N para más, --all para todos)
  /export [html|md|json] [FILE]
                            exporta el último registro de sesión, con secretos
                            enmascarados (archivo por defecto: session-<nombre>.<ext>)
  /trajectories export [RUTA]
                            exporta trayectorias JSONL en formato Pedacito
                            sanitizadas (redactadas; secretos y rutas privadas
                            nunca se filtran)
  /enterprise [azure|bedrock|vertex]
                            proveedores empresariales avanzados (Azure OpenAI,
                            AWS Bedrock, Google Vertex AI; nunca en los
                            selectores por defecto) y techos de gasto
                            gestionados; set KEY VALUE o clear KEY configura
                            (credenciales vía /auth)
  /tools [TAREA]            muestra qué herramientas se ofrecen al modelo para una tarea,
                            el motivo de cada una (activa o no) y su permiso
  /undo                     restaurar el estado anterior a la última ejecución
  /checkout ID              restaurar el espacio de trabajo desde un checkpoint
  /checkout baseline        restaurar la línea base original (deshace todas
                            las ejecuciones, no solo la última)
  /tree [ID]                mostrar el árbol de sesiones con ramas (SessionStore)
  /sessions                 navegador agrupado de sesiones: escribe para filtrar,
                            Tab/g alterna carpeta/etiqueta/estado, Enter abre,
                            p fija, a archiva, Esc cierra
  /context [list|import ID] listar pines o importar el resumen destilado
                            de una sesión cerrada como session:ID
  /queue [list|add|edit|cancel|clear]
                            prompts en espera mientras corre una tarea, en orden
  /worktree list|diff|merge|cherry-pick|delete|prune NOMBRE
                            previsualizar o integrar la rama de un worktree,
                            borrar uno de forma segura o podar huérfanos
                            (flags: --delete-after en merge/cherry-pick,
                            --force en delete, --dry-run/--force en prune)
  /branch [NOMBRE]          listar ramas de sesión o cambiar a NOMBRE
                            (alias /switch NOMBRE); /fork también cambia
  /fork RAMA [TURNO]        bifurcar una nueva rama de sesión y cambiar a ella
                            (con worktree si session_worktree_per_branch
                            está activo)
  /clone [TURNO]            copiar el linaje de una sesión hasta TURNO en un id nuevo
  /rewind TURNO             restaurar el espacio de trabajo y la transcripción
                            hasta TURNO (en sincronía con su checkpoint)
  /resume [ID]              cargar una sesión guardada en la transcripción y
                            continuar desde su resumen destilado
  /copy [code]              copiar la última respuesta del asistente (o su
                            último bloque de código) al portapapeles (OSC 52 + SO)
  /auth [list|delete ID]    administrar credenciales con nombre vía llavero del
                            SO (nunca se muestran los secretos)
  /ignore [list|add PATRÓN|remove PATRÓN|include RUTA]
                            administrar .pedacitoignore y reindexar el alcance
  /bell [on|off]            campana de atención del terminal al finalizar una
                            ejecución larga y en permisos (activada por defecto)
  /run [CMD]                ejecutar el punto de entrada detectado o CMD
  /fix                      enviar el último error de /run para repararlo
  /reload                   actualizar metadatos de paquetes y temas instalados
  /create-skill NOMBRE [--kind skill|command|hook|codemod] [--scope project|user]
                            escribir, auditar, evaluar y recargar un artefacto
  /NOMBRE [ARGS...]         ejecutar una plantilla de comando de paquete como tarea
  /reset                    limpiar el estado de .pedacito (conserva memoria)
  /sidebar                  mostrar u ocultar el panel de actividad / plan
  /scroll up|down|top|bottom|N  desplazar la transcripción
  /expand [N|all]           expandir tarjeta de herramienta N (o todas)
  /collapse [N|all]         contraer tarjeta de herramienta N (o todas)
  /mouse [on|off]           captura de rueda del ratón SGR (F2)
  /a11y [on|off|status]     modo lector de pantalla: líneas lineales [STATUS] [TOOL] [DIFF]
                            [PERMISSION], sin marco de pantalla completa
  /map                      mapa compacto del proyecto: archivos y símbolos principales
  /files                    archivos indexados, con conteos de omitidos y ocultos
  /clear                    limpiar el panel de transcripción
  /quit  /exit              salir y restaurar la terminal

Enter: enviar | PgUp/PgDn/Rueda: desplazar | Up/Down: historial | Tab: completar
F2: ratón | F3: [en|ES] | Shift+Tab: Plan/Código | Esc/End: final | Ctrl+C: cancelar | /help | /quit
El texto normal se enruta automáticamente (Ask/Task/Auto/Plan) salvo que /chat-mode fije un modo.
Web: https://www.pedacito.dev · Contact: contact@pedacito.dev"""


_ALIAS_HELP = "\n".join(f"  {alias} = {target}"
                        for alias, target in TUI_COMMAND_ALIASES.items())
HELP_TEXT += "\n\nSpanish aliases:\n" + _ALIAS_HELP
HELP_TEXT_ES += "\n\nAlias en español:\n" + _ALIAS_HELP


def _try_call_shapes(fn, *args, **kwargs):
    """Call `fn` tolerating several payload conventions ((root), (root,
    payload), (payload), **kwargs) so an evolving backend signature never
    crashes the TUI. Returns (True, value) on success, (False, error) when the
    call itself failed, and (None, None) when no shape matched."""
    import inspect
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        try:
            return (True, fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001 - reported verbatim
            return (False, exc)
    shapes = [(args, kwargs), (args[:1], kwargs), ((), kwargs),
              ((dict(kwargs),) if kwargs else ()), (args,)]
    for a, kw in shapes:
        try:
            sig.bind(*a, **kw)
        except TypeError:
            continue
        try:
            return (True, fn(*a, **kw))
        except Exception as exc:  # noqa: BLE001
            return (False, exc)
    return (None, None)


def _fmt_inbox_scalar(value, limit: int = 90) -> str:
    if isinstance(value, str):
        return value[:limit]
    if isinstance(value, (int, float, bool)) or value is None:
        return str(value)
    try:
        return json.dumps(value, sort_keys=True, default=str)[:limit]
    except Exception:
        return str(value)[:limit]


def _inbox_result_ok(val) -> bool:
    """True unless a dict-shaped backend result explicitly reports failure."""
    if isinstance(val, dict) and val.get("ok") is False:
        return False
    return True


def help_text(lang: str = "en") -> str:
    """Localized TUI /help text."""
    return HELP_TEXT_ES if i18n.normalize_lang(lang) == "es" else HELP_TEXT


def keys_text(lang: str = "en") -> str:
    """Localized TUI /keys text."""
    return KEYS_TEXT_ES if i18n.normalize_lang(lang) == "es" else KEYS_TEXT


DIFF_PANE_MAX_LINES = 4000
DIFF_PANE_MAX_BYTES = 1_000_000


def _diff_file_lines(path: Path) -> list[str]:
    try:
        data = path.read_bytes()[:DIFF_PANE_MAX_BYTES]
    except OSError:
        return []
    if b"\0" in data[:4096]:
        return [f"(binary file, {len(data)} bytes)"]
    return data.decode("utf-8", "replace").splitlines()


_CHECKPOINTS_PAGE = 10
_TREE_MARKDOWN_LIMIT = 10
_COMPLETED_PLAN_ITEM = re.compile(r"^\s*-\s*\[[xX]\]\s*(.+?)\s*$", re.MULTILINE)


def _plan_title_key(title) -> str:
    return " ".join(str(title or "").split()).casefold()


def _completed_plan_titles(markdown: str) -> set[str]:
    """Titles of the `- [x]` items in a plan file, normalized for matching."""
    return {_plan_title_key(m.group(1))
            for m in _COMPLETED_PLAN_ITEM.finditer(markdown or "")}


_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _last_fenced_code_block(text: str) -> str | None:
    """Extract the last CommonMark fenced code block from `text`, preserving
    its literal content/whitespace.

    Line-based scanner (replaces the old ``re.findall`` regex, W067):
    * a fence opens with >=3 backticks or tildes (up to 3 leading spaces);
      backtick info strings may not themselves contain a backtick;
    * it closes only on the SAME fence character with AT LEAST the opening
      length and no info string, so a 4-backtick block can contain literal
      3-backtick blocks and ~~~ fences work too;
    * an unclosed final fence runs to end of document, as in CommonMark.
    Returns the last block's content exactly (including its trailing newline
    when the closing fence was present), or None when there is no fence."""
    lines = str(text or "").splitlines(keepends=True)
    blocks: list[tuple[int, int]] = []
    i = 0
    n = len(lines)
    while i < n:
        raw = lines[i]
        line = raw.rstrip("\r\n")
        m = _FENCE_OPEN_RE.match(line)
        if not m:
            i += 1
            continue
        fence = m.group(1)
        info = m.group(2)
        marker = fence[0]
        if marker == "`" and "`" in info:
            i += 1
            continue
        close_re = re.compile(
            rf"^ {{0,3}}{re.escape(marker)}{{{len(fence)},}}[ \t]*$")
        start_content = i + 1
        j = start_content
        while j < n:
            cand = lines[j].rstrip("\r\n")
            if close_re.match(cand):
                blocks.append((start_content, j))
                i = j + 1
                break
            j += 1
        else:
            # Unclosed fence: CommonMark treats the rest of the document as
            # code content.
            blocks.append((start_content, n))
            i = n
    if not blocks:
        return None
    first, end = blocks[-1]
    return "".join(lines[first:end])


def _image_card_failure_details(card, meta=None) -> list[str]:
    """Full (never sliced) image-probe failure detail(s) for a saved card.

    Prefers ``card_meta``'s secret-redacted ``image_error`` and falls back to
    the card's ``notes`` list. Duplicate/near-duplicate strings are collapsed
    while distinct failure notes are all preserved."""
    if not isinstance(card, dict):
        return []
    if not isinstance(meta, dict):
        try:
            meta = modelcard.card_meta(card)
        except Exception:
            meta = {}
    if not isinstance(meta, dict):
        meta = {}
    found: list[str] = []

    def add(value) -> None:
        if value is None:
            return
        text = str(value)
        if not text.strip():
            return
        for existing in found:
            if text == existing or text in existing or existing in text:
                return
        found.append(text)

    for source in (meta, card):
        add(source.get("image_error"))
        measured = source.get("measured")
        if isinstance(measured, dict):
            add(measured.get("image_error"))
    notes = meta.get("notes")
    if not isinstance(notes, (list, tuple)):
        notes = card.get("notes")
    if isinstance(notes, (list, tuple)):
        for note in notes:
            add(note)
    return found


# --- WP-9906 5s async backgrounding: TUI surfacing (Slice 8B) ---------------
# Slice 8A owns the runner/processes backend. These helpers consume its
# result payloads DEFENSIVELY: every accepted field spelling below is
# optional, so a result dict from a build without the feature behaves exactly
# as before. Accepted shapes (first match wins):
#   backgrounded / auto_backgrounded          -> bool flag on the result
#   async_job / job / task                    -> dict {job_id|id|name, status, tail}
#   job_id / task_id / background_job / name  -> string handle
#   background_threshold_ms / threshold_ms    -> number (the 5s default)
#   tail / output_preview / log_tail          -> str (initial live-tail text)
_BG_JOB_KEYS = ("async_job", "job", "task", "background_job")
_BG_ID_KEYS = ("job_id", "task_id", "background_job_id")
_BG_TAIL_KEYS = ("tail", "output_preview", "log_tail", "log")
_BG_THRESHOLD_KEYS = ("background_threshold_ms", "threshold_ms",
                      "background_after_ms")


def _backgrounded_job(result) -> dict | None:
    """Extract the auto-backgrounded-task handle from a /run result dict.

    Returns a normalized ``{"job_id", "name", "status", "tail",
    "threshold_ms"}`` dict, or None when the result does not signal
    auto-backgrounding. Never raises: an unexpected payload shape degrades to
    "not backgrounded"."""
    if not isinstance(result, dict):
        return None
    flagged = any(bool(result.get(k)) for k in
                  ("backgrounded", "auto_backgrounded", "is_background"))
    job = next((result.get(k) for k in _BG_JOB_KEYS
                if isinstance(result.get(k), dict)), None)
    job_id = ""
    if isinstance(job, dict):
        job_id = next((str(job[k]) for k in
                       ("job_id", "task_id", "background_job_id", "id")
                       if job.get(k)), "") or job_id
    job_id = next((str(result[k]) for k in _BG_ID_KEYS
                   if result.get(k)), "") or job_id
    name = str((job or {}).get("name") or result.get("background_name")
               or result.get("proc_name") or "")
    if not flagged and not job_id and not job and not name:
        return None
    tail = next((str(result[k]) for k in _BG_TAIL_KEYS
                 if isinstance(result.get(k), str) and result.get(k)), "") \
        or str((job or {}).get("tail") or "")
    threshold_ms = 0.0
    for source in (result, job):
        if isinstance(source, dict):
            for key in _BG_THRESHOLD_KEYS:
                value = source.get(key)
                if isinstance(value, (int, float)) and value > 0:
                    threshold_ms = float(value)
                    break
            if threshold_ms:
                break
    status = str((job or {}).get("status") or result.get("status") or "")
    return {
        "job_id": job_id or name,
        "name": name or job_id,
        "status": status,
        "tail": tail,
        "threshold_ms": threshold_ms,
    }


def _follow_background_log(root, name: str, *, max_seconds: float = 30.0,
                           poll: float = 1.0, should_stop=None,
                           list_procs=None, logs=None) -> str:
    """Bounded live tail for an auto-backgrounded task (``/procs follow``).

    Polls the managed process log until the task exits, the caller's
    ``should_stop`` fires (Esc/Ctrl+C on the worker), or `max_seconds`
    elapses, then returns the accumulated tail. All backend access goes
    through :mod:`pedacito.processes` (read-only); injectable `list_procs` /
    `logs` keep the helper unit-testable without spawning anything."""
    if list_procs is None:
        def list_procs(root_arg):
            return processes.list_procs(root_arg)
    if logs is None:
        def logs(root_arg, name_arg, tail=4000):
            return processes.logs(root_arg, name_arg, tail=tail)
    waited = 0.0
    while waited < max_seconds:
        if should_stop is not None and should_stop():
            break
        try:
            procs = list_procs(root)
        except Exception:
            procs = []
        alive = any(str(p.get("name") or "") == name
                    and str(p.get("status") or "") == "running"
                    for p in procs)
        if not alive:
            break
        time.sleep(poll)
        waited += poll
    try:
        return str(logs(root, name) or "")
    except Exception as exc:
        return f"procs follow: {exc}"


class CommandsMixin:
    """Slash-command handlers and task runners."""

    _PROMPT_IMAGE_REF_RE = re.compile(
        r"(?<!\S)@([^\s,;:!?\"'()]+?\.(?:png|jpe?g|webp|gif))(?=$|[\s,;:!?\"'()])",
        re.IGNORECASE,
    )

    # --- help and misc toggles ---------------------------------------------
    def _expand_command(self, arg: str, *, expand: bool) -> None:
        raw = str(arg or "").strip()
        if not self.tool_cards:
            self._append(i18n.t("tui.expand.none", lang=self.lang), "system")
            return
        if raw and raw.lower() != "all":
            try:
                int(raw)
            except ValueError:
                cmd = "expand" if expand else "collapse"
                self._append(f"Usage: /{cmd} [N|all]", "error")
                return
        changed = self.toggle_tool_card(raw or None, expand=expand)
        if not changed:
            self._append(f"No tool-call card matching '{raw}'.", "error")
            return
        state = "expanded" if expand else "collapsed"
        ids = ", ".join(f"[{c['id']}]" for c in changed)
        self._append(f"Tool card(s) {ids} {state}.", "system")
        if expand and self.headless:
            for card in changed:
                output = str(card.get("output") or "").strip()
                if not output:
                    continue
                for ln in output.splitlines():
                    self._append(f"    \u2502 {ln}", "system")

    def _theme(self, arg: str) -> None:
        """`/theme` lists palettes; `/theme NAME` switches and saves;
        `/theme high-contrast [on|off]` toggles the WCAG AAA variant."""
        name = (arg or "").strip()
        head, _, rest = name.partition(" ")
        if head.lower() in ("high-contrast", "high_contrast", "hc"):
            self._theme_high_contrast(rest)
            return
        if not name:
            data = themes_mod.list_themes(self.root)
            builtin = list(data.get("builtin_names") or [])
            custom = [n for n in data.get("custom_names") or []
                      if n not in builtin]
            names = builtin + sorted(custom)
            lines = [i18n.t("tui.theme.header", lang=self.lang)]
            for item in names:
                active = item == data.get("active_theme")
                marker = "*" if active else " "
                kind = "built-in" if item in builtin else "custom"
                line = f" {marker} {item:<20} {kind}"
                if active:
                    line += i18n.t("tui.theme.active", lang=self.lang)
                lines.append(line)
            override = data.get("project_theme")
            if override:
                lines.append(i18n.t("tui.theme.override", lang=self.lang,
                                    name=override))
            lines.append(i18n.t(
                "tui.theme.hc_on" if data.get("high_contrast")
                else "tui.theme.hc_off", lang=self.lang))
            lines.append(i18n.t("tui.theme.hint", lang=self.lang))
            self._append("\n".join(lines), "system")
            return
        try:
            tokens = themes_mod.set_active_theme(name, self.root)
        except ValueError as exc:
            self._append(str(exc), "error")
            return
        self.theme = tokens
        self._reload_theme()
        self._append(i18n.t("tui.theme.saved", lang=self.lang,
                            name=self.theme_name), "receipt")
        self._dirty = True

    def _theme_high_contrast(self, arg: str) -> None:
        """`/theme high-contrast [on|off]`: the WCAG AAA toggle shared with the
        GUI (themes.json plus gui_high_contrast in the user config).

        The confirmation is a normal `system` line so it is never swallowed by
        a headless/scripted session (B14)."""
        raw = str(arg or "").strip().lower()
        if not raw:
            key = ("tui.theme.hc_on" if themes_mod.high_contrast_enabled()
                   else "tui.theme.hc_off")
            self._append(i18n.t(key, lang=self.lang), "system")
            self._dirty = True
            return
        if raw not in ("on", "off", "true", "false", "yes", "no", "1", "0"):
            self._append(i18n.t("tui.theme.hc_usage", lang=self.lang), "error")
            self._dirty = True
            return
        on = raw in ("on", "true", "yes", "1")
        try:
            themes_mod.set_user_high_contrast(on)
        except Exception as exc:
            self._append(i18n.t("tui.theme.hc_save_failed", lang=self.lang,
                                error=exc), "error")
            self._dirty = True
            return
        self.cfg.gui_high_contrast = on
        self._reload_theme()
        message = i18n.t("tui.theme.hc_on" if on else "tui.theme.hc_off",
                         lang=self.lang)
        # `system` is the one kind every headless consumer (and the
        # screen-reader tagger) always emits, so the toggle is never silent.
        self._append(message, "system")
        self._dirty = True

    def _persona_command(self, arg: str) -> None:
        """`/persona [id|list|default]`: inspect or switch Persona Packs live."""
        raw = str(arg or "").strip()
        low = raw.lower()
        active_id = personas_mod.effective_pack_id(self.cfg)
        packs = personas_mod.list_persona_packs(lang=self.lang)
        if low in ("", "list", "ls"):
            self._append(i18n.t("tui.persona.header", lang=self.lang), "system")
            mark_def = "*" if active_id == personas_mod.DEFAULT_PACK_ID else " "
            def_name = i18n.t("settings.persona_pack.default", lang=self.lang)
            self._append(f"  {mark_def} default — {def_name}", "system")
            for pack in packs:
                pid = pack["id"]
                mark = "*" if pid == active_id else " "
                tagline = pack.get("tagline") or ""
                suffix = f" — {tagline}" if tagline else ""
                self._append(f"  {mark} {pid} ({pack.get('name', pid)}){suffix}", "system")
            return
        if low in ("default", "off", "none", "reset", "false", "0"):
            self.cfg.persona_pack = personas_mod.DEFAULT_PACK_ID
            self.cfg.picard_mode = False
            try:
                self.cfg.sources["persona_pack"] = "tui /persona"
                self.cfg.sources["picard_mode"] = "tui /persona"
            except Exception:
                pass
            self._append(i18n.t("tui.persona.off", lang=self.lang), "system")
            self._dirty = True
            return
        try:
            clean_id = personas_mod.validate_persona_pack_id(low, allow_default=False)
            pack_obj = personas_mod.load_persona_pack(clean_id)
        except personas_mod.PersonaPackError:
            available = ", ".join([personas_mod.DEFAULT_PACK_ID, *(p["id"] for p in packs)])
            self._append(
                i18n.t("tui.persona.unknown", lang=self.lang, id=raw, available=available),
                "error",
            )
            return
        assert pack_obj is not None
        self.cfg.persona_pack = pack_obj.id
        self.cfg.picard_mode = (pack_obj.id == "the_captain")
        try:
            self.cfg.sources["persona_pack"] = "tui /persona"
            self.cfg.sources["picard_mode"] = "tui /persona"
        except Exception:
            pass
        self._append(
            i18n.t(
                "tui.persona.set",
                lang=self.lang,
                id=pack_obj.id,
                name=pack_obj.localized_name(self.lang),
                action=pack_obj.label("action", pack_obj.localized_name(self.lang), lang=self.lang),
            ),
            "system",
        )
        self._dirty = True

    def _preset_text(self, key: str, en: str, es: str = "", **kw) -> str:
        """i18n lookup with an EN/ES inline fallback for `/preset`."""
        lang = self.lang
        try:
            got = i18n.t(key, lang=lang, **kw)
        except Exception:
            got = key
        if got != key:
            return got
        template = es if i18n.normalize_lang(lang) == "es" and es else en
        try:
            return template.format(**kw) if kw else template
        except (KeyError, ValueError):
            return template

    def _preset_label(self, preset: dict) -> str:
        pid = str(preset.get("id") or "")
        es_labels = {
            "read-only": "Solo lectura",
            "standard": "Código estándar",
            "full-dev": "Desarrollo completo + navegador",
            "custom": "Personalizado",
        }
        return self._preset_text(
            str(preset.get("label_key") or ""),
            str(preset.get("label") or pid),
            es_labels.get(pid, str(preset.get("label") or pid)))

    def _preset_description(self, preset: dict) -> str:
        pid = str(preset.get("id") or "")
        es_desc = {
            "read-only": ("Solo lectura: sin escrituras de archivos, comandos "
                          "de shell, navegador, capturas ni subagentes."),
            "standard": ("Código estándar: escritura en el espacio de trabajo "
                         "y shell con aprobación por defecto; navegador, "
                         "capturas y subagentes desactivados."),
            "full-dev": ("Desarrollo completo + navegador: Código estándar "
                         "más navegador, capturas y subagentes."),
        }
        return self._preset_text(
            str(preset.get("description_key") or ""),
            str(preset.get("description") or ""),
            es_desc.get(pid, str(preset.get("description") or "")))

    def _preset_command(self, arg: str) -> None:
        """`/preset [read-only|standard|full-dev]`: show or apply a capability
        preset, persisting all five capability booleans via settings_api."""
        from ..config.schema import (
            CAPABILITY_PRESET_FIELDS,
            CAPABILITY_PRESET_IDS,
            capability_preset_state,
            get_capability_preset,
            normalize_capability_preset,
        )
        raw = str(arg or "").strip()
        if not raw or raw.lower() in ("show", "status", "list", "ls"):
            state = capability_preset_state(self.cfg)
            preset = get_capability_preset(state["id"]) or {
                "id": "custom", "label": "Custom",
                "label_key": "settings.capability_preset.custom.label",
                "description": "Custom (manual capability overrides).",
                "description_key": "settings.capability_preset.custom.description",
            }
            label = self._preset_label(preset)
            desc = self._preset_description(preset)
            lines = [self._preset_text(
                "tui.preset.header",
                "Capability preset: {label} ({id})",
                "Preset de capacidades: {label} ({id})",
                label=label, id=state["id"])]
            if desc:
                lines.append("  " + desc)
            for key in CAPABILITY_PRESET_FIELDS:
                value = "true" if state["fields"][key] else "false"
                lines.append(f"  {key} = {value}")
            lines.append(self._preset_text(
                "tui.preset.usage",
                "Usage: /preset [read-only|standard|full-dev]",
                "Uso: /preset [read-only|standard|full-dev]"))
            self._append("\n".join(lines), "system")
            return
        canonical = normalize_capability_preset(raw)
        if not canonical:
            available = ", ".join(CAPABILITY_PRESET_IDS)
            self._append(self._preset_text(
                "tui.preset.unknown",
                "Unknown preset '{value}'. Choose one of: {available}.",
                "Preset desconocido '{value}'. Elige uno de: {available}.",
                value=raw, available=available), "error")
            return
        try:
            from ..gui import settings_api
            path = settings_api.USER_CONFIG
            revision = (settings_api._file_revision(path)
                        if path.exists() else None)
            settings_api.apply_capability_preset(
                "user", canonical, expected_revision=revision)
        except Exception as exc:
            self._append(self._preset_text(
                "tui.preset.failed",
                "Could not save the preset: {error}",
                "No se pudo guardar el preset: {error}",
                error=exc), "error")
            return
        preset = get_capability_preset(canonical)
        assert preset is not None
        fields = dict(preset["fields"])
        for key, value in fields.items():
            setattr(self.cfg, key, value)
        try:
            sources = self.cfg.sources
            if not isinstance(sources, dict):
                sources = {}
                self.cfg.sources = sources
            for key in fields:
                sources[key] = "tui /preset"
        except Exception:
            pass
        if self.agent is not None:
            try:
                self.agent.cfg = self.cfg
            except Exception:
                pass
        self._dirty = True
        label = self._preset_label(preset)
        field_text = ", ".join(
            f"{key}={'true' if fields[key] else 'false'}"
            for key in CAPABILITY_PRESET_FIELDS)
        self._append(self._preset_text(
            "tui.preset.set",
            "Capability preset applied: {label} ({id}) — {fields}",
            "Preset de capacidades aplicado: {label} ({id}) — {fields}",
            label=label, id=canonical, fields=field_text), "receipt")

    def _picard_command(self, arg: str) -> None:
        """`/picard [on|off]`: alias for `/persona the_captain` / `/persona default`."""
        raw = str(arg or "").strip().lower()
        cur = (personas_mod.effective_pack_id(self.cfg) == "the_captain")
        if raw in ("", "toggle"):
            nxt = not cur
        elif raw in ("on", "true", "yes", "1", "engage"):
            nxt = True
        elif raw in ("off", "false", "no", "0"):
            nxt = False
        else:
            self._append(i18n.t("tui.persona.usage", lang=self.lang), "error")
            return
        self._persona_command("the_captain" if nxt else "default")
        try:
            self.cfg.sources["persona_pack"] = "tui /picard"
            self.cfg.sources["picard_mode"] = "tui /picard"
        except Exception:
            pass

    def _a11y_command(self, arg: str) -> None:
        """`/a11y [on|off|status]`: toggle the screen-reader linear output."""
        raw = str(arg or "").strip().lower()
        if raw == "status":
            key = "tui.a11y.current_on" if self.screen_reader \
                else "tui.a11y.current_off"
            self._append(i18n.t(key, lang=self.lang), "system")
            self._append(i18n.t("tui.a11y.hc_link", lang=self.lang), "system")
            return
        if raw in ("", "toggle"):
            enable = not self.screen_reader
        elif raw in ("on", "true", "yes", "1"):
            enable = True
        elif raw in ("off", "false", "no", "0"):
            enable = False
        else:
            self._append(i18n.t("tui.a11y.usage", lang=self.lang), "error")
            return
        self.screen_reader = enable
        self.color = self._color_requested and not enable
        if enable and self.interactive and self._terminal_ready:
            # TUI-05: cleanly leave the alternate screen and restore cooked
            # echo mode before switching to linear output, so typed input is
            # visible again and [STATUS] lines do not overwrite a frozen frame.
            try:
                self._write(_ALT_SCREEN_OFF)
                self._restore_raw_mode()
                self._terminal_ready = False
                pending = getattr(self, "_raw_buf", "")
                if pending:
                    try:
                        self._sr_buf = (
                            getattr(self, "_sr_buf", b"") or b""
                        ) + str(pending).encode("utf-8")
                        self._raw_buf = ""
                    except Exception:
                        pass
            except Exception:
                pass
        elif not enable and self.interactive and not self._terminal_ready:
            try:
                self._enter_raw_mode()
                self._terminal_ready = True
                self._write(_ALT_SCREEN_ON)
                if self.mouse_sgr:
                    self._write(_MOUSE_SGR_ON)
                pending_sr = getattr(self, "_sr_buf", b"")
                if pending_sr:
                    try:
                        self._raw_buf = (
                            getattr(self, "_raw_buf", "") or ""
                        ) + bytes(pending_sr).decode("utf-8", "replace")
                        self._sr_buf = b""
                    except Exception:
                        pass
            except Exception:
                pass
        if enable:
            # Only output produced from now on is announced linearly.
            self._headless_sent = len(self.transcript)
            self._headless_activity_sent = len(self.activity)
        key = "tui.a11y.on" if enable else "tui.a11y.off"
        self._append(i18n.t(key, lang=self.lang), "system")
        if enable:
            self._append(i18n.t("tui.a11y.hc_link", lang=self.lang), "system")
        self._dirty = True

    def _set_lang(self, new_lang: str, *, persist: bool = True) -> str:
        """Switch the TUI's active interface language, persist it, and log a notice."""
        if not i18n.is_valid_lang(new_lang):
            self._append(i18n.t("tui.lang_invalid", lang=self.lang,
                                value=str(new_lang)), "error")
            return self.lang
        code = i18n.normalize_lang(new_lang)
        self.lang = code
        self.cfg.language = code
        i18n.set_current_lang(code)
        if persist:
            try:
                i18n.save_user_language(code)
            except OSError as exc:
                # BUG-010: a read-only state dir must not silently swallow the
                # failure -- the language still switches for this session, but
                # say it will not persist, localized like every other notice.
                self._append(
                    i18n.t("tui.lang_save_failed", lang=code, error=str(exc)),
                    "error")
        name = i18n.t(f"lang.{code}", lang=code)
        self._append(i18n.t("tui.lang_switched", lang=code,
                            name=name, code=code), "system")
        self._dirty = True
        return code

    def _toggle_lang(self) -> str:
        """Toggle interface language en <-> es (F3)."""
        return self._set_lang("es" if self.lang == "en" else "en", persist=True)

    def _lang_command(self, arg: str) -> None:
        raw = str(arg or "").strip().lower()
        if not raw:
            name = i18n.t(f"lang.{self.lang}", lang=self.lang)
            self._append(i18n.t("tui.lang_current", lang=self.lang,
                                name=name, code=self.lang), "system")
            return
        self._set_lang(raw, persist=True)

    def _reload_packages(self) -> None:
        """Refresh inert package metadata and theme state without importing code."""
        from .. import packages as packages_mod
        try:
            project_root = packages_mod._packages_root("project", self.root)
            user_packages = packages_mod.reload_packages()
            project_packages = packages_mod.reload_packages(root=project_root)
            self._reload_theme()
            self._append(i18n.t(
                "tui.reload.done", lang=self.lang,
                count=len(user_packages) + len(project_packages)), "system")
        except (OSError, ValueError) as exc:
            self._append(i18n.t(
                "tui.reload.error", lang=self.lang,
                message=safety.redact(str(exc))), "error")

    def _create_skill_command(self, arg: str) -> None:
        """`/create-skill`: write, audit, evaluate and safely reload an artifact."""
        from .. import creator as creator_mod
        try:
            tokens = shlex.split(str(arg or ""))
        except ValueError as exc:
            self._append(
                safety.redact(f"create-skill: {exc}"), "error")
            return
        name = ""
        kind = "skill"
        scope = "project"
        prompt = ""
        dry_run = False
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if token in ("--kind", "--scope", "--prompt"):
                if i + 1 >= len(tokens):
                    self._append(
                        f"Usage: /create-skill NAME {token} VALUE", "error")
                    return
                value = tokens[i + 1]
                if token == "--kind":
                    kind = value.lower()
                elif token == "--scope":
                    scope = value.lower()
                else:
                    prompt = value
                i += 2
                continue
            if token == "--dry-run":
                dry_run = True
                i += 1
                continue
            if token.startswith("--"):
                self._append(f"Unknown option: {token}", "error")
                return
            if name:
                self._append(
                    "Usage: /create-skill NAME [--kind K] [--scope S] "
                    "[--prompt TEXT] [--dry-run]", "error")
                return
            name = token
            i += 1
        if not name:
            self._append(
                "Usage: /create-skill NAME [--kind K] [--scope S] "
                "[--prompt TEXT] [--dry-run]", "error")
            return
        description = prompt.strip() or f"Created {kind} {name}"
        try:
            artifact = creator_mod.scaffold_artifact(
                self.root, kind=kind, name=name, description=description,
                body=prompt or description, scope=scope, dry_run=dry_run)
        except (creator_mod.CreatorError, ValueError, OSError,
                security.SecurityError) as exc:
            self._append(
                safety.redact(f"Creator Mode failed: {exc}"), "error")
            return
        verb = "Would create" if dry_run else "Created"
        self._append(
            f"{verb} {artifact.kind} {artifact.name} at "
            f"{artifact.target_path}", "system")
        for relative in artifact.files_written:
            self._append(f"  {relative}", "system")
        for warning in artifact.warnings:
            self._append("  ! " + safety.redact(warning), "system")
        if artifact.requires_trust:
            self._append(
                f"Run `pdc trust --package {artifact.name}` to enable it; "
                "hooks/codemods are never auto-trusted or auto-executed.",
                "error")
        elif artifact.reloaded:
            self._reload_packages()
        elif dry_run:
            self._append("Dry run: no files or directories were created.",
                         "system")
        else:
            self._append(
                "Artifact was written but not reloaded (offline evaluation "
                "did not pass, or auto-reload was disabled).", "system")

    @staticmethod
    def _strip_command_frontmatter(text: str) -> str:
        """Remove a `.pedacito/commands/*.md` YAML frontmatter block."""
        raw = str(text or "").replace("\r\n", "\n")
        lines = raw.split("\n")
        if lines and lines[0].strip() == "---":
            for i in range(1, min(len(lines), 40)):
                if lines[i].strip() == "---":
                    return "\n".join(lines[i + 1:]).lstrip("\n").strip()
        return raw.strip()

    def _direct_command_files(self, base_dir: Path) -> list[Path]:
        """Safe `*.md` files in a project/user commands directory."""
        if not base_dir.is_dir():
            return []
        out: list[Path] = []
        try:
            resolved_base = base_dir.resolve()
            candidates = sorted(resolved_base.rglob("*.md"))
        except OSError:
            return []
        for path in candidates:
            try:
                resolved = security.resolve_safe_path(resolved_base, path)
                rel = resolved.relative_to(resolved_base)
            except (security.SecurityError, OSError, ValueError):
                continue
            if not resolved.is_file() or security.is_sensitive_path(rel):
                continue
            out.append(resolved)
        return out

    def _custom_command(self, name: str, arguments: str) -> bool:
        """Run a direct `.pedacito/commands/*.md` or package command template
        as a prompt, never as executable code.

        Project `.pedacito/commands/*.md` overrides user commands and package
        assets with the same name, matching the GUI `/api/commands` scan.
        """
        from .. import config as config_mod
        from .. import packages as packages_mod
        try:
            command_files: list[Path] = []
            # Project direct commands (highest precedence).
            command_files.extend(self._direct_command_files(
                Path(self.root) / ".pedacito" / "commands"))
            # User direct commands (`~/.config/pedacito/commands`).
            command_files.extend(self._direct_command_files(
                Path(config_mod.USER_CONFIG).parent / "commands"))
            # Trusted package command assets (project then user).
            paths = packages_mod.package_asset_paths(
                "commands",
                root=packages_mod._packages_root("project", self.root),
                cfg=self.cfg)
            paths += packages_mod.package_asset_paths(
                "commands", cfg=self.cfg)
            for asset in paths:
                if asset.is_file():
                    command_files.append(asset)
                elif asset.is_dir():
                    command_files.extend(
                        p for p in sorted(asset.rglob("*.md")) if p.is_file())
            match = next((p for p in command_files
                          if p.stem.casefold() == name.casefold()), None)
            if match is None:
                return False
            template = self._strip_command_frontmatter(
                match.read_text(encoding="utf-8"))
            prompt = packages_mod.expand_command(template, arguments, self.root)
        except (OSError, ValueError, security.SecurityError) as exc:
            self._append(f"Custom command failed: {exc}", "error")
            return True
        self.run_task(prompt)
        return True

    # --- security ----------------------------------------------------------
    def _security_outbound_guard(self, text: str) -> bool:
        """Ask before a prompt carrying a secret leaves for a cloud provider.

        Returns False only when the user cancels. Non-interactive sessions
        choose auto-redaction, exactly like the CLI. Loopback/LAN providers
        are never inspected.
        """
        cfg = self.cfg
        try:
            cfg._outbound_acknowledge_secrets = False
            cfg._outbound_redact_secrets = False
        except Exception:
            return True
        if not llm_mod.is_external_provider(cfg):
            return True
        mode = security.outbound_mode(cfg)
        if mode == "allow":
            return True
        if mode == "redact":
            cfg._outbound_redact_secrets = True
            return True
        findings = security.unacknowledged_findings(
            security.scan_text_for_secrets(str(text or ""), "<prompt>"),
            self.root)
        if not findings and self.interactive:
            return True
        if not self.interactive:
            # A headless script must never park on a prompt. Set the run-wide
            # redact flag so secrets found in gathered context are covered
            # too, and report the decision without blocking.
            cfg._outbound_redact_secrets = True
            for finding in findings:
                self._append(
                    f"[security] {security.format_finding(finding)}", "receipt")
            if findings:
                self._append(
                    "[security] non-interactive session: auto-redacting "
                    "before sending to the external provider", "receipt")
            return True
        self._append(
            "[security] This prompt contains credentials that would be "
            "sent to an external provider:", "receipt")
        for finding in findings:
            self._append(
                f"[security] {security.format_finding(finding)}", "receipt")
        question = i18n.t("tui.security.send_prompt", lang=self.lang)
        self._set_banner(question)
        self._append(question, "activity")
        self._redraw(force=True)
        answer = self._read_answer_line()
        self.input_buf = ""
        self.cursor_pos = 0
        self._set_banner("")
        first = ((answer or "").strip().lower().split() or ["r"])[0]
        if first in ("c", "cancel", "n", "no"):
            self._append("[security] cancelled; nothing was sent", "receipt")
            self._dirty = True
            return False
        if first in ("a", "ack", "acknowledge", "y", "yes"):
            security.acknowledge_findings(
                self.root, [f.fingerprint for f in findings])
            cfg._outbound_acknowledge_secrets = True
            self._append(
                f"[security] acknowledged {len(findings)} finding(s); "
                "sending as-is", "receipt")
        else:
            cfg._outbound_redact_secrets = True
            self._append("[security] redacting secrets before sending",
                         "receipt")
        self._dirty = True
        return True

    def _security_notice(self, files=None) -> dict:
        """Print a non-blocking `[security]` notice after a run."""
        try:
            status = security.security_status(
                self.root, self.cfg, files=files, use_cache=False)
        except Exception:
            return {}
        new_keys: list[str] = []
        lines: list[str] = []
        for finding in status.get("findings", []):
            key = str(finding.get("fingerprint") or "")
            if not key or key in self._security_notified:
                continue
            self._security_notified.add(key)
            new_keys.append(key)
            lines.append(
                "[security] secret at "
                f"{finding.get('file', '?')}:{finding.get('line', '?')} "
                f"[{finding.get('kind', '?')}] "
                f"{finding.get('masked_preview', '***')}")
        for item in status.get("unignored_sensitive_files", []):
            rel = str(item.get("file") or "")
            key = "file:" + rel
            if not rel or key in self._security_notified:
                continue
            self._security_notified.add(key)
            new_keys.append(key)
            lines.append(
                f"[security] {rel} is not ignored by .gitignore")
        if not new_keys:
            return status
        self._append("[security] Security notice (unacknowledged findings):",
                     "receipt")
        for line in lines[:12]:
            self._append(line, "receipt")
        if len(lines) > 12:
            self._append(f"[security] ... and {len(lines) - 12} more",
                         "receipt")
        self._append(
            "[security] Non-blocking: nothing was changed. Run /security for "
            "details, /security ack to ignore secret findings, or "
            "/security gitignore to add .env patterns.", "receipt")
        return status

    def _security(self, arg: str) -> None:
        """`/security`, `/security ack`, `/security gitignore`, `/security scan`,
        `/security lan`, `/security diff`, `/security export`,
        `/security remediate`, `/security review`."""
        raw = (arg or "").strip()
        sub = raw.split(" ", 1)[0].lower() if raw else ""
        if sub in ("scan", "mode-scan"):
            self._security_scan(raw[len(sub):].strip())
            return
        if sub == "lan":
            self._security_lan(raw[len(sub):].strip())
            return
        if sub == "diff":
            self._security_diff(raw[len(sub):].strip())
            return
        if sub == "export":
            self._security_export(raw[len(sub):].strip())
            return
        if sub == "remediate":
            self._security_remediate(raw[len(sub):].strip())
            return
        if sub == "review":
            self._security_review(raw[len(sub):].strip())
            return
        status = security.security_status(
            self.root, self.cfg, use_cache=False)
        if sub in ("ack", "acknowledge", "ignore"):
            fingerprints = [f["fingerprint"] for f in
                            status.get("findings", []) if f.get("fingerprint")]
            if not fingerprints:
                self._append("[security] No unacknowledged secrets to "
                             "acknowledge.", "system")
                return
            security.acknowledge_findings(self.root, fingerprints)
            self._security_notified.clear()
            self._append(
                f"[security] Acknowledged {len(fingerprints)} finding(s); "
                "the same keys will not be reported again.", "system")
            return
        if sub in ("gitignore", "ignore-files"):
            added = security.ensure_gitignore_entries(self.root)
            if added:
                self._append(
                    "[security] Added to .gitignore: " + ", ".join(added),
                    "system")
            else:
                self._append(
                    "[security] .gitignore already covers .env patterns.",
                    "system")
            self._security_notified.clear()
            return
        if not status.get("secrets_found") and not status.get("env_unignored"):
            self._append(
                "[security] No unacknowledged secrets or unignored .env "
                "files detected.", "system")
            return
        self._append("[security] Workspace scan:", "system")
        for finding in status.get("findings", []):
            self._append(
                "[security] " + security.format_finding(finding), "receipt")
        for item in status.get("unignored_sensitive_files", []):
            self._append(
                f"[security] {item.get('file', '?')} is not ignored by "
                ".gitignore", "receipt")
        self._append(
            "[security] /security ack acknowledges secret findings; "
            "/security gitignore adds .env patterns.", "system")

    # --- Security Mode local posture scan (Slice 5B) ------------------------
    @staticmethod
    def _scan_scope_class(token: str) -> str:
        """Classify a scan target: 'loopback', 'private' or 'other'.

        Permitted scope is loopback (127.0.0.0/8, ::1), the private LAN ranges
        (RFC1918, IPv6 ULA) and the Tailscale CGNAT range (100.64.0.0/10).
        Anything else — including public IPs and unresolvable names — is
        'other' and refused before any scan starts."""
        tok = str(token or "").strip().strip("[]").lower().split("%", 1)[0]
        if not tok:
            return "other"
        if tok == "localhost":
            return "loopback"
        try:
            net = ipaddress.ip_network(tok, strict=False)
        except ValueError:
            return "other"  # hostnames: never guessed, backend re-validates
        if net.is_loopback:
            return "loopback"
        if net.version == 4 and net.overlaps(ipaddress.ip_network("100.64.0.0/10")):
            return "private"
        if net.is_private:
            return "private"
        return "other"

    def _security_scan(self, rest: str) -> None:
        """`/security scan [--local] [--targets T --cidr C] [--confirm-scope]
        [--offline] [--json]`: the on-demand Security Mode posture scan.

        Loopback targets run without ceremony; RFC1918/Tailscale targets
        require an explicit `--confirm-scope`; public or unrecognized scope is
        refused outright (the same rule the GUI modal enforces)."""
        try:
            tokens = shlex.split(str(rest or ""))
        except ValueError as exc:
            self._append(safety.redact(f"security scan: {exc}"), "error")
            return
        targets: list[str] = []
        confirm_scope = False
        as_json = False
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok in ("--targets", "--cidr"):
                if i + 1 >= len(tokens):
                    self._append(i18n.t("tui.security.usage", lang=self.lang), "error")
                    return
                targets.extend(t for t in re.split(r"[,\s;]+", tokens[i + 1]) if t)
                i += 2
                continue
            if tok.startswith("--targets=") or tok.startswith("--cidr="):
                targets.extend(t for t in re.split(r"[,\s;]+", tok.split("=", 1)[1]) if t)
                i += 1
                continue
            if tok in ("--confirm-scope", "--confirm_scope"):
                confirm_scope = True
                i += 1
                continue
            if tok in ("--local", "--offline"):
                # `local` is always on in the TUI and the scan path is always
                # offline (the backend route hard-codes offline=True here).
                i += 1
                continue
            if tok == "--json":
                as_json = True
                i += 1
                continue
            if tok.startswith("--"):
                self._append(i18n.t("tui.security.usage", lang=self.lang), "error")
                return
            targets.extend(t for t in re.split(r"[,\s;]+", tok) if t)
            i += 1

        refused = [t for t in targets if self._scan_scope_class(t) == "other"]
        private = [t for t in targets if self._scan_scope_class(t) == "private"]
        if refused:
            shown = ", ".join(refused[:5]) + ("…" if len(refused) > 5 else "")
            self._append(
                i18n.t("tui.security.scope_refused", lang=self.lang, target=shown),
                "error")
            return
        if private and not confirm_scope:
            self._append(
                i18n.t("tui.security.scope_required", lang=self.lang), "error")
            return

        try:
            from .. import security_mode as sm
        except Exception as exc:  # module is optional in older builds
            self._append(
                "[security] Security Mode module unavailable in this build ("
                + str(exc) + ").", "error")
            return
        try:
            report = sm.run_local_security_scan(
                targets=targets, confirm_scope=confirm_scope, offline=True,
                root=self.root, cfg=getattr(self, "cfg", None))
        except Exception as exc:
            self._append(safety.redact(f"[security] scan failed: {exc}"), "error")
            return

        if as_json:
            text = json.dumps(report, indent=2, sort_keys=True, default=str)
            if len(text) > 20000:
                text = text[:20000] + "\n... (truncated)"
            self._append(text, "receipt")
            return

        try:
            rendered = sm.render_text_report(report)
        except Exception:
            rendered = []
        if isinstance(rendered, str):
            rendered = rendered.splitlines()
        lines = [str(x) for x in (rendered or [])]
        self._append(i18n.t("tui.security.help", lang=self.lang), "system")
        self._append(i18n.t("tui.security.offline", lang=self.lang), "system")
        if not lines:
            self._append(i18n.t("tui.security.no_findings", lang=self.lang), "system")
            return
        block = "\n".join(
            line if line.startswith("[security]") else "[security] " + line
            for line in lines[:60])
        if len(lines) > 60:
            block += "\n[security] ... and " + str(len(lines) - 60) + " more"
        self._append(i18n.t("tui.security.summary", lang=self.lang) + "\n" + block,
                     "system")

    # --- LAN baselines & safe remediation (WP-9905B, additive) --------------
    def _security_msg(self, key: str, fallback: str) -> str:
        """`i18n.t` with a safe fallback: the backend returns the bare key when
        a locale is missing it, which would leak the key id to the user."""
        text = i18n.t(key, lang=self.lang)
        return text if text and text != key else fallback

    @staticmethod
    def _security_lan_module():
        """`pedacito.security_lan`, or None when this build lacks it.

        Imported lazily inside the handler to avoid import cycles and to keep
        the frozen `security_mode.py` zero-network path untouched."""
        try:
            from .. import security_lan
        except Exception:  # optional module in older builds
            return None
        return security_lan

    @staticmethod
    def _lan_report_lines(report) -> list[str]:
        """Severity-ranked plain-text render of a LAN report (Critical first),
        showing the exact observed evidence, a plain-language risk explanation
        and the remediation steps for every finding."""
        if not isinstance(report, dict):
            return [str(report)]
        rank = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}

        def sev_key(item):
            return rank.get(str((item or {}).get("severity", "")).lower(), 9)

        lines: list[str] = []
        for f in sorted(report.get("findings") or [], key=sev_key):
            item = f or {}
            sev = str(item.get("severity") or "?").upper()
            title = str(item.get("title") or item.get("category") or "finding")
            head = f"[security] {sev}: {title}"
            if item.get("category") and str(item["category"]) != title:
                head += f" ({item['category']})"
            if item.get("status"):
                head += f" [{item['status']}]"
            lines.append(head)
            for key in ("detail", "evidence"):
                val = str(item.get(key) or "").strip()
                if val:
                    lines.append(f"[security]   {key}: {val}")
            risk = (item.get("risk_explanation") or item.get("risk_en")
                    or item.get("risk_es") or "")
            if risk:
                lines.append(f"[security]   risk: {risk}")
            if item.get("remediation"):
                lines.append(f"[security]   remediation: {item['remediation']}")
        return lines

    def _security_lan(self, rest: str) -> None:
        """`/security lan [--targets T] [--confirm-scope] [--offline]
        [--no-offline] [--json]`: authorized LAN discovery via
        `security_lan`.

        The same scope rule as the GUI modal: public or unrecognized targets
        are refused outright, and RFC1918/Tailscale targets require an
        explicit `--confirm-scope` (hard refusal, no confirmation prompt)."""
        try:
            tokens = shlex.split(str(rest or ""))
        except ValueError as exc:
            self._append(safety.redact(f"security lan: {exc}"), "error")
            return
        usage = self._security_msg(
            "tui.security.lan_help",
            "/security lan [--targets T] [--confirm-scope] [--offline] "
            "[--json]")
        targets: list[str] = []
        confirm_scope = False
        offline = True
        as_json = False
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok in ("--targets", "--cidr", "-T"):
                if i + 1 >= len(tokens):
                    self._append(usage, "error")
                    return
                targets.extend(t for t in re.split(r"[,\s;]+", tokens[i + 1]) if t)
                i += 2
                continue
            if tok.startswith("--targets=") or tok.startswith("--cidr="):
                targets.extend(t for t in re.split(r"[,\s;]+", tok.split("=", 1)[1]) if t)
                i += 1
                continue
            if tok in ("--confirm-scope", "--confirm_scope"):
                confirm_scope = True
                i += 1
                continue
            if tok == "--offline":
                offline = True
                i += 1
                continue
            if tok in ("--no-offline", "--online"):
                # Unchecking "offline" is the whole point of an authorized LAN
                # scan: the backend still refuses anything outside the scope.
                offline = False
                i += 1
                continue
            if tok == "--json":
                as_json = True
                i += 1
                continue
            if tok.startswith("--"):
                self._append(usage, "error")
                return
            targets.extend(t for t in re.split(r"[,\s;]+", tok) if t)
            i += 1

        refused = [t for t in targets if self._scan_scope_class(t) == "other"]
        private = [t for t in targets if self._scan_scope_class(t) == "private"]
        if refused:
            shown = ", ".join(refused[:5]) + ("…" if len(refused) > 5 else "")
            self._append(
                i18n.t("tui.security.scope_refused", lang=self.lang, target=shown),
                "error")
            return
        if private and not confirm_scope:
            self._append(
                i18n.t("tui.security.scope_required", lang=self.lang), "error")
            return

        lan = self._security_lan_module()
        run = getattr(lan, "scan_lan", None) if lan else None
        if not callable(run):
            # Older builds may expose a different entry point name.
            run = getattr(lan, "run_lan_scan", None) if lan else None
        if not callable(run):
            self._append(
                "[security] LAN scan module unavailable in this build.",
                "error")
            return
        try:
            report = run(
                targets=targets, confirm_scope=confirm_scope,
                offline=offline)
        except TypeError:
            # Older builds may require root/cfg; retry with those added.
            try:
                report = run(
                    targets=targets, confirm_scope=confirm_scope,
                    offline=offline, root=self.root,
                    cfg=getattr(self, "cfg", None))
            except Exception as exc:
                self._append(
                    safety.redact(f"[security] LAN scan failed: {exc}"),
                    "error")
                return
        except Exception as exc:
            self._append(
                safety.redact(f"[security] LAN scan failed: {exc}"), "error")
            return

        if isinstance(report, dict) and report.get("refused"):
            self._append(safety.redact(
                "[security] REFUSED: "
                + str(report.get("error") or "scope not authorized")), "error")
            return

        if as_json:
            text = json.dumps(report, indent=2, sort_keys=True, default=str)
            if len(text) > 20000:
                text = text[:20000] + "\n... (truncated)"
            self._append(text, "receipt")
            return

        self._append(usage, "system")
        self._append(
            self._security_msg(
                "tui.security.offline",
                "Offline by default; only confirmed targets are contacted."),
            "system")
        summary = report.get("summary") if isinstance(report, dict) else None
        hosts = report.get("hosts") if isinstance(report, dict) else None
        calls = report.get("network_calls") if isinstance(report, dict) else None
        self._append(
            "[security] offline=" + str(offline)
            + " hosts=" + str(len(hosts or []))
            + " network_calls=" + str(calls if calls is not None else 0),
            "system")
        if isinstance(summary, dict):
            shown = ", ".join(f"{k}: {v}" for k, v in summary.items())
        elif summary:
            shown = str(summary)
        else:
            shown = ""
        if shown:
            self._append("[security] Summary: " + shown, "system")
        lines = self._lan_report_lines(report)
        if not lines:
            self._append(
                i18n.t("tui.security.no_findings", lang=self.lang), "system")
            return
        block = "\n".join(lines[:60])
        if len(lines) > 60:
            block += "\n[security] ... and " + str(len(lines) - 60) + " more"
        self._append(i18n.t("tui.security.summary", lang=self.lang)
                     + "\n" + block, "system")

    def _security_diff(self, rest: str) -> None:
        """`/security diff [--baseline PATH] [--json]`: diff the current
        surface against the saved `0o600` baseline (read-only)."""
        try:
            tokens = _split_tui_args(rest)
        except ValueError as exc:
            self._append(safety.redact(f"security diff: {exc}"), "error")
            return
        usage = self._security_msg(
            "tui.security.diff_help",
            "/security diff [--baseline PATH] [--json]")
        baseline = ""
        as_json = False
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok in ("--baseline", "-b"):
                if i + 1 >= len(tokens):
                    self._append(usage, "error")
                    return
                baseline = tokens[i + 1]
                i += 2
                continue
            if tok.startswith("--baseline="):
                baseline = tok.split("=", 1)[1]
                i += 1
                continue
            if tok == "--json":
                as_json = True
                i += 1
                continue
            if tok.startswith("--"):
                self._append(usage, "error")
                return
            baseline = tok
            i += 1

        lan = self._security_lan_module()
        load_fn = getattr(lan, "load_baseline", None) if lan else None
        diff_fn = getattr(lan, "diff_baselines", None) if lan else None
        latest_fn = getattr(lan, "latest_report", None) if lan else None
        if not (callable(load_fn) and callable(diff_fn)):
            self._append(
                "[security] LAN baseline module unavailable in this build.",
                "error")
            return
        try:
            old = load_fn(baseline or None)
        except Exception as exc:
            self._append(
                safety.redact(f"[security] baseline diff failed: {exc}"),
                "error")
            return
        if not isinstance(old, dict):
            # No baseline saved yet: report it plainly instead of crashing.
            self._append(
                self._security_msg(
                    "tui.security.diff_none",
                    "No baseline saved yet — run /security lan and save a "
                    "baseline before diffing."),
                "system")
            return
        new = latest_fn() if callable(latest_fn) else None
        if not isinstance(new, dict):
            self._append(
                self._security_msg(
                    "tui.security.diff_none",
                    "No scan report available — run /security lan first."),
                "system")
            return
        try:
            diff = diff_fn(old, new)
        except Exception as exc:
            self._append(
                safety.redact(f"[security] baseline diff failed: {exc}"),
                "error")
            return
        result = {"diff": diff}

        if as_json:
            text = json.dumps(result, indent=2, sort_keys=True, default=str)
            if len(text) > 20000:
                text = text[:20000] + "\n... (truncated)"
            self._append(text, "receipt")
            return

        diff = result.get("diff") if isinstance(result, dict) else None
        self._append(usage, "system")
        if not isinstance(diff, dict):
            self._append(
                self._security_msg(
                    "tui.security.diff_none",
                    "No changes since the saved baseline."), "system")
            return
        sections = [
            ("diff_new_hosts", "New hosts",
             diff.get("new_hosts")),
            ("diff_new_ports", "Newly opened ports",
             diff.get("newly_opened_ports") or diff.get("new_ports")),
            ("diff_changed_certs", "Changed certificates",
             diff.get("changed_certs")),
            ("findings", "New findings", diff.get("new_findings")),
            ("diff_resolved", "Resolved findings",
             diff.get("resolved_findings")),
        ]
        lines: list[str] = []
        for key, label, items in sections:
            if not items:
                continue
            lines.append(f"[security] {self._security_msg('tui.security.' + key, label)}:")
            for entry in items[:40]:
                shown = entry if isinstance(entry, str) else json.dumps(
                    entry, sort_keys=True, default=str)
                lines.append("[security]   " + safety.redact(shown))
            if len(items) > 40:
                lines.append("[security]   ... and "
                             + str(len(items) - 40) + " more")
        if diff.get("unchanged") is not None:
            lines.append("[security] unchanged: " + str(diff["unchanged"]))
        if not lines:
            self._append(
                self._security_msg(
                    "tui.security.diff_none",
                    "No changes since the saved baseline."), "system")
            return
        self._append("\n".join(lines), "system")

    def _security_export(self, rest: str) -> None:
        """`/security export [--out PATH] [--consent] [--redacted]`.

        Redacted by default. Without `--consent` this is strictly preview
        mode: nothing is written and nothing leaves the machine. With
        `--consent` only a local file write happens — the TUI itself makes no
        outbound call for an export."""
        try:
            tokens = _split_tui_args(rest)
        except ValueError as exc:
            self._append(safety.redact(f"security export: {exc}"), "error")
            return
        usage = self._security_msg(
            "tui.security.export_help",
            "/security export [--out PATH] [--consent] [--redacted]")
        out_path = ""
        consent = False
        redacted = True
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok in ("--out", "-o"):
                if i + 1 >= len(tokens):
                    self._append(usage, "error")
                    return
                out_path = tokens[i + 1]
                i += 2
                continue
            if tok.startswith("--out="):
                out_path = tok.split("=", 1)[1]
                i += 1
                continue
            if tok == "--consent":
                consent = True
                i += 1
                continue
            if tok == "--redacted":
                redacted = True
                i += 1
                continue
            if tok in ("--no-redacted", "--full"):
                redacted = False
                i += 1
                continue
            if tok.startswith("--"):
                self._append(usage, "error")
                return
            out_path = tok
            i += 1

        lan = self._security_lan_module()
        if lan is None or not callable(getattr(lan, "redact_report_for_export",
                                              None)):
            self._append(
                "[security] Export module unavailable in this build.",
                "error")
            return
        if not redacted:
            # Unredacted exports are never allowed: shareable output is
            # always redacted, with or without --consent.
            self._append(
                "[security] REFUSED: unredacted export is not allowed — "
                "hostnames/IPs/secrets are always redacted before an "
                "export leaves (or is written from) this machine.",
                "error")
            return
        report = None
        latest_fn = getattr(lan, "latest_report", None)
        if callable(latest_fn):
            report = latest_fn()
        if not isinstance(report, dict) and callable(
                getattr(lan, "load_baseline", None)):
            try:
                report = lan.load_baseline()
            except Exception:
                report = None
        if not isinstance(report, dict):
            self._append(
                "[security] No scan report available to export; run "
                "/security lan first.", "error")
            return
        try:
            preview = lan.redact_report_for_export(report)
            text = json.dumps(preview, indent=2, sort_keys=True, default=str)
        except Exception as exc:
            self._append(
                safety.redact(f"[security] export preview failed: {exc}"),
                "error")
            return

        if not consent:
            # Refused: show the redacted preview only; zero writes, zero
            # outbound calls.
            self._append(
                self._security_msg(
                    "tui.security.export_refused",
                    "Export refused: pass --consent to write the file. "
                    "Preview only — nothing was written or sent."), "system")
            if text:
                self._append(safety.redact(text[:4000]), "receipt")
            return

        export_fn = getattr(lan, "export_report", None)
        if not callable(export_fn):
            self._append(
                "[security] Export write is unavailable in this build; "
                "nothing was written.", "system")
            return
        target = (Path(out_path.strip()) if out_path.strip()
                  else Path(self.root) / "security-export.json")
        if not target.is_absolute():
            try:
                target = security.resolve_safe_path(self.root, str(target))
            except (security.SecurityError, OSError, ValueError) as exc:
                self._append(safety.redact(f"[security] export refused: {exc}"),
                             "error")
                return
        try:
            result = export_fn(report, redacted=True, consent=True,
                               out_path=str(target), format="json")
        except Exception as exc:
            self._append(
                safety.redact(f"[security] export failed: {exc}"), "error")
            return
        if isinstance(result, dict) and result.get("refused"):
            self._append(safety.redact(
                "[security] REFUSED: "
                + str(result.get("error") or "export refused")), "error")
            return
        written = bool(result.get("written", True)) if isinstance(
            result, dict) else True
        written_path = str(result.get("path") or target) if isinstance(
            result, dict) else str(target)
        if written:
            self._append(self._security_msg(
                "tui.security.export_done",
                "Export written (redacted): ") + written_path, "system")
        else:
            self._append(
                "[security] Export refused: nothing was written.", "error")

    def _security_remediate(self, rest: str) -> None:
        """`/security remediate [--preview] [--consent]`.

        Preview is the default and the only automatic behavior: the plan is
        shown, nothing is executed. Actions are applied only with an explicit
        `--consent`, and the backend independently refuses when consent is
        absent (never auto-applies)."""
        try:
            tokens = shlex.split(str(rest or ""))
        except ValueError as exc:
            self._append(safety.redact(f"security remediate: {exc}"), "error")
            return
        usage = self._security_msg(
            "tui.security.remediation_help",
            "/security remediate [--preview] [--consent]")
        consent = False
        for tok in tokens:
            if tok == "--consent":
                consent = True
            elif tok == "--preview":
                continue
            else:
                self._append(usage, "error")
                return

        lan = self._security_lan_module()
        plan_fn = getattr(lan, "build_remediation_plan", None) if lan else None
        if not callable(plan_fn):
            self._append(
                "[security] Remediation module unavailable in this build.",
                "error")
            return
        report = None
        latest_fn = getattr(lan, "latest_report", None)
        if callable(latest_fn):
            report = latest_fn()
        if not isinstance(report, dict) and callable(
                getattr(lan, "load_baseline", None)):
            try:
                report = lan.load_baseline()
            except Exception:
                report = None
        if not isinstance(report, dict):
            self._append(
                "[security] No scan report available to remediate; run "
                "/security lan first.", "error")
            return
        try:
            plan = plan_fn(report)
        except Exception as exc:
            self._append(
                safety.redact(f"[security] remediation plan failed: {exc}"),
                "error")
            return
        actions = plan if isinstance(plan, list) else (
            plan.get("actions") if isinstance(plan, dict) else None) or []
        if isinstance(plan, dict) and plan.get("ok") is False:
            self._append(safety.redact(
                "[security] REFUSED: "
                + str(plan.get("error") or plan.get("detail")
                      or "consent required")), "error")
            return
        if not actions and not consent:
            self._append(
                self._security_msg(
                    "tui.security.applied_none",
                    "No remediation actions available."), "system")
            return

        self._append(usage, "system")
        self._append(
            self._security_msg(
                "tui.security.remediation_note",
                "No automatic remediation — nothing is changed without your "
                "explicit consent."), "system")
        lines: list[str] = []
        for action in actions[:40]:
            item = action or {}
            sev = str(item.get("severity") or "?").upper()
            lines.append(
                f"[security] {sev}: {item.get('title') or item.get('id') or '?'}")
            for key in ("description", "manual_steps", "command_preview"):
                val = str(item.get(key) or "").strip()
                if val:
                    lines.append(f"[security]   {key}: {val}")
            if item.get("requires_consent"):
                lines.append("[security]   requires consent: yes")
            if item.get("applied"):
                lines.append("[security]   applied: yes")
        if len(actions) > 40:
            lines.append("[security] ... and " + str(len(actions) - 40)
                         + " more")
        if not lines:
            self._append(
                self._security_msg(
                    "tui.security.applied_none",
                    "No remediation actions available."), "system")
            return
        self._append("\n".join(lines), "system")

        if not consent:
            self._append(
                self._security_msg(
                    "tui.security.consent_required",
                    "Nothing was applied: pass --consent to apply the "
                    "reviewed actions."), "system")
            return
        apply_fn = getattr(lan, "apply_remediation", None)
        if not callable(apply_fn):
            self._append(
                "[security] Remediation apply is unavailable in this build; "
                "nothing was changed.", "system")
            return
        action_ids = [a.get("id") for a in actions
                      if isinstance(a, dict) and a.get("id")]
        try:
            result = apply_fn(actions, consent=True, action_ids=action_ids)
        except Exception as exc:
            self._append(
                safety.redact(f"[security] remediation failed: {exc}"),
                "error")
            return
        applied = []
        if isinstance(result, dict):
            applied = (result.get("applied") or result.get("results") or [])
        elif isinstance(result, list):
            applied = result
        if isinstance(applied, dict):
            applied = [applied]
        count = sum(1 for r in applied
                    if isinstance(r, dict) and r.get("applied"))
        if isinstance(result, dict) and result.get("ok") is False:
            self._append(safety.redact(
                "[security] REFUSED: "
                + str(result.get("error") or result.get("detail")
                      or "consent required")), "error")
            return
        mutated = bool(result.get("mutated")) if isinstance(result, dict) \
            else bool(count)
        if mutated:
            self._append(
                f"[security] Applied {count} of {len(action_ids)} action(s); "
                "everything else stays untouched.", "system")
        else:
            # Preview-only by design: no executor is configured in the TUI,
            # so consented runs never mutate anything automatically.
            self._append(
                "[security] Applied 0 action(s) — no automatic remediation "
                "is performed; follow the manual steps above.", "system")

    def _security_review(self, rest: str) -> None:
        """`/security review [--consent]`: redacted hosted-review preview.

        Without `--consent` (or on decline) this is strictly preview mode:
        zero outbound calls, nothing is sent. With `--consent` the request is
        made by `security_lan` and the response is reported honestly."""
        try:
            tokens = shlex.split(str(rest or ""))
        except ValueError as exc:
            self._append(safety.redact(f"security review: {exc}"), "error")
            return
        usage = self._security_msg(
            "tui.security.review_help", "/security review [--consent]")
        consent = False
        as_json = False
        for tok in tokens:
            if tok == "--consent":
                consent = True
            elif tok == "--json":
                as_json = True
            else:
                self._append(usage, "error")
                return

        lan = self._security_lan_module()
        preview_fn = getattr(lan, "prepare_hosted_review_preview", None) \
            if lan else None
        if not callable(preview_fn):
            self._append(
                "[security] Hosted review module unavailable in this build.",
                "error")
            return
        report = None
        latest_fn = getattr(lan, "latest_report", None)
        if callable(latest_fn):
            report = latest_fn()
        if not isinstance(report, dict):
            self._append(
                "[security] No scan report available for hosted review; run "
                "/security lan first.", "error")
            return
        try:
            preview = preview_fn(report)
        except Exception as exc:
            self._append(
                safety.redact(f"[security] review preview failed: {exc}"),
                "error")
            return
        text = json.dumps(preview, indent=2, sort_keys=True, default=str) \
            if isinstance(preview, dict) else str(preview or "")

        self._append(usage, "system")
        self._append(
            self._security_msg(
                "tui.security.export_redacted",
                "Preview is redacted; nothing is sent without explicit "
                "consent."), "system")
        if as_json and isinstance(preview, dict):
            self._append(json.dumps(preview, indent=2, sort_keys=True,
                                    default=str)[:8000], "receipt")
        elif text:
            self._append(safety.redact(text[:4000]), "receipt")

        if not consent:
            # Declined (or consent never given): zero outbound calls.
            self._append(
                self._security_msg(
                    "tui.security.hosted_review_declined",
                    "Declined: nothing was sent (0 network calls)."),
                "system")
            return
        review_fn = getattr(lan, "request_hosted_review", None)
        if not callable(review_fn):
            self._append(
                "[security] Hosted review send is unavailable in this build; "
                "nothing was sent.", "system")
            return
        try:
            result = review_fn(report, consent=True)
        except Exception as exc:
            self._append(
                safety.redact(f"[security] hosted review failed: {exc}"),
                "error")
            return
        sent = bool(result.get("sent", False)) if isinstance(result, dict) \
            else False
        calls = result.get("network_calls", "?") if isinstance(result, dict) \
            else "?"
        if sent:
            self._append(
                f"[security] Hosted review: sent={sent} "
                f"network_calls={calls}", "system")
            return
        # Honest refusal or failure (e.g. no hosted sender configured):
        # report exactly what happened, nothing is glossed over.
        error = str(result.get("error") or "hosted review was not sent") \
            if isinstance(result, dict) else "hosted review was not sent"
        self._append(safety.redact(
            f"[security] Hosted review not sent "
            f"(network_calls={calls}): {error}"), "system")

    # --- intelligence / speed / cost benchmark (WP-9803) --------------------
    def _bench_intel_module(self):
        """`pedacito.bench_intelligence`, or None when this build lacks it.

        Every call site stays defensive: a missing module or a missing entry
        point degrades to a clean, offline guard-only summary."""
        try:
            from .. import bench_intelligence as bi
        except Exception:
            return None
        return bi

    def _bench_intel_hosted(self, bi, profile: str) -> bool:
        """Endpoint-based hosted check (backend module first, roles fallback)."""
        profile = str(profile or "").strip()
        if not profile:
            return False
        if bi is not None and hasattr(bi, "profile_is_hosted"):
            try:
                return bool(bi.profile_is_hosted(profile, self.cfg))
            except Exception:
                pass
        try:
            return bool(roles_mod.profile_is_hosted(self.cfg, profile))
        except Exception:
            return False

    @staticmethod
    def _bench_intel_flags(tokens: list[str]) -> dict:
        """Parse `/bench intelligence` flags: --profile, --tasks, --max-cost,
        --allow-hosted and --run (the explicit opt-in for a live run)."""
        flags: dict = {"profile": "", "tasks": [], "allow_hosted": False,
                       "max_cost": None, "run": False}
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--profile" and i + 1 < len(tokens):
                flags["profile"] = tokens[i + 1]
                i += 2
            elif tok == "--tasks" and i + 1 < len(tokens):
                flags["tasks"] = [t for t in re.split(r"[,\s]+", tokens[i + 1])
                                  if t]
                i += 2
            elif tok == "--max-cost" and i + 1 < len(tokens):
                try:
                    flags["max_cost"] = float(tokens[i + 1])
                except ValueError:
                    flags["max_cost"] = float("nan")
                i += 2
            elif tok == "--allow-hosted":
                flags["allow_hosted"] = True
                i += 1
            elif tok == "--run":
                flags["run"] = True
                i += 1
            else:
                i += 1
        return flags

    @staticmethod
    def _bench_intel_scorecard_lines(run: dict, tr) -> list[str]:
        """Render one sanitized result dict as Ability/Speed/Cost lines.

        Every metric is rendered on its own labeled line segment (never one
        opaque number) and missing fields degrade to '?' instead of crashing."""
        def fnum(v):
            try:
                n = float(v)
            except (TypeError, ValueError):
                return None
            return n if math.isfinite(n) else None

        def secs(v):
            n = fnum(v)
            if n is None:
                return "?"
            return f"{n / 60:.1f} min" if n >= 120 else f"{n:.1f} s"

        def usd(v):
            n = fnum(v)
            return "?" if n is None else f"${n:.2f}"

        def rate(v):
            n = fnum(v)
            if n is None:
                return "?"
            return f"{(n * 100 if n <= 1 else n):.1f}%"

        def count(v):
            n = fnum(v)
            return "?" if n is None else str(int(n))

        ability = run.get("ability") or {}
        speed = run.get("speed") or run.get("timing") or {}
        cost = run.get("cost") or {}
        total = fnum((ability or {}).get("total"))

        head = str(run.get("profile") or "default")
        model = str(run.get("model") or "")
        if model:
            head += f" · {model}"
        if run.get("offline") or run.get("endpoint_kind") == "local":
            head += f" · {tr('offline')}"
        lines = [f"  {head}"]

        hardware = run.get("hardware") or run.get("fingerprint") or {}
        hw = " · ".join(
            f"{key}: {value}" for key, value in hardware.items()
            if value is not None and not isinstance(value, (dict, list)))
        if hw:
            lines.append(f"  {tr('fingerprint')}: {hw}")

        ability_parts = []
        if total is not None:
            ability_parts.append(
                f"{tr('first_pass')} {count(ability.get('first_pass_solved'))}"
                f"/{count(total)} ({rate(ability.get('first_pass_rate'))})")
            ability_parts.append(
                f"{tr('final')} {count(ability.get('final_solved'))}"
                f"/{count(total)} ({rate(ability.get('final_rate'))})")
        else:
            ability_parts.append(f"{tr('first_pass')}")
            ability_parts.append(f"{rate(ability.get('first_pass_rate'))}")
            ability_parts.append(f"{tr('final')}")
            ability_parts.append(f"{rate(ability.get('final_rate'))}")
        lines.append(f"  {tr('label_ability')}: " + " · ".join(ability_parts))

        speed_parts = []
        for key, label, spec in (
                ("solves_per_hour", "solves_hour", "{:.1f}"),
                ("median_solve_s", "median_solve", None),
                ("cold_load_s", "cold_load", None),
                ("warm_solve_s", "warm_solve", None),
                ("ttft_s", "ttft", None),
                ("sustained_tok_per_s", "tok_per_s", "{:.1f}"),
                ("turns_to_solution", "turns", "{:.0f}")):
            n = fnum((speed or {}).get(key))
            if n is None:
                continue
            shown = spec.format(n) if spec else secs(n)
            speed_parts.append(f"{tr(label)} {shown}")
        if speed_parts:
            lines.append(f"  {tr('label_speed')}: " + " · ".join(speed_parts))

        cost_parts = []
        per_task = fnum(cost.get("usd_per_verified_task"))
        if per_task is not None:
            cost_parts.append(f"{tr('per_task')} {usd(per_task)}")
        total_usd = fnum(cost.get("total_usd"))
        if total_usd is not None:
            cost_parts.append(f"{tr('total_cost')} {usd(total_usd)}")
        if run.get("offline") or cost.get("local_api_cost_usd") == 0 \
                or cost.get("local_zero"):
            cost_parts.append(tr("local_free"))

        def mb(key_mb, key_gb):
            n = fnum(cost.get(key_mb))
            if n is None:
                gb = fnum(cost.get(key_gb))
                if gb is not None:
                    n = gb * 1024.0
            return n

        vram = mb("peak_vram_mb", "peak_vram_gb")
        if vram is not None:
            cost_parts.append(f"{tr('peak_vram')} {vram:.0f} MB")
        ram = mb("peak_ram_mb", "peak_ram_gb")
        if ram is not None:
            cost_parts.append(f"{tr('peak_ram')} {ram:.0f} MB")
        if cost_parts:
            lines.append(f"  {tr('label_cost')}: " + " · ".join(cost_parts))

        for tk in (run.get("task_results") or run.get("tasks") or []):
            if not isinstance(tk, dict):
                continue

            def mark(value):
                if value is True:
                    return "\u2713"
                if value is False:
                    return "\u2717"
                return "\u00b7"

            final_ok = tk.get("final_ok", tk.get("final_solved"))
            first_ok = tk.get("first_pass_ok", tk.get("first_pass_solved"))
            title = str(tk.get("title") or tk.get("id") or "?")
            lines.append(f"    {mark(first_ok)}{mark(final_ok)} {title}")
            grader = tk.get("grader") if isinstance(tk.get("grader"), dict) \
                else tk
            checks = (grader or {}).get("checks") or []
            if checks:
                ok_n = sum(1 for c in checks if isinstance(c, dict)
                           and (c.get("passed") is True or c.get("ok") is True))
                named = [c for c in checks if isinstance(c, dict)]
                if named:
                    lines.append(f"      {tr('checks')}: {ok_n}/{len(named)}")
        return lines

    # --- real-world vs advertised cost benchmark (WP-9804) ------------------
    def _bench_cost_module(self):
        """Lazy import of the cost benchmark engine, or None when unavailable."""
        mods = []
        try:
            from .. import economy_benchmark as eb
            mods.append(eb)
        except Exception:
            pass
        try:
            from .. import bench_cost as bc
            mods.append(bc)
        except Exception:
            pass
        names = ("run_cost_benchmark", "run_cost_benchmark_report",
                 "run_cost_report", "render_cost_benchmark_report")
        for mod in mods:
            if any(callable(getattr(mod, name, None)) for name in names):
                return mod
        return mods[0] if mods else None

    def _bench_cost_default_fixture(self, module) -> str:
        """Best-effort discovery of the deterministic default fixture id."""
        for attr in ("list_cost_fixtures", "cost_fixtures", "list_fixtures",
                     "COST_FIXTURES"):
            val = getattr(module, attr, None)
            if callable(val):
                try:
                    val = val()
                except Exception:
                    continue
            if isinstance(val, dict) and val:
                return str(next(iter(val.keys())))
            if isinstance(val, (list, tuple)) and val:
                first = val[0]
                if isinstance(first, str) and first.strip():
                    return first.strip()
                if isinstance(first, dict):
                    for key in ("id", "fixture", "name"):
                        if first.get(key):
                            return str(first[key])
        for attr in ("DEFAULT_COST_FIXTURE", "DEFAULT_FIXTURE_ID",
                     "DEFAULT_FIXTURE"):
            val = getattr(module, attr, None)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return "cache_read_dominance"

    def _bench_cost_invoke(self, module, fn, profile: str, fixture: str):
        """Call the engine's cost-run helper with signature-filtered kwargs.

        Only the offline deterministic fixture path is ever requested:
        ``allow_hosted`` is always False and no cost cap/live network path is
        enabled from the TUI."""
        import inspect
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return fn(profile=profile or "",
                      fixture=fixture or None,
                      allow_hosted=False, max_cost=None), fixture
        params = sig.parameters
        has_var_kw = any(p.kind == p.VAR_KEYWORD for p in params.values())

        def accepts(name):
            return name in params or has_var_kw

        kwargs: dict = {}
        fixture_used = fixture or ""
        if accepts("profile"):
            kwargs["profile"] = profile or ""
        if accepts("cfg"):
            kwargs["cfg"] = self.cfg
        if accepts("root"):
            kwargs["root"] = self.root
        if accepts("allow_hosted"):
            kwargs["allow_hosted"] = False
        if accepts("max_cost"):
            kwargs["max_cost"] = None
        fixture_names = [n for n in ("fixture", "fixture_id", "fixture_name")
                         if n in params]
        if fixture:
            if fixture_names:
                kwargs[fixture_names[0]] = fixture
            elif has_var_kw:
                kwargs["fixture"] = fixture
        else:
            required = [n for n in fixture_names
                        if params[n].default is inspect.Parameter.empty]
            if required:
                fixture_used = self._bench_cost_default_fixture(module)
                kwargs[required[0]] = fixture_used
        for name, param in params.items():
            if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                continue
            if param.default is not param.empty or name in kwargs:
                continue
            if name in ("profile", "profile_name"):
                kwargs[name] = profile or ""
            elif name in ("fixture", "fixture_id", "fixture_name"):
                fixture_used = fixture_used or self._bench_cost_default_fixture(module)
                kwargs[name] = fixture_used
            elif name in ("cfg", "config"):
                kwargs[name] = self.cfg
            elif name == "root":
                kwargs[name] = self.root
        pos_args = []
        for name, param in params.items():
            if param.kind == param.POSITIONAL_ONLY and name in kwargs:
                pos_args.append(kwargs.pop(name))
        return fn(*pos_args, **kwargs), fixture_used

    @staticmethod
    def _bench_cost_lines(report: dict, tr, fixture: str, profile: str) -> list[str]:
        """Readable TUI summary: advertised vs effective, tokens, drivers, ledger."""
        def fnum(value):
            if isinstance(value, bool):
                return None
            try:
                n = float(value)
            except (TypeError, ValueError):
                return None
            return n if math.isfinite(n) else None

        def usd(value):
            n = fnum(value)
            if n is None:
                return "?"
            if n == 0:
                return "$0.00"
            return f"${n:.6f}" if abs(n) < 0.01 else (
                f"${n:.4f}" if abs(n) < 1 else f"${n:.2f}")

        def pct(value):
            n = fnum(value)
            if n is None:
                return "?"
            return f"{(n * 100 if n <= 1 else n):.1f}%"

        def mult(value):
            n = fnum(value)
            return "?" if n is None else f"{n:.2f}x"

        def count(value):
            n = fnum(value)
            if n is None:
                return "?"
            return str(int(n)) if n == int(n) else f"{n:.2f}"

        summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
        workloads = report.get("workloads") if isinstance(report.get("workloads"), list) else []
        rates = (report.get("advertised_list_rates")
                 if isinstance(report.get("advertised_list_rates"), dict) else {})
        tokens = summary.get("token_breakdown")
        if not isinstance(tokens, dict):
            tokens = report.get("token_breakdown")
        if not isinstance(tokens, dict):
            tokens = {}

        lines = [tr("header"), "  " + tr("label")]
        kind = ""
        if isinstance(report.get("simulated"), bool):
            kind = tr("simulated") if report["simulated"] else tr("measured")
        lines.append("  " + tr(
            "fixture_line",
            fixture=str(report.get("fixture") or fixture or "?"),
            profile=str(report.get("profile") or profile or "default"),
            model=str(report.get("model") or "?")))
        if kind:
            lines.append("  " + tr("mode_line", kind=kind))

        advertised_total = fnum(summary.get("advertised_expectation_usd"))
        if advertised_total is None:
            advertised_parts = [fnum(w.get("advertised_expectation_usd"))
                                for w in workloads if isinstance(w, dict)]
            advertised_parts = [x for x in advertised_parts if x is not None]
            if advertised_parts:
                advertised_total = sum(advertised_parts)
        lines.append("  " + tr(
            "advertised_vs_effective",
            advertised=usd(advertised_total),
            actual=usd(summary.get("total_spend_usd")),
            multiplier=mult(summary.get("effective_cost_multiplier")),
            cache=pct(summary.get("cache_hit_ratio")),
            retry=usd(summary.get("retry_overhead_usd"))))
        lines.append("  " + tr(
            "summary_line",
            total=usd(summary.get("total_spend_usd")),
            per_task=usd(summary.get("effective_cost_per_verified_task")),
            verified=count(summary.get("verified_tasks")),
            multiplier=mult(summary.get("effective_cost_multiplier")),
            cache=pct(summary.get("cache_hit_ratio")),
            retry=usd(summary.get("retry_overhead_usd"))))
        lines.append("  " + tr(
            "tokens_line",
            fresh_input=count(tokens.get("fresh_input")),
            cache_read=count(tokens.get("cache_read")),
            cache_write=count(tokens.get("cache_write")),
            visible_output=count(tokens.get("visible_output")),
            reasoning=count(tokens.get("reasoning"))))
        if rates:
            lines.append("  " + tr(
                "rates_line",
                input=usd(rates.get("input_per_mtok")),
                output=usd(rates.get("output_per_mtok")),
                cached=usd(rates.get("cached_per_mtok")),
                cache_write=usd(rates.get("cache_write_per_mtok")),
                reasoning=usd(rates.get("reasoning_per_mtok"))))

        if workloads:
            lines.append(tr("workloads_heading"))
        for w in workloads:
            if not isinstance(w, dict):
                continue
            verified = (tr("verified_yes") if w.get("verified") is True
                        else tr("verified_no") if w.get("verified") is False
                        else "?")
            lines.append("  " + tr(
                "workload_line",
                title=str(w.get("title") or w.get("task_id") or w.get("id") or "?"),
                id=str(w.get("task_id") or w.get("id") or "?"),
                verified=verified,
                advertised=usd(w.get("advertised_expectation_usd")),
                actual=usd(w.get("total_spend_usd")),
                multiplier=mult(w.get("effective_cost_multiplier")),
                cache=pct(w.get("cache_hit_ratio")),
                retry=usd(w.get("retry_overhead_usd"))))

        raw_drivers = summary.get("hidden_drivers")
        if not isinstance(raw_drivers, list):
            raw_drivers = report.get("hidden_drivers")
        if not isinstance(raw_drivers, list):
            raw_drivers = []
        if not raw_drivers:
            for w in workloads:
                if isinstance(w, dict) and isinstance(w.get("hidden_drivers"), list):
                    raw_drivers = raw_drivers + list(w["hidden_drivers"])
        drivers = []
        seen = set()
        for raw in raw_drivers:
            if isinstance(raw, str):
                d = {"id": raw, "severity": "info", "title": raw, "detail": ""}
            elif isinstance(raw, dict):
                d = {
                    "id": str(raw.get("id") or raw.get("driver") or ""),
                    "severity": str(raw.get("severity") or raw.get("level") or "info"),
                    "title": str(raw.get("title") or raw.get("label") or ""),
                    "detail": str(raw.get("detail") or raw.get("description") or ""),
                }
            else:
                continue
            key = (d["id"], d["title"], d["severity"])
            if key in seen:
                continue
            seen.add(key)
            drivers.append(d)
        lines.append(tr("drivers_heading"))
        if not drivers:
            lines.append("  " + tr("drivers_none"))
        for d in drivers:
            title = d["title"] or d["id"] or tr("unknown")
            lines.append("  " + tr(
                "driver_line", severity=d["severity"].upper(),
                title=title, id=d["id"] or "-", detail=d["detail"] or ""))

        lines.append(tr("reconciliation_heading"))
        rec = summary.get("ledger_reconciliation")
        if isinstance(rec, dict) and rec:
            values = dict(
                ledger=usd(rec.get("ledger_total_usd")),
                computed=usd(rec.get("computed_total_usd")),
                receipts=count(rec.get("receipt_count")),
                root=str(rec.get("root_task_id") or "?"))
            key = ("recon_ok" if rec.get("reconciled") is True
                   else "recon_bad" if rec.get("reconciled") is False
                   else "recon_missing")
            lines.append("  " + (tr(key, **values) if key != "recon_missing"
                                 else tr("recon_missing")))
        else:
            lines.append("  " + tr("recon_missing"))
        return lines

    def _bench_cost_command(self, tokens: list[str]) -> None:
        """/bench cost [fixture] [--fixture NAME] [--profile NAME] [--format text|json].

        Deterministic loopback fixture only: never enables hosted calls and
        never touches the network."""
        lang = self.lang
        tr = lambda key, **kw: i18n.t(f"tui.bench_cost.{key}", lang=lang, **kw)  # noqa: E731
        fixture = ""
        profile = ""
        fmt = "text"
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--fixture" and i + 1 < len(tokens):
                fixture = tokens[i + 1]
                i += 2
            elif tok.startswith("--fixture="):
                fixture = tok.split("=", 1)[1]
                i += 1
            elif tok == "--profile" and i + 1 < len(tokens):
                profile = tokens[i + 1]
                i += 2
            elif tok.startswith("--profile="):
                profile = tok.split("=", 1)[1]
                i += 1
            elif tok == "--format" and i + 1 < len(tokens):
                fmt = tokens[i + 1].lower()
                i += 2
            elif tok.startswith("--format="):
                fmt = tok.split("=", 1)[1].lower()
                i += 1
            elif tok in ("--allow-hosted", "--max-cost"):
                # Never enable hosted calls from the TUI cost summary.
                if tok == "--max-cost" and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            elif tok.startswith("--"):
                i += 1
            else:
                if not fixture:
                    fixture = tok
                i += 1
        if fmt not in ("text", "json"):
            self._append(tr("usage"), "error")
            return

        module = self._bench_cost_module()
        run_fn = None
        if module is not None:
            for name in ("run_cost_benchmark", "run_cost_benchmark_report",
                         "run_cost_report", "cost_benchmark"):
                fn = getattr(module, name, None)
                if callable(fn):
                    run_fn = fn
                    break
        if module is None or run_fn is None:
            self._append(tr("unavailable"), "error")
            return
        # Only forward an explicit --profile. With no explicit profile, leave
        # it empty so the backend runs the deterministic offline replay even
        # when the configured active profile happens to be hosted.
        try:
            result, fixture_used = self._bench_cost_invoke(
                module, run_fn, profile, fixture)
        except Exception as exc:
            self._append(f"ERROR: {exc}", "error")
            return
        report = result
        if isinstance(result, dict):
            if result.get("refused") or result.get("ok") is False:
                detail = str(result.get("detail")
                             or (result.get("guard") or {}).get("reason")
                             or tr("unknown"))
                self._append(tr("refused", detail=detail), "error")
                return
            if isinstance(result.get("report"), dict):
                report = result["report"]
            elif isinstance(result.get("cost_benchmark"), dict):
                report = result["cost_benchmark"]
        if not isinstance(report, dict):
            self._append(tr("summary_missing"), "error")
            return
        self._bench_cost_last = report
        if fmt == "json":
            self._append(json.dumps(report, indent=2, ensure_ascii=False,
                                    default=str), "system")
            return
        self._append("\n".join(self._bench_cost_lines(
            report, tr, fixture_used, profile)), "system")

    def _bench_command(self, arg: str) -> None:
        """/bench intelligence — offline Ability/Speed/Cost summary.

        Bare `/bench intelligence` only reads the backend module's task
        catalog and the guard (zero model calls). A live run requires the
        explicit ``--run`` flag; hosted profiles additionally require
        ``--allow-hosted`` AND a finite ``--max-cost`` cap, and are refused
        with zero API calls otherwise. ``/bench cost`` prints the deterministic
        real-world vs. advertised cost benchmark summary with zero network."""
        lang = self.lang
        tr = lambda key, **kw: i18n.t(f"tui.bench.{key}", lang=lang, **kw)  # noqa: E731
        tokens = str(arg or "").split()
        sub = tokens[0].lower() if tokens else ""
        if sub in ("cost", "costs", "c"):
            self._bench_cost_command(tokens[1:])
            return
        if sub not in ("intelligence", "int", "i"):
            self._append(tr("usage"), "system")
            return
        flags = self._bench_intel_flags(tokens[1:])

        bi = self._bench_intel_module()
        lines = [tr("header")]
        tasks: list = []
        guard: dict = {}
        if bi is not None:
            try:
                tasks = list(bi.list_intelligence_tasks() or [])
            except Exception:
                tasks = []
            try:
                guard = dict(bi.guard_info(
                    self.cfg,
                    str(getattr(self.cfg, "active_profile", "") or "")) or {})
            except Exception:
                guard = {}
        if tasks or guard:
            lines.append(tr("tasks_line", n=len(tasks)))
            if guard.get("default_max_cost") is not None:
                try:
                    lines.append(tr("cap_line",
                                    cost=f"{float(guard['default_max_cost']):.2f}"))
                except (TypeError, ValueError):
                    pass
        else:
            lines.append(tr("unavailable"))
        last = getattr(self, "_bench_intel_last", None)
        if isinstance(last, dict) and (last.get("ability")
                                       or last.get("task_results")):
            lines.extend(self._bench_intel_scorecard_lines(last, tr))
        else:
            lines.append(tr("no_run"))
        lines.append(tr("guard"))

        if not flags["run"]:
            self._append("\n".join(lines), "system")
            return

        # --- explicit live run (--run): guard BEFORE anything is called -----
        if bi is None or not hasattr(bi, "run_intelligence_benchmark"):
            lines.append(tr("unavailable"))
            self._append("\n".join(lines), "system")
            return
        profile = flags["profile"] or str(
            getattr(self.cfg, "active_profile", "") or "")
        hosted = self._bench_intel_hosted(bi, profile)
        max_cost = flags["max_cost"]
        if hosted and not (flags["allow_hosted"] and max_cost is not None
                           and math.isfinite(max_cost) and max_cost > 0):
            self._append(tr("refused_hosted", profile=profile or "default"),
                         "error")
            return
        if flags["tasks"]:
            try:
                bi.normalize_task_ids(flags["tasks"])
            except ValueError as exc:
                self._append(f"ERROR: {exc}", "error")
                return
        cap = max_cost if (max_cost is not None and math.isfinite(max_cost)
                           and max_cost > 0) else None

        def work():
            def log(line) -> None:
                text = str(line or "").strip()
                if text:
                    self._append("[bench] " + text, "system")

            try:
                result = bi.run_intelligence_benchmark(
                    profile=flags["profile"],
                    tasks=flags["tasks"] or None,
                    cfg=self.cfg, root=self.root,
                    allow_hosted=flags["allow_hosted"], max_cost=cap,
                    log=log)
            except Exception as exc:
                self._append(f"ERROR: {exc}", "error")
                return
            if not isinstance(result, dict):
                self._append(tr("unavailable"), "error")
                return
            self._bench_intel_last = result
            if result.get("refused") or result.get("ok") is False:
                reason = str(result.get("detail")
                             or (result.get("guard") or {}).get("reason")
                             or "?")
                self._append(tr("refused", detail=reason), "error")
                return
            out = [tr("run_done")]
            out.extend(self._bench_intel_scorecard_lines(result, tr))
            self._append("\n".join(out), "system")

        self._append(tr("started", profile=profile or "default"), "system")
        # The run can take minutes; keep the UI responsive on the cancellable
        # worker thread (WP-9107 helper).
        self._run_heavy(work)

    # --- images ------------------------------------------------------------
    def _resolve_attach_image_path(self, raw_path: str) -> Path:
        """Resolve an image path for /attach or @image.png: relative paths stay
        inside project root via `security.resolve_safe_path`; an explicitly
        typed existing absolute path is allowed directly."""
        cleaned = str(raw_path or "").strip().strip('"').strip("'")
        if not cleaned:
            raise ValueError(i18n.t("tui.attach.usage", lang=self.lang))
        expanded = Path(cleaned).expanduser()
        if expanded.is_absolute():
            if not expanded.exists():
                raise FileNotFoundError(f"Image file not found: {expanded}")
            return expanded.resolve()
        return security.resolve_safe_path(self.root, cleaned)

    def _attach_command(self, arg: str) -> None:
        """`/attach [PATH | list | clear]` — stage images for the next task."""
        from .. import imagegen

        sub = str(arg or "").strip()
        low = sub.lower()
        if not sub or low == "list":
            if not self.pending_images:
                self._append(i18n.t("tui.attach.empty", lang=self.lang), "system")
                return
            lines = [i18n.t("tui.attach.list_header", lang=self.lang,
                            n=len(self.pending_images))]
            for idx_i, img in enumerate(self.pending_images, 1):
                dims = (f"{img.get('width', 0)}x{img.get('height', 0)}"
                        if img.get("width") and img.get("height") else "?")
                kb = max(1, int(img.get("bytes", 0)) // 1024)
                lines.append(
                    f"  {idx_i}. {img.get('name', 'image')} "
                    f"({img.get('mime', '')}, {dims}, {kb} KB)"
                )
            self._append("\n".join(lines), "system")
            return
        if low == "clear":
            n = len(self.pending_images)
            self.pending_images.clear()
            self._append(i18n.t("tui.attach.cleared", lang=self.lang, n=n),
                         "receipt")
            self._dirty = True
            return
        if len(self.pending_images) >= imagegen.MAX_IMAGE_ATTACHMENTS:
            self._append(
                i18n.t("tui.attach.limit", lang=self.lang,
                       max=imagegen.MAX_IMAGE_ATTACHMENTS),
                "error",
            )
            return
        try:
            path = self._resolve_attach_image_path(sub)
            item = imagegen.load_image_attachment(path)
        except (OSError, ValueError, security.SecurityError) as exc:
            self._append(f"ERROR: {exc}", "error")
            return
        self.pending_images.append(item)
        dims = (f"{item['width']}x{item['height']}"
                if item.get("width") and item.get("height") else "?")
        self._append(
            i18n.t("tui.attach.added", lang=self.lang,
                   name=item["name"], dims=dims,
                   n=len(self.pending_images)),
            "receipt",
        )
        self._dirty = True

    def _collect_task_images(self, task: str) -> list[dict]:
        """Combine staged `pending_images` with any `@path/to/image.<ext>`
        references found in `task`."""
        from .. import imagegen

        images = list(self.pending_images)
        seen = {(img.get("name"), img.get("bytes")) for img in images}
        for match in self._PROMPT_IMAGE_REF_RE.finditer(task or ""):
            if len(images) >= imagegen.MAX_IMAGE_ATTACHMENTS:
                break
            ref = match.group(1)
            try:
                path = self._resolve_attach_image_path(ref)
                item = imagegen.load_image_attachment(path)
            except (OSError, ValueError, security.SecurityError):
                continue
            key = (item.get("name"), item.get("bytes"))
            if key not in seen:
                seen.add(key)
                images.append(item)
        return images

    def _image_command(self, arg: str) -> None:
        """`/image PROMPT [--out FILE] [--size WxH] [--steps N] [--seed N]
        [--cfg-scale F] [--negative TEXT] [--profile NAME]`."""
        import shlex
        from .. import imagegen

        raw = str(arg or "").strip()
        if not raw:
            self._append(i18n.t("tui.image.usage", lang=self.lang), "error")
            return
        try:
            tokens = shlex.split(raw)
        except ValueError:
            tokens = raw.split()

        out: str | None = None
        size = ""
        steps = 0
        cfg_scale: float | None = None
        seed: int | None = None
        negative = ""
        profile: str | None = None
        prompt_parts: list[str] = []

        i = 0
        while i < len(tokens):
            tok = tokens[i]
            flag = ""
            val: str | None = None
            if tok.startswith("--") and "=" in tok:
                flag, val = tok.split("=", 1)
            elif tok in ("--out", "--size", "--steps", "--cfg-scale",
                         "--seed", "--negative", "--profile"):
                flag = tok
                if i + 1 < len(tokens):
                    val = tokens[i + 1]
                    i += 1
            if flag == "--out" and val is not None:
                out = val
            elif flag == "--size" and val is not None:
                size = val
            elif flag == "--steps" and val is not None:
                try:
                    steps = int(val)
                except ValueError:
                    pass
            elif flag == "--cfg-scale" and val is not None:
                try:
                    cfg_scale = float(val)
                except ValueError:
                    pass
            elif flag == "--seed" and val is not None:
                try:
                    seed = int(val)
                except ValueError:
                    pass
            elif flag == "--negative" and val is not None:
                negative = val
            elif flag == "--profile" and val is not None:
                profile = val
            else:
                prompt_parts.append(tok)
            i += 1

        prompt = " ".join(prompt_parts).strip()
        if not prompt:
            self._append(i18n.t("tui.image.usage", lang=self.lang), "error")
            return

        self._append(
            i18n.t("tui.image.generating", lang=self.lang, prompt=prompt[:80]),
            "system",
        )
        def work():
            return imagegen.generate_image(
                self.cfg, prompt,
                output_path=out,
                size=size,
                steps=steps,
                cfg_scale=cfg_scale,
                seed=seed,
                negative_prompt=negative,
                profile=profile,
                root=self.root,
            )

        def on_done(holder):
            err = holder.get("error")
            if err is not None:
                if not isinstance(err, KeyboardInterrupt):
                    self._append(
                        i18n.t("tui.image.error", lang=self.lang,
                               message=str(err)),
                        "error",
                    )
                return
            res = holder.get("result") or {}
            rel = str(res.get("rel_path") or res.get("path") or "")
            dims = (f"{res['width']}x{res['height']}"
                    if res.get("width") and res.get("height")
                    else str(res.get("format") or ""))
            elapsed = f"{float(res.get('elapsed_s') or 0.0):.2f}s"
            model = str(res.get("model") or "")
            self._append(
                i18n.t("tui.image.saved", lang=self.lang,
                       path=rel, dims=dims, elapsed=elapsed, model=model),
                "receipt",
            )
            if rel and rel not in self.modified:
                self.modified.append(rel)

        self._dispatch_task(work, on_done)

    # --- unified chat routing (WP-8007) ------------------------------------
    def _chat_mode_command(self, arg: str = "") -> None:
        """`/chat-mode [auto-route|ask|task|auto|plan]`: show/cycle the pill."""
        text = str(arg or "").strip().lower()
        if not text or text == "show":
            self._append(f"chat mode: {self.chat_mode}", "system")
            return
        if text not in ("auto-route", "ask", "task", "auto", "plan"):
            self._append("Usage: /chat-mode [auto-route|ask|task|auto|plan]",
                         "error")
            return
        self.chat_mode = text
        self._append(f"chat mode = {text}", "system")
        self._dirty = True

    @staticmethod
    def _route_ascii_badge(decision) -> str:
        return {"ask": "[Ask]", "task": "[Task]", "auto": "[Auto]",
                "plan": "[Plan]"}.get(decision.resolved_route, "[Ask]")

    def _route_escalation_allowed(self, decision, prompt: str = "") -> bool:
        """Enforce permission_mode before an ask -> task/auto turn."""
        if not decision.escalation_required:
            return True
        preview = str(prompt or self._last_sent_input or "")[:240]
        try:
            from .. import policy as policy_mod
            engine = policy_mod.PolicyEngine(self.cfg, root=self.root)
            verdict = engine.evaluate_escalation(
                from_route="ask", to_route=decision.resolved_route,
                prompt_preview=preview)
        except Exception:
            self._append(
                "route guard unavailable; refusing the mutating turn", "error")
            return False
        if verdict.decision == "deny":
            self._append(
                "route blocked by permission mode: " + verdict.reason, "error")
            return False
        if verdict.decision == "ask":
            if not self.interactive:
                self._append(
                    "route escalation needs confirmation; refused in "
                    "non-interactive mode", "error")
                return False
            allowed, message = security.request_permission(
                security.CAT_MODE_ESCALATION,
                "Unified chat: switch from read-only Q&A to edits",
                detail=preview,
                risk_level="medium", reason=verdict.reason,
                key="unified_chat_escalation",
                project_root=str(self.root))
            if not allowed:
                self._append(
                    "route escalation denied: " + str(message or verdict.reason),
                    "error")
                return False
        return True

    def _route_plain_text(self, text: str) -> None:
        """Route one plain-text prompt through the size-agnostic intent router."""
        from .. import intent_router
        decision = intent_router.route_intent(
            text, self.root, self.cfg, pinned_mode=self.chat_mode,
            previous_route=self._last_route)
        self._append(
            f"{self._route_ascii_badge(decision)} {decision.badge_label}",
            "receipt")
        if not self._route_escalation_allowed(decision, text):
            self._dirty = True
            self._redraw(force=True)
            return
        self._last_route = decision.resolved_route
        try:
            self.cfg._last_intent_route = decision.resolved_route
            self.cfg._last_intent_badge = decision.badge_label
        except Exception:
            pass
        if decision.resolved_route == "task":
            self.run_task(text)
        elif decision.resolved_route == "auto":
            self.run_auto(text)
        elif decision.resolved_route == "plan":
            self.show_plan(text)
        else:
            self.run_ask(text)

    def _guard_direct_escalation(self, prompt: str, target_route: str) -> bool:
        """Guard direct run_task/run_auto entrypoints after an ask turn."""
        if self._last_route != "ask":
            return True
        from .. import intent_router
        decision = intent_router.route_intent(
            prompt, self.root, self.cfg,
            pinned_mode=target_route, previous_route="ask")
        if not self._route_escalation_allowed(decision, prompt):
            self._dirty = True
            self._redraw(force=True)
            return False
        self._last_route = decision.resolved_route
        try:
            self.cfg._last_intent_route = decision.resolved_route
            self.cfg._last_intent_badge = decision.badge_label
        except Exception:
            pass
        return True

    # --- cancellable worker helper for heavy slash commands (WP-9107) ------
    def _run_heavy(self, work) -> None:
        """Run a heavy slash-command body on the cancellable worker thread so
        the UI never freezes on a synchronous probe/upgrade/transcription, and
        surface a clean cancellation/error line (never a raw traceback)."""
        def on_done(holder):
            error = holder.get("error")
            if error is None:
                self._redraw(force=True)
                return
            cancelled = (isinstance(error, llm_mod.LLMError)
                         and getattr(error, "kind", "") == "cancelled")
            if isinstance(error, KeyboardInterrupt) or cancelled:
                self._emit_cancelled("stopped by user (the session stays open)")
            else:
                self._append(f"ERROR: {error}", "error")
            self._redraw(force=True)
        self._dispatch_task(work, on_done)

    def _worker_was_cancelled(self, error) -> bool:
        if isinstance(error, KeyboardInterrupt):
            return True
        if isinstance(error, llm_mod.LLMError) \
                and getattr(error, "kind", "") == "cancelled":
            return True
        ev = getattr(self, "_cancel_event", None)
        return bool(ev is not None and ev.is_set())

    # --- Q&A (gather tools may receive write approval) ----------------------
    def _finish_ask_checkpoint(self, pre, run_id, label, interrupted, mutations):
        """Claim only this turn's tool effects, never a whole-tree diff."""
        root = self.root
        pre_id = pre["id"]
        active = checkpoints_mod._peek_active_effect_run(root)
        if not active or active["checkpoint_id"] != pre_id:
            # A tool with its own checkpoint envelope already finalized it.
            return ""
        captured = checkpoints_mod._collapse_captured_effects(active)
        # Moves bypass fileio.write. Supplement capture only for paths the
        # successful gather tools recorded, not concurrent user edits.
        missing = set(mutations) - {e["path"] for e in captured}
        extra = []
        if missing:
            before = checkpoints_mod._checkpoint_snapshot_map(root, pre_id)
            after = dict(checkpoints_mod.iter_workspace_files(root))
            for rel in sorted(missing):
                old = before[rel].read_bytes() if rel in before else None
                new = after[rel].read_bytes() if rel in after else None
                if old != new:
                    extra.append({"path": rel, "before": old, "after": new})
        if not captured and not extra:
            # A denied or read-only question must not displace Undo, even
            # when the workspace had drifted before the question was asked.
            if pre.get("pre_run") and pre.get("root_task_id") == run_id:
                with checkpoints_mod._ckpt_index_lock(root):
                    if checkpoints_mod.head_id(root) == pre_id:
                        checkpoints_mod._clear_active_effect_run(root, pre_id)
                        checkpoints_mod.remove_checkpoint_entries(root, [pre_id])
                        if pre.get("parent_id"):
                            checkpoints_mod._set_head(root, pre["parent_id"])
                        checkpoints_mod.snapshot_manifest_path(root, pre_id).unlink(
                            missing_ok=True)
            return ""
        post = checkpoints_mod.create_checkpoint(
            root, label, parent_id=pre_id, require_complete=True,
            mode="cancelled" if interrupted else "task",
            root_task_id=run_id, task_id=run_id, run_id=run_id,
            acceptance_type="ask", accepted_effects=extra,
            metadata={"route": "ask"})
        return post["id"]

    def run_ask(self, question: str, *, plan: bool = False) -> None:
        """Answer in prose, checkpointing any approved gather-time edits."""
        if self._reject_busy("/ask"):
            return
        question = " ".join(str(question or "").split())
        if not question:
            self._append("Usage: /ask QUESTION", "error")
            return
        # TUI-03: stream live tokens by default; `--no-stream` opts out.
        no_stream = bool(re.search(r"(?:^|\s)--no-stream(?:\s|$)", question))
        if no_stream:
            question = re.sub(r"\s*--no-stream\b", "", question).strip()
        self._last_route = "ask"
        try:
            self.cfg._last_intent_route = "ask"
        except Exception:
            pass
        from .. import explain as explain_mod
        run_images = self._collect_task_images(question)
        if run_images:
            names = ", ".join(img.get("name", "image") for img in run_images)
            self._append(
                f"\u00bb {'/plan' if plan else '/ask'} {question}  "
                f"[\U0001f5bc {len(run_images)} img: {names}]", "user")
        else:
            self._append(f"\u00bb {'/plan' if plan else '/ask'} {question}", "user")
        user_turn_id = self._mirror_turn("user", question)
        if not self._security_outbound_guard(question):
            self._redraw(force=True)
            return
        conv_block = self._prepare_turn_context(current_turn_id=user_turn_id)
        if not conv_block and self.resume_context and not self._resume_ctx_from_store:
            if self.cfg is not None:
                try:
                    self.cfg._conversation_context = str(self.resume_context).strip()
                except Exception:
                    pass
            self.resume_context = ""
        # Clear staged images once the ask/plan turn is accepted for dispatch.
        if self.pending_images:
            self.pending_images.clear()
            self._dirty = True
        # WP-9107: paint an immediate status frame, then move the heavy
        # backend setup (evict, ensure, warmup) onto the worker so the UI
        # never freezes on the model/index handshake.
        self._redraw(force=True)
        post_id = ""

        def work():
            nonlocal post_id
            from ..loop.types import bind_agent_attempt

            self._evict_servers()
            client, agent, _idx = self._ensure_backend()
            self._sync_pins()
            self._refresh_warmup(client)
            cfg = self.cfg
            bind_agent_attempt(agent, cfg)
            cfg._task_mutations = []
            cfg._task_append_receipts = []
            run_id = f"ask_{user_turn_id or uuid.uuid4().hex}"
            label = f"Ask: {question[:200]}"
            pre = checkpoints_mod.acquire_pre_run_checkpoint(
                self.root, f"baseline before {label}", root_task_id=run_id,
                enabled=getattr(cfg, "checkpoints", True))
            interrupted = True
            try:
                answer = explain_mod.answer(
                    agent, question, verbose=False, stream=not no_stream,
                    **({"images": run_images} if run_images else {}))
                interrupted = self._worker_cancel_requested()
                return answer
            finally:
                # Stop may detach the worker before its last tool returns.
                # Finalize here, before releasing the workspace, not on_done.
                if pre:
                    post_id = self._finish_ask_checkpoint(
                        pre, run_id, label, interrupted, cfg._task_mutations)
                    if post_id:
                        self._link_turn_checkpoint(user_turn_id, pre["id"])
                        self._last_checkpoint = post_id

        def on_done(holder):
            if post_id:
                self.refresh_diff_pane()
            error = holder.get("error")
            if error is not None:
                if self._worker_was_cancelled(error):
                    self._emit_cancelled("stopped by user (the session stays open)")
                else:
                    self._append(f"ERROR: {error}", "error")
            else:
                answer = str(holder.get("result") or "").strip()
                if not answer:
                    answer = "The model finished without returning an answer."
                self._append(answer, "assistant", checkpoint_id=post_id)
            self._security_notice()
            self._report_run_telemetry(holder)
            self._sync_telemetry()
            self._redraw(force=True)

        self._dispatch_task(work, on_done)

    # --- tasks -------------------------------------------------------------
    def run_task(self, task: str) -> None:
        """Run one plain-text coding task, keeping the UI live while it runs."""
        if self._reject_busy("Task"):
            return
        if not self._guard_direct_escalation(str(task or ""), "task"):
            return
        self._last_route = "task"
        try:
            self.cfg._last_intent_route = "task"
        except Exception:
            pass
        self._context_override = None
        self._event_active = ""
        self._current_task_text = str(task or "")
        self._tests_not_run_flag = False
        self._tests_ran_flag = False
        run_images = self._collect_task_images(task)
        if run_images:
            names = ", ".join(img.get("name", "image") for img in run_images)
            self._append(f"\u00bb {task}  [\U0001f5bc {len(run_images)} img: {names}]",
                         "user")
        else:
            self._append(f"\u00bb {task}", "user")
        user_turn_id = self._mirror_turn("user", task)
        if not self._security_outbound_guard(task):
            self._redraw(force=True)
            return
        self._prepare_turn_context(current_turn_id=user_turn_id)
        # Clear staged images once the task is accepted for dispatch.
        self._retry_task = task
        if self.pending_images:
            self.pending_images.clear()
            self._dirty = True
        cfg = self.cfg
        self._append(
            f"running {'apply' if self.apply else 'dry run'} "
            f"on {cfg.model} ...", "system")
        # WP-9107: immediate status frame, then heavy backend setup on the
        # worker so the UI stays live.
        self._redraw(force=True)

        def work():
            self._evict_servers()
            client, agent, idx = self._ensure_backend()
            if agent is not None:
                # Interactive idle compaction: compact a conversation that sat
                # untouched for idle_compact_seconds (time.monotonic(), so wall
                # clock changes never matter), then stamp this task as activity.
                compact = getattr(agent, "idle_compact_if_due", None)
                mark = getattr(agent, "mark_activity", None)
                if callable(compact):
                    compact()
                if callable(mark):
                    mark()
            self._sync_pins()
            prompt = task
            if self.resume_context:
                if self._resume_ctx_from_store and getattr(cfg, "_conversation_context", ""):
                    self.resume_context = ""
                    self._resume_ctx_from_store = False
                else:
                    prompt = self.resume_context + "\n\nNEW TASK\n" + task
                    self.resume_context = ""
                    self._resume_ctx_from_store = False
            self._refresh_warmup(client)
            return loop.run_task(self.root, cfg, client, agent, idx, prompt,
                                 apply=self.apply,
                                 images=run_images or None)

        def on_done(holder):
            error = holder.get("error")
            if error is not None:
                if self._worker_was_cancelled(error):
                    self._emit_cancelled("stopped by user (the session stays open)")
                elif isinstance(error, llm_mod.LLMError):
                    self._append(f"ERROR: {error}", "error")
                else:
                    self._append(f"ERROR: {type(error).__name__}: {error}",
                                 "error")
                # WP-91104: a timeout stop gets the explicit human-readable
                # line ("Timed out after Xs waiting on model" / "Reached
                # max_task_seconds") plus the one-step Resume hint -- never an
                # opaque "cancelled".
                from .common import timeout_resume_hint, timeout_stop_notice
                timeout_line = timeout_stop_notice(str(error),
                                                   lang=self.lang)
                if timeout_line:
                    self._append(timeout_line, "system")
                    self._append(timeout_resume_hint(lang=self.lang),
                                 "system")
                # WP-9701 Slice 1B: a refusal that blocked BEFORE any network
                # dispatch gets the honest zeroed telemetry line + fix hint,
                # never a stale success-looking usage story.
                from .. import predispatch as predispatch_mod
                if predispatch_mod.is_predispatch_failure(error):
                    self._append(
                        predispatch_mod.telemetry_text(lang=self.lang), "error")
                    self._append(
                        i18n.t("tui.error.predispatch_hint",
                               lang=self.lang), "error")
                self._security_notice()
                self._report_run_telemetry(holder)
                self._redraw(force=True)
                return
            result = holder.get("result")
            if result is not None and not isinstance(result, int):
                if isinstance(result, dict):
                    pre_cp = str(result.get("pre_checkpoint_id") or "")
                    post_cp = str(result.get("checkpoint_id") or "")
                else:
                    pre_cp = str(getattr(result, "pre_checkpoint_id", "") or "")
                    post_cp = str(getattr(result, "checkpoint_id", "") or "")
                if pre_cp:
                    self._link_turn_checkpoint(user_turn_id, pre_cp)
                self._last_checkpoint = post_cp
                self._record_result(task, result, checkpoint_id=post_cp)
            else:
                self._record_result(task, result)
            self.refresh_diff_pane()
            self._security_notice()
            self._report_run_telemetry(holder)
            self._redraw(force=True)
            if (not holder.get("cancelled")
                    and not (self._cancel_event is not None
                             and self._cancel_event.is_set())):
                self._drain_prompt_queue()

        self._dispatch_task(work, on_done)

    def _auto_with_nudge(self, goal: str) -> None:
        """`/auto`: recommend single-pass Task mode for one-pass edits first.

        Interactive sessions get the recommendation and a [Y/n] question
        (default Yes, like the CLI nudge); headless/scripted sessions are
        never blocked on an answer -- they log a note and keep Auto.
        `/auto!` skips the check entirely."""
        goal = " ".join(str(goal or "").split())
        if not goal:
            self._append("Usage: /auto <goal>", "error")
            return
        verdict = loop.evaluate_mode_suitability(goal, self.root, "auto")
        if not verdict["mismatch"]:
            self.run_auto(goal)
            return
        self._append("\U0001f4a1 This request looks better suited for "
                     "single-pass Task mode than multi-step Auto mode:",
                     "system")
        self._append("   " + verdict["reason"], "system")
        if not self.interactive:
            self._append("note: continuing with Auto (non-interactive; "
                         "use /auto! to force, or type the task plainly "
                         "for one pass)", "system")
            self.run_auto(goal)
            return
        cue = personas_mod.persona_label(
            self.cfg, "permission_cue", "", lang=self.lang)
        question = (
            f"Run as a single-pass Task instead? \u2014 {cue} [Y/n]:"
            if cue
            else "Run as a single-pass Task instead? [Y/n]:"
        )
        self._set_banner(question)
        self._append(question, "activity")
        self._redraw(force=True)
        answer = self._read_answer_line()
        self.input_buf = ""
        self.cursor_pos = 0
        self._set_banner("")
        if (answer or "").strip().lower() in ("", "y", "yes"):
            self._append("running as a single-pass Task", "system")
            self.run_task(goal)
        else:
            self.run_auto(goal)

    def run_auto(self, goal: str) -> None:
        """`/auto`: generate or resume PLAN.md, then run the outer loop."""
        goal = " ".join(str(goal or "").split())
        if not goal:
            self._append("Usage: /auto <goal>", "error")
            return
        if not self._guard_direct_escalation(goal, "auto"):
            return
        self._last_route = "auto"
        try:
            self.cfg._last_intent_route = "auto"
        except Exception:
            pass
        cfg = self.cfg
        plan_path = self._plan_path()
        self._append(f"\u00bb /auto {goal}", "user")
        user_turn_id = self._mirror_turn("user", goal)
        if not self._security_outbound_guard(goal):
            self._redraw(force=True)
            return
        conv_block = self._prepare_turn_context(current_turn_id=user_turn_id)
        if not conv_block and self.resume_context and not self._resume_ctx_from_store:
            if self.cfg is not None:
                try:
                    self.cfg._conversation_context = str(self.resume_context).strip()
                except Exception:
                    pass
            self.resume_context = ""
        # WP-9107: immediate status frame, then heavy backend setup on the
        # worker so the UI stays live.
        self._redraw(force=True)
        run_cps: dict[str, str] = {}

        def work():
            try:
                run_cps["pre"] = str(checkpoints_mod.head_id(self.root) or "")
            except Exception:
                run_cps["pre"] = ""
            self._evict_servers()
            client, _agent, idx = self._ensure_backend()
            self._sync_pins()
            self._refresh_warmup(client)
            lines = loop.read_plan(plan_path)
            same_goal = not lines or loop.plan_matches_goal(plan_path, goal)
            reuse_plan = (bool(lines) and same_goal
                          and loop.next_task(lines) is not None)
            if lines and not same_goal:
                # TUI-05: `/auto! <new goal>` used to resume the PREVIOUS
                # goal's still-unchecked plan. A plan whose recorded goal is
                # a different ask is superseded: archive it (the old run stays
                # inspectable) and generate a fresh checklist for this goal.
                archived = loop.archive_plan(plan_path, self.root,
                                             reason="goal changed")
                note = ("new /auto goal: starting a fresh plan instead of "
                        "resuming the previous goal's")
                if archived is not None:
                    note += f" (archived to {archived})"
                self._append(note, "system")
                workspace.log_event(self.root, note, "INFO")
            if not reuse_plan:
                titles = loop.generate_tasks(
                    goal, roles_mod.client_for(cfg, "planner", client), cfg,
                    root=self.root)
                loop.write_plan(plan_path, goal, titles, generated=True)
                self._active_plan_path = plan_path
            self._append(f"plan: {plan_path}", "system")
            for box, text in self.plan_items():
                self._append(f"[{box}] {text}", "system")
            # TUI-03/CLI-04: `/auto!` is an explicit user-approved autonomous
            # loop, so a declared, safe project test command (package.json
            # scripts.test -> npm test, or pytest) is granted for the run.
            granted = loop.grant_auto_test_command(self.root, cfg)
            if granted:
                self._append(f"granted test command for the run: {granted}",
                             "system")
            rc = loop.run_loop(
                self.root, cfg, client, idx, plan_path, apply=self.apply,
                verify=cfg.auto_verify, repair_rounds=cfg.auto_repair_rounds,
                max_tasks=cfg.auto_max_tasks, max_minutes=cfg.auto_max_minutes,
                stop_on_fail=True, auto_install=cfg.auto_install_deps,
                goal=goal)
            try:
                run_cps["post"] = str(checkpoints_mod.head_id(self.root) or "")
            except Exception:
                run_cps["post"] = ""
            return rc

        def on_done(holder):
            error = holder.get("error")
            if error is not None:
                if self._worker_was_cancelled(error):
                    self._emit_cancelled("stopped by user (the session stays open)")
                else:
                    self._append(f"ERROR: {error}", "error")
            else:
                if run_cps.get("pre"):
                    self._link_turn_checkpoint(user_turn_id, run_cps["pre"])
                result = holder.get("result")
                if isinstance(result, int):
                    self._append(f"auto finished with exit code {result}",
                                 "system")
                self._append("auto loop finished", "system")
            self._security_notice()
            self._report_run_telemetry(holder)
            self._sync_telemetry()
            self._redraw(force=True)
            if (error is None
                    and not holder.get("cancelled")
                    and not (self._cancel_event is not None
                             and self._cancel_event.is_set())):
                self._drain_prompt_queue()

        self._dispatch_task(work, on_done)

    def run_goal(self, arg: str) -> None:
        """`/goal <condition>`: continuous loop with deterministic gates and a
        bounded budget (max_iterations, max_cost, max_minutes, stall cap)."""
        condition = " ".join(str(arg or "").split())
        if not condition:
            self._append("Usage: /goal <condition>", "error")
            return
        # TUI-10: `/goal` mutates through the autonomous loop, so after a
        # read-only Q&A turn the unified-chat escalation guard applies. A
        # headless denial must be loud and actionable -- never a silent
        # 2-iteration stall -- and `--yes`/`approval_policy="never"` are
        # honoured by the same PolicyEngine the loop uses.
        if self._last_route == "ask":
            verdict = None
            try:
                from .. import policy as policy_mod
                verdict = policy_mod.PolicyEngine(
                    self.cfg, root=self.root).evaluate_escalation(
                        from_route="ask", to_route="auto",
                        prompt_preview=condition[:240])
            except Exception:
                pass
            if verdict is not None and verdict.decision != "allow":
                if not self.interactive:
                    self._append(
                        "goal: mode_escalation denied in headless mode -- "
                        're-run with --yes or permission_mode="accept-edits"',
                        "error")
                    self._dirty = True
                    self._redraw(force=True)
                    return
                allowed, message = security.request_permission(
                    security.CAT_MODE_ESCALATION,
                    "Unified chat: switch from read-only Q&A to the /goal "
                    "loop",
                    detail=condition[:240], risk_level="medium",
                    reason=getattr(verdict, "reason", ""),
                    key="unified_chat_escalation",
                    project_root=str(self.root))
                if not allowed:
                    self._append(
                        "goal: escalation denied: "
                        + str(message or getattr(verdict, "reason", "")),
                        "error")
                    self._dirty = True
                    self._redraw(force=True)
                    return
        self._last_route = "goal"
        try:
            self.cfg._last_intent_route = "goal"
        except Exception:
            pass
        cfg = self.cfg
        self._append(f"\u00bb /goal {condition}", "user")
        user_turn_id = self._mirror_turn("user", condition)
        if not self._security_outbound_guard(condition):
            self._redraw(force=True)
            return
        conv_block = self._prepare_turn_context(current_turn_id=user_turn_id)
        if not conv_block and self.resume_context and not self._resume_ctx_from_store:
            if self.cfg is not None:
                try:
                    self.cfg._conversation_context = str(self.resume_context).strip()
                except Exception:
                    pass
            self.resume_context = ""
        # WP-9107: immediate status frame, then heavy backend setup on the
        # worker so the UI stays live.
        self._redraw(force=True)

        def work():
            from .. import goal_loop
            self._evict_servers()
            client, _agent, idx = self._ensure_backend()
            self._refresh_warmup(client)
            spec = goal_loop.GoalSpec(
                condition=condition,
                max_iterations=int(cfg.goal_max_iterations or 10),
                max_minutes=float(cfg.goal_max_minutes or 30.0),
                use_scout_verifier=True,
            )
            return goal_loop.run_goal_loop(self.root, cfg, client, idx, spec)

        def on_done(holder):
            error = holder.get("error")
            if error is not None:
                if self._worker_was_cancelled(error):
                    self._emit_cancelled("goal cancelled (the session stays open)")
                else:
                    self._append(f"ERROR: {error}", "error")
            else:
                result = holder.get("result")
                if result is not None:
                    verb = "met" if result.met else result.stop_reason
                    self._append(
                        f"goal: {verb} after {len(result.iterations)} iteration(s), "
                        f"${result.total_cost_usd:.4f}, {result.total_elapsed_s:.1f}s",
                        "system")
            self._security_notice()
            self._report_run_telemetry(holder)
            self._sync_telemetry()
            self._redraw(force=True)

        self._dispatch_task(work, on_done)

    def run_new(self, arg: str) -> None:
        """`/new DIR PROMPT`: scaffold a brand-new project, switching this
        session's active root into DIR BEFORE the first LLM call -- the same
        lifecycle as the GUI's New and `pdc new`. Complex scaffolding is
        auto-detected from the prompt (never a sticky toggle)."""
        from .. import scaffold

        parts = str(arg or "").strip().split(None, 1)
        if len(parts) < 2 or not parts[1].strip():
            self._append("Usage: /new <dir> <prompt>", "error")
            self._redraw(force=True)
            return
        target = Path(parts[0]).expanduser()
        if not target.is_absolute():
            default_dir = str(getattr(self.cfg, "default_projects_dir", "")
                              or "").strip()
            if default_dir and target.name == parts[0]:
                # A bare name opens into the configured projects folder.
                target = Path(default_dir).expanduser() / target
            else:
                target = self.root / target
        target = target.resolve()
        prompt = " ".join(parts[1].split())
        if not self._security_outbound_guard(prompt):
            self._redraw(force=True)
            return
        if target.is_dir():
            entries = sorted(p.name for p in target.iterdir()
                             if not scaffold.is_harness_owned(p.name))
            if entries:
                shown = ", ".join(entries[:8])
                more = f" (+{len(entries) - 8} more)" if len(entries) > 8 else ""
                self._append(f"ERROR: {target} is not empty ({shown}{more}). "
                             "New projects start in a fresh directory.",
                             "error")
                self._redraw(force=True)
                return
        target.mkdir(parents=True, exist_ok=True)
        # Switch the workspace FIRST: rebind the event log so every
        # llm_start/call of the build lands in the new project's session.
        try:
            if self._listener in self.elog.listeners:
                self.elog.listeners.remove(self._listener)
        except Exception:
            pass
        self.root = target
        self.elog = events_mod.get(target, self.cfg)
        try:
            self.elog.listeners.append(self._listener)
        except Exception:
            pass
        self._event_path = None
        self._event_offset = 0
        self._recent_events = {}
        self._init_event_tail()
        if self.client is not None:
            try:
                events_mod.attach(self.client, self.elog)
            except Exception:
                pass
        # Fresh session state: an empty index right now (0 files is valid),
        # rebuilt from disk once the scaffold has landed its files.
        self.agent = None
        self.modified = []
        self._security_notified.clear()
        self._reset_store_binding()
        try:
            workspace.ensure(target, self.cfg.manage_gitignore,
                             self.cfg.create_ignore_file)
            self.idx = index_mod.build([str(target)], self.cfg, client=None,
                                       root=target, summarise=False,
                                       verbose=False)
        except (SystemExit, Exception):
            self.idx = index_mod.Index(target, [])
        self._append(f"switched workspace to {target}", "system")
        client = self._ensure_client()
        cfg = self.cfg
        self._append(f"running new on {cfg.model} ...", "system")
        self._refresh_warmup(client)
        spec = scaffold.load_spec(prompt=prompt,
                                  max_chars=cfg.max_spec_chars)
        verify = cfg.auto_verify
        if verify and loop._task_named_tests(verify):
            cfg._tests_user_consent = True

        def work():
            return scaffold.run_new(
                target, cfg, client, spec, apply=True, verbose=True,
                complex=False, verify=verify,
                repair_rounds=cfg.auto_repair_rounds,
                max_tasks=cfg.auto_max_tasks,
                max_minutes=cfg.auto_max_minutes,
                auto_install=cfg.auto_install_deps,
                log_command="command: tui new")

        def on_done(holder):
            error = holder.get("error")
            if error is not None:
                if self._worker_was_cancelled(error):
                    self._emit_cancelled("stopped by user (the session stays open)")
                else:
                    self._append(f"ERROR: {error}", "error")
            else:
                code = holder.get("result")
                if code == 0:
                    self._append(f"Project created at {target}.", "system")
                else:
                    self._append(f"new finished with exit code {code}", "error")
            # Bring the session's index in line with what the scaffold wrote so
            # the next plain-text task sees every new file (the same refresh the
            # GUI runs after a New build).
            try:
                from types import SimpleNamespace
                from .. import cli as cli_mod
                base = index_mod.Index.load(target)
                if base is None:
                    base = self.idx if self.idx is not None \
                        else index_mod.Index(target, [])
                self.idx = cli_mod._refresh(
                    base, SimpleNamespace(paths=[str(target)]), cfg, target,
                    verbose=False)
            except (SystemExit, Exception):
                pass
            self.agent = None
            self._security_notice()
            self._report_run_telemetry(holder)
            self._sync_telemetry()
            self._redraw(force=True)

        self._dispatch_task(work, on_done)

    def show_plan(self, goal: str = "") -> None:
        goal = " ".join(str(goal or "").split())
        if not goal:
            self._show_plan_items()
            return
        self._append(f"\u00bb /plan {goal}", "user")
        self._mirror_turn("user", goal)
        previous_mode = str(getattr(self.cfg, "permission_mode", "ask")
                            or "ask")
        self._set_plan_mode(True)
        # WP-9107: /plan GOAL generates a plan through the planner LLM; run it
        # on the cancellable worker thread and restore the permission mode once
        # it finishes (success or failure).
        def work():
            self._write_goal_plan(goal)

        def on_done(_holder):
            self._restore_mode_after_plan(previous_mode)
            self._show_plan_items()

        self._dispatch_task(work, on_done)

    def _show_plan_items(self) -> None:
        """Append the active plan's checkbox items (or the empty hint)."""
        items = self.plan_items()
        if not items:
            self._append(i18n.t("tui.plan.none", lang=self.lang,
                                path=self._plan_path()), "system")
            return
        for box, text in items:
            self._append(f"[{box}] {text}", "system")

    def _write_goal_plan(self, goal: str) -> bool:
        """Generate a fresh plan file for `goal`. Items the previous plan
        already completed are dropped, so a new goal never replays finished
        scaffold work. False when the planner failed (already reported)."""
        self._evict_servers()
        client, _agent, _idx = self._ensure_backend()
        self._refresh_warmup(client)
        try:
            old_md = self._plan_path().read_text(encoding="utf-8")
        except OSError:
            old_md = ""
        try:
            titles = loop.generate_tasks(
                goal, roles_mod.client_for(self.cfg, "planner", client),
                self.cfg, root=self.root)
        except Exception as exc:
            self._append(i18n.t("tui.plan.failed", lang=self.lang,
                                error=exc), "error")
            return False
        done = _completed_plan_titles(old_md)
        kept = [t for t in titles if _plan_title_key(t) not in done]
        stamp = workspace.stamp()
        path = self.root / ".pedacito" / "plans" / f"{stamp}.md"
        suffix = 1
        while path.exists():
            path = self.root / ".pedacito" / "plans" / f"{stamp}-{suffix}.md"
            suffix += 1
        loop.write_plan(path, goal, kept, generated=True)
        self._active_plan_path = path
        new_md = path.read_text(encoding="utf-8")
        self._append(i18n.t("tui.plan.wrote", lang=self.lang,
                            path=path), "system")
        if len(kept) < len(titles):
            self._append(i18n.t("tui.plan.scaffold_dropped", lang=self.lang,
                                count=len(titles) - len(kept)), "system")
        diff = plan_mod.diff_plan_text(old_md, new_md)
        self._append(diff or i18n.t("tui.plan.diff_empty",
                                    lang=self.lang), "receipt")
        return True

    def _restore_mode_after_plan(self, previous: str) -> None:
        """`/plan GOAL` is a planning step: once it finishes, the permission
        mode from before it comes back. `/plan execute` never reaches here."""
        if str(getattr(self.cfg, "permission_mode", "ask") or "ask") != "plan":
            return
        restored = previous or "ask"
        self.cfg.permission_mode = restored
        self._append(i18n.t("tui.plan.restored", lang=self.lang,
                            mode=restored), "system")
        self._dirty = True
        self._redraw(force=True)

    def _set_plan_mode(self, enabled: bool) -> None:
        current = str(getattr(self.cfg, "permission_mode", "ask") or "ask")
        if enabled:
            if current != "plan":
                self._permission_mode_before_plan = current
                try:
                    self.cfg._permission_mode_before_plan = current
                except Exception:
                    pass
                self.cfg.permission_mode = "plan"
            key = "tui.plan.mode_on"
        else:
            if current == "plan":
                previous = (getattr(self, "_permission_mode_before_plan", "")
                            or getattr(self.cfg, "_permission_mode_before_plan", "")
                            or "ask")
                self.cfg.permission_mode = str(previous)
            key = "tui.plan.mode_off"
        self._append(i18n.t(key, lang=self.lang,
                            mode=getattr(self.cfg, "permission_mode", "ask")),
                     "system")
        self._dirty = True
        self._redraw(force=True)

    def _toggle_plan_mode(self) -> None:
        """Toggle between Plan Mode and the permission mode active before it."""
        enabled = str(getattr(self.cfg, "permission_mode", "ask")
                      or "ask").lower() != "plan"
        self._set_plan_mode(enabled)

    def _clear_plan(self) -> None:
        """`/plan clear`: archive and remove the active plan (U-05)."""
        path = self._plan_path()
        try:
            result = plan_mod.clear_plan(self.root, path, archive=True)
        except Exception as exc:
            self._append(i18n.t("tui.plan.clear_failed", lang=self.lang,
                                error=exc), "error")
            return
        self._active_plan_path = None
        if not result.get("cleared"):
            self._append(i18n.t("tui.plan.clear_missing", lang=self.lang,
                                path=path), "system")
            return
        if result.get("archived"):
            self._append(i18n.t("tui.plan.cleared_archived", lang=self.lang,
                                path=path, archive=result["archived"]),
                         "receipt")
        else:
            self._append(i18n.t("tui.plan.cleared", lang=self.lang,
                                path=path), "receipt")
        self._dirty = True
        self._redraw(force=True)

    def _execute_plan(self) -> None:
        path = self._plan_path()
        if not path.is_file():
            self._append(i18n.t("tui.plan.execute_missing", lang=self.lang,
                                path=path), "error")
            return
        if str(getattr(self.cfg, "permission_mode", "ask") or "ask") == "plan":
            self._set_plan_mode(False)
        self._append(i18n.t("tui.plan.execute_started", lang=self.lang,
                            path=path), "system")
        self._prepare_turn_context()
        cfg = self.cfg
        # WP-9107: immediate status frame, then heavy backend setup on the
        # worker so the UI stays live.
        self._redraw(force=True)

        def work():
            self._evict_servers()
            client, _agent, idx = self._ensure_backend()
            self._refresh_warmup(client)
            return loop.run_loop(
                self.root, cfg, client, idx, path, apply=self.apply,
                verify=str(getattr(cfg, "auto_verify", "") or ""),
                repair_rounds=int(getattr(cfg, "auto_repair_rounds", 2) or 2),
                max_tasks=int(getattr(cfg, "auto_max_tasks", 0) or 0),
                max_minutes=int(getattr(cfg, "auto_max_minutes", 0) or 0),
                stop_on_fail=True,
                auto_install=bool(getattr(cfg, "auto_install_deps", False)),
                goal=loop.read_plan_goal(path),
            )

        def on_done(holder):
            error = holder.get("error")
            if error is not None:
                cancelled = (isinstance(error, llm_mod.LLMError)
                             and getattr(error, "kind", "") == "cancelled")
                if isinstance(error, KeyboardInterrupt) or cancelled:
                    self._emit_cancelled(
                        "plan execute cancelled (the session stays open)")
                else:
                    self._append(f"ERROR: {error}", "error")
            else:
                self._append(i18n.t("tui.plan.execute_done", lang=self.lang,
                                    code=holder.get("result")), "system")
            self._sync_telemetry()
            self._redraw(force=True)

        self._dispatch_task(work, on_done)

    # --- project views -----------------------------------------------------
    def _index_for_view(self):
        """The loaded project index, read from disk when no task has built it."""
        if self.idx is not None:
            return self.idx
        try:
            return index_mod.Index.load(self.root)
        except Exception:
            return None

    def _symbol_count(self, n: int) -> str:
        key = "tui.map.symbol_one" if n == 1 else "tui.map.symbol_other"
        return i18n.t(key, lang=self.lang, n=n)

    def _map_command(self) -> None:
        """`/map`: indexed files with their top symbols; sensitive files hidden."""
        idx = self._index_for_view()
        if idx is None:
            self._append(i18n.t("tui.map.not_indexed", lang=self.lang), "system")
            return
        files = list(idx.files)
        visible = [f for f in files if not security.is_sensitive_path(f)]
        if not visible:
            self._append(i18n.t("tui.map.empty", lang=self.lang), "system")
            return
        allowed = set(visible)
        symbols: dict[str, list[str]] = {}
        for chunk in idx.chunks:
            rel = str(getattr(chunk, "file", "") or "")
            qual = str(getattr(chunk, "qualname", "") or "").strip()
            kind = str(getattr(chunk, "kind", "") or "")
            if (rel not in allowed or not qual or kind not in _MAP_SYMBOL_KINDS
                    or int(getattr(chunk, "part", 1) or 1) != 1):
                continue
            names = symbols.setdefault(rel, [])
            if qual not in names:
                names.append(qual)
        total = sum(len(names) for names in symbols.values())
        lines = [i18n.t("tui.map.title", lang=self.lang,
                        files=len(visible),
                        symbols=self._symbol_count(total))]
        for rel in visible[:_MAP_FILE_LIMIT]:
            names = symbols.get(rel, [])
            if not names:
                lines.append(i18n.t("tui.map.row_plain", lang=self.lang,
                                    file=rel))
                continue
            shown = ", ".join(names[:_MAP_SYMBOL_LIMIT])
            if len(names) > _MAP_SYMBOL_LIMIT:
                shown += f", +{len(names) - _MAP_SYMBOL_LIMIT}"
            lines.append(i18n.t("tui.map.row", lang=self.lang, file=rel,
                                count=self._symbol_count(len(names)),
                                symbols=shown))
        if len(visible) > _MAP_FILE_LIMIT:
            lines.append(i18n.t("tui.map.more", lang=self.lang,
                                n=len(visible) - _MAP_FILE_LIMIT))
        hidden = len(files) - len(visible)
        if hidden:
            lines.append(i18n.t("tui.map.hidden", lang=self.lang, n=hidden))
        self._append("\n".join(lines), "system")

    def _files_command(self) -> None:
        """`/files`: indexed files, plus counts of unindexed and hidden files."""
        idx = self._index_for_view()
        indexed = list(idx.files) if idx is not None else []
        try:
            workspace = select_mod._workspace_files(self.root, idx)
        except Exception:
            workspace = []
        indexed_set = set(indexed)
        known = indexed_set | set(workspace)
        hidden = sum(1 for f in known if security.is_sensitive_path(f))
        visible = [f for f in indexed if not security.is_sensitive_path(f)]
        skipped = sum(1 for f in workspace if f not in indexed_set
                      and not security.is_sensitive_path(f))
        if not visible:
            self._append(i18n.t("tui.files.none", lang=self.lang), "system")
            return
        lines = [i18n.t("tui.files.title", lang=self.lang, n=len(visible))]
        lines += visible[:_FILES_LIMIT]
        if len(visible) > _FILES_LIMIT:
            lines.append(i18n.t("tui.files.more", lang=self.lang,
                                n=len(visible) - _FILES_LIMIT))
        lines.append(i18n.t("tui.files.skipped", lang=self.lang, n=skipped))
        if hidden:
            lines.append(i18n.t("tui.files.hidden", lang=self.lang, n=hidden))
        self._append("\n".join(lines), "system")

    def _staged_hunks(self, state):
        """Resolve only proposals belonging to the selected session/worktree."""
        hunks = {}
        if self._control_remote:
            # Only the daemon can map a revised diff back to its stable ID.
            # An empty target list is authoritative too.
            for target in state.get("revision_targets") or ():
                path = target["file"]
                if security.is_sensitive_path(path):
                    continue
                source = f"review {target['review_id']} v{target['review_revision']}"
                hunks[target["hunk_id"]] = (path, target["revised"], source,
                                            target["base_revision"])
            return hunks

        from .. import review, session_store
        sid = state.get("session_id") or self._store_sid or self._active_session_id
        root = self.root
        try:
            with session_store.SessionStore(root, read_only=True) as store:
                pending = store.list_staged_reviews(sid, status="pending")
        except sqlite3.Error as exc:
            raise ValueError(f"Cannot inspect staged reviews: {exc}") from exc

        def add_local(hid, path, original, source):
            history = state["hunks"].get(hid, [])
            current = history[-1]["revised"] if history else original
            hunks[hid] = (path, current, source, len(history))

        for row in pending:
            if row["expires_at"] and row["expires_at"] <= time.time():
                continue
            for file in row["record"].get("files", []):
                path = file["rel"]
                if security.is_sensitive_path(path):
                    continue
                for hid, hunk in zip(file["hunk_ids"], file["hunks"]):
                    original = review._hunk_slice(
                        file["after_text"], hunk["b_start"], hunk["b_count"])
                    add_local(hid, path, original, f"review {row['review_id']} v{row['revision']}")
        if (root / ".git").exists():
            try:
                diffs = gitops.status_hunks(root)["hunks"]
            except gitops.GitOpsError as exc:
                raise ValueError(f"Cannot inspect Git index: {exc}") from exc
            for path, changes in diffs.items():
                if security.is_sensitive_path(path):
                    continue
                for patch in re.split(r"(?m)(?=^@@ -)", changes["staged"])[1:]:
                    hid = hashlib.sha256(f"{path}\0{patch}".encode()).hexdigest()[:32]
                    original = "\n".join(line[1:] for line in patch.splitlines()[1:]
                                         if line.startswith(("+", " ")))
                    add_local(hid, path, original, "Git index")
        return hunks

    def _show_staged_hunks(self, state):
        hunks = self._staged_hunks(state)
        if not hunks:
            self._append("No staged hunks in this session. Stage a review or Git change first.")
            return
        for hid, (path, current, source, base) in hunks.items():
            self._append(f"{path} · {source} · base {base}\n"
                         f"{safety.scrub(current)[:500] or '(deletion)'}\n"
                         f"/revise-hunk {hid} {base} REPLACEMENT")

    def _bind_staged_hunk(self, state, payload, *, explicit_control=False):
        # Revalidate local content IDs, but leave the submitted base and the
        # daemon's preimage from control_ui.command intact for owner validation.
        hid = payload["hunk_id"]
        staged = self._staged_hunks(state)
        target = staged.get(hid)
        if target is None:
            # Older daemon owners support named control-plane hunks without
            # a local review store. Preserve their explicit /control protocol,
            # but never fall back after a staged (content-derived) ID goes stale.
            if (explicit_control and self._control_remote and not staged
                    and not re.fullmatch("[0-9a-f]{32}", hid)):
                return
            raise ValueError("Unknown or stale staged hunk. Use /hunks to refresh.")
        path, current, _source, _base = target
        payload["file"] = path
        payload.setdefault("original", current)

    # --- WP-9621 owner-only cutover journeys ------------------------------
    def _cutover_text(self, key: str, fallback: str, **kw) -> str:
        value = i18n.t(key, lang=self.lang, **kw)
        if value == key:
            try:
                return fallback.format(**kw)
            except (KeyError, ValueError):
                return fallback
        return value

    def _cutover_authority(self, options: dict | None = None) -> dict:
        from .. import instance_paths
        from .. import rpc
        try:
            ident = str(instance_paths.current_identity().name or "")
        except Exception:
            ident = ""
        params = dict(options or {})
        params.setdefault("actor", "tui")
        return rpc.cutover_authority(params, self.cfg, ident)

    def _cutover_session_id(self) -> str:
        cfg = self.cfg
        stored = getattr(cfg, "_usage_lineage", None)
        stored = stored if isinstance(stored, dict) else {}
        for value in (
            getattr(self, "_store_sid", ""),
            getattr(cfg, "_usage_session_id", ""),
            getattr(cfg, "_session_id", ""),
            stored.get("session_id", ""),
            getattr(self, "_usage_session_id", ""),
            getattr(self, "_active_session_id", ""),
        ):
            sid = str(value or "").strip()
            if sid and sid not in ("tui-current", "gui-default"):
                return sid
        return ""

    def _cutover_open_ledger(self, *, mutate: bool, create: bool = False):
        """Open only the active session's authorized ledger, never a sibling's.

        Start-up sessions without a durable id retain the CLI's canonical
        newest-ledger behavior.  Once a session id exists, a validated session
        ref or matching ledger lineage is required; a fresh session therefore
        cannot inherit an earlier session's chain.
        """
        from .. import billing, instance_paths, session_ctx, session_store
        root = Path(self.root)
        sid = self._cutover_session_id()
        if not sid:
            from .. import rpc
            return rpc._cutover_open_ledger(root, mutate=mutate, create=create)
        billing_dir = (instance_paths.project_state_dir(root) / "billing").resolve()

        def open_path(path: Path):
            real = path.resolve()
            if (not real.is_relative_to(billing_dir) or real.suffix != ".json"
                    or not real.is_file()):
                raise ValueError("cutover ledger reference is outside authorized billing")
            return (billing.BillingLedger(real) if mutate
                    else session_ctx.read_only_ledger(real))

        try:
            with session_store.SessionStore(root, read_only=True) as store:
                ref = store.load_cutover_ref(sid)
        except Exception:
            ref = None
        if isinstance(ref, dict) and ref.get("ledger_path"):
            return open_path(Path(str(ref["ledger_path"])))
        candidates: list[tuple[int, Path]] = []
        if billing_dir.is_dir():
            for path in billing_dir.glob("*.json"):
                try:
                    real = path.resolve()
                    if not real.is_relative_to(billing_dir) or not real.is_file():
                        continue
                    data = json.loads(real.read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        continue
                    identities = {
                        str(data.get("session_id") or ""),
                        str(data.get("root_task_id") or ""),
                    }
                    for entry in data.get("entries") or []:
                        if not isinstance(entry, dict):
                            continue
                        identities.update(str(entry.get(key) or "") for key in (
                            "session_id", "child_id", "root_task_id"))
                    if sid in identities:
                        candidates.append((real.stat().st_mtime_ns, real))
                except (OSError, ValueError, TypeError):
                    continue
        if candidates:
            return open_path(sorted(candidates)[-1][1])
        if not (mutate and create):
            return None
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", sid)[:64] or "session"
        ledger = billing.create_task_ledger(
            "cutover_" + safe, workspace_root=root)
        session_ctx.bind_usage_ledger(
            self.cfg, ledger, root_task_id=ledger.root_task_id,
            session_id=sid, actor="tui", role="coordinator", site="tui")
        return ledger

    def _cutover_remember_ref(self, ledger, payload: dict) -> None:
        sid = self._cutover_session_id()
        if ledger is None:
            return
        if not sid:
            from .. import rpc
            rpc._cutover_remember_project_ref(Path(self.root), ledger, payload)
            return
        from .. import session_store
        with session_store.SessionStore(self.root) as store:
            store.save_cutover_ref(sid, {
                "ledger_path": str(ledger.ledger_path),
                "root_task_id": str(getattr(ledger, "root_task_id", "") or ""),
                "session_id": sid,
                "policy_revision": payload.get("policy_revision") or 0,
                "source_revision": payload.get("source_revision") or 0,
            })

    @staticmethod
    def _cutover_no_chain() -> dict:
        from .. import session_cutover as sc
        return {
            "schema": sc.STATUS_SCHEMA, "policy": None, "policy_revision": 0,
            "stage": 0, "stage_revision": 0, "policy_enabled": False,
            "no_chain_enabled": True, "active_route": "",
            "active_route_fingerprint": "", "source_revision": 0,
            "ledger_revision": 0, "last_decision": None, "pending_pause": None,
            "next_trigger": None, "remaining_rules": [], "history_count": 0,
            "read_only": False, "inference_calls": 0, "counters": {},
            "independent_caps": {},
        }

    def _cutover_status(self, authority: dict, *, refresh: bool = False) -> dict:
        from .. import session_cutover as sc
        # Authority is checked on every cache hit as well as on a core read.
        if authority.get("read_only"):
            raise sc.CutoverAuthorizationError(
                "read_only", "read-only handle cannot inspect cutover state")
        if authority.get("delegated"):
            raise sc.CutoverAuthorizationError(
                "delegated_not_owner", "delegated workers cannot manage cutover policy")
        if authority.get("project_controlled"):
            raise sc.CutoverAuthorizationError(
                "project_controlled_not_owner",
                "project-controlled mutations cannot manage cutover policy")
        if (not authority.get("owner")
                or str(authority.get("actor") or "") == "delegated"):
            raise sc.CutoverAuthorizationError(
                "owner_required", "cutover operation is owner-only")
        sid = self._cutover_session_id()
        key = (str(self.root), sid, str(authority.get("actor") or ""))
        now = time.monotonic()
        cache = getattr(self, "_cutover_status_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._cutover_status_cache = cache
        cached = cache.get(key)
        if not refresh and isinstance(cached, tuple) and now - cached[0] < 2.0:
            payload = copy.deepcopy(cached[1])
            payload["cached"] = True
            return payload
        ledger = self._cutover_open_ledger(mutate=False)
        if ledger is None:
            payload = self._cutover_no_chain()
        else:
            payload = sc.get_status(ledger, self.cfg, authority=authority)
            payload["independent_caps"] = {
                "max_cost_usd": getattr(ledger, "max_cost_usd", None),
                "daily_limit_usd": getattr(ledger, "daily_limit_usd", None),
                "strict_cost_budget": bool(getattr(ledger, "strict", False)),
            }
        payload["session_id"] = sid
        payload["cached"] = False
        cache[key] = (now, copy.deepcopy(payload))
        if len(cache) > 16:
            self._cutover_status_cache = dict(list(cache.items())[-16:])
        return payload

    def _cutover_invalidate(self) -> None:
        self._cutover_status_cache = {}
        self._dirty = True

    def _cutover_parse(self, arg: str) -> tuple[str, str, dict]:
        raw = str(arg or "").strip()
        action, _, rest = raw.partition(" ")
        action = (action or "status").lower()
        rest = rest.strip()
        options: dict = {}
        patterns = {
            "expected_revision": r"--expected-revision",
            "expected_stage_revision": r"--expected-stage-revision",
            "stage": r"--stage",
            "resume_stage": r"--resume-stage",
        }
        for name, flag in patterns.items():
            match = re.search(rf"(?:^|\s){flag}\s+([^\s]+)", rest)
            if match:
                try:
                    options[name] = int(match.group(1))
                except ValueError as exc:
                    raise ValueError(f"{flag} requires an integer") from exc
                rest = (rest[:match.start()] + " " + rest[match.end():]).strip()
        match = re.search(r"(?:^|\s)--actor\s+([^\s]+)", rest)
        if match:
            options["actor"] = match.group(1)
            rest = (rest[:match.start()] + " " + rest[match.end():]).strip()
        for name in ("delegated", "read_only", "project_controlled"):
            flag = "--" + name.replace("_", "-")
            if re.search(rf"(?:^|\s){re.escape(flag)}(?:\s|$)", rest):
                options[name] = True
                rest = re.sub(rf"(?:^|\s){re.escape(flag)}(?=\s|$)", " ", rest).strip()
        rest = re.sub(r"(?:^|\s)--yes(?=\s|$)", " ", rest).strip()
        return action, rest, options

    def _cutover_load_policy(self, source: str) -> dict:
        raw = str(source or "").strip()
        if not raw:
            raise ValueError("a policy JSON document or @FILE is required")
        if raw.startswith("@"):
            from .. import security
            relative = raw[1:]
            path = security.resolve_safe_path(Path(self.root), relative)
            if security.is_sensitive_path(path):
                raise ValueError("policy file is sensitive")
            raw = path.read_text(encoding="utf-8")
        try:
            policy = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"policy is not valid JSON: {exc}") from exc
        if not isinstance(policy, dict):
            raise ValueError("policy must be a JSON object")
        return policy

    def _cutover_command(self, arg: str) -> None:
        from .. import session_cutover as sc
        try:
            action, source, options = self._cutover_parse(arg)
            if action in ("confirm", "disable", "resume") and self._reject_busy(
                    f"/cutover {action}"):
                return
            authority = self._cutover_authority(options)
            if action in ("", "status", "refresh"):
                payload = self._cutover_status(
                    authority, refresh=(action == "refresh"))
                self._append(self._cutover_status_text(payload), "system")
                return
            if action in ("preview", "save", "edit"):
                policy = self._cutover_load_policy(source)
                preview = sc.preview_policy(
                    self.cfg, policy, authority=authority)
                status = self._cutover_status(authority)
                expected = options.get("expected_revision")
                if expected is None:
                    expected = int(status.get("policy_revision") or 0)
                if action == "edit" and (
                        options.get("expected_revision") is None
                        or options.get("stage") is None):
                    raise sc.CutoverValidationError(
                        "edit requires --expected-revision and --stage",
                        reasons=["expected_revision_required", "resulting_stage_required"])
                self._cutover_draft = {
                    "action": action, "policy": policy, "preview": preview,
                    "expected_revision": expected,
                    "stage": options.get("stage"),
                }
                self._append(self._cutover_preview_text(preview), "system")
                if preview.get("ok"):
                    self._append(self._cutover_text(
                        "tui.cutover.draft_ready",
                        "Draft ready at expected revision {rev}; use /cutover confirm or /cutover cancel.",
                        rev=expected), "system")
                return
            if action == "disable":
                if options.get("expected_revision") is None:
                    raise sc.CutoverValidationError(
                        "disable requires --expected-revision",
                        reasons=["expected_revision_required"])
                status = self._cutover_status(authority)
                self._cutover_draft = {
                    "action": "disable",
                    "expected_revision": options["expected_revision"],
                    "policy": status.get("policy"),
                }
                self._append(self._cutover_status_text(status), "system")
                self._append(self._cutover_text(
                    "tui.cutover.disable_preview",
                    "Disable preserves history, liability and independent caps. Confirm or cancel; nothing changed yet."),
                    "system")
                return
            if action == "cancel":
                self._cutover_draft = None
                self._append(self._cutover_text(
                    "cli.cutover.cancel.ok",
                    "Cutover draft cancelled; no state changed and no inference was called."),
                    "system")
                return
            if action == "confirm":
                draft = getattr(self, "_cutover_draft", None)
                if not isinstance(draft, dict):
                    self._append(self._cutover_text(
                        "tui.cutover.no_draft", "No cutover draft is pending."),
                        "error")
                    return
                kind = draft.get("action")
                ledger = self._cutover_open_ledger(
                    mutate=True, create=(kind in ("preview", "save")))
                if ledger is None:
                    raise sc.CutoverStaleError(
                        "no cutover policy is configured",
                        reasons=["no_chain_enabled"])
                if kind in ("preview", "save", "edit"):
                    policy = draft["policy"]
                    preview = sc.preview_policy(
                        self.cfg, policy, authority=authority)
                    if not preview.get("ok"):
                        self._append(self._cutover_preview_text(preview), "error")
                        return
                    if kind == "edit":
                        payload = sc.edit_policy(
                            ledger, self.cfg, policy,
                            expected_revision=int(draft["expected_revision"]),
                            resulting_stage=int(draft["stage"]),
                            authority=authority)
                        message = self._cutover_text(
                            "cli.cutover.edit.ok",
                            "Cutover policy edited: revision {rev}, resulting stage {stage} on route {route}.",
                            rev=payload.get("policy_revision"),
                            stage=payload.get("stage"),
                            route=payload.get("active_route"))
                    else:
                        payload = sc.save_policy(
                            ledger, self.cfg, policy,
                            expected_revision=int(draft["expected_revision"]),
                            explicit_stage=draft.get("stage"),
                            authority=authority)
                        message = self._cutover_text(
                            "cli.cutover.save.ok",
                            "Cutover policy saved: revision {rev}, stage {stage} on route {route}.",
                            rev=payload.get("policy_revision"),
                            stage=payload.get("stage"),
                            route=payload.get("active_route"))
                elif kind == "disable":
                    payload = sc.disable_policy(
                        ledger, self.cfg,
                        expected_revision=int(draft["expected_revision"]),
                        authority=authority)
                    message = self._cutover_text(
                        "cli.cutover.disable.ok",
                        "Cutover chain disabled at revision {rev}; history, liability and hard caps are preserved.",
                        rev=payload.get("policy_revision"))
                else:
                    raise sc.CutoverValidationError("unknown draft action")
                self._cutover_remember_ref(ledger, payload)
                self._cutover_draft = None
                self._cutover_invalidate()
                self._append(message, "receipt")
                self._append(self._cutover_status_text(
                    self._cutover_status(authority, refresh=True)), "system")
                return
            if action == "resume":
                status = self._cutover_status(authority)
                ledger = self._cutover_open_ledger(mutate=True, create=False)
                if ledger is None:
                    raise sc.CutoverStaleError(
                        "no cutover policy is configured",
                        reasons=["no_chain_enabled"])
                payload = sc.resume_cutover(
                    ledger, self.cfg,
                    expected_revision=options.get(
                        "expected_revision", status.get("policy_revision")),
                    expected_stage_revision=options.get(
                        "expected_stage_revision", status.get("stage_revision")),
                    resume_stage=options.get("resume_stage"),
                    authority=authority)
                self._cutover_remember_ref(ledger, payload)
                self._cutover_invalidate()
                if payload.get("ok") and payload.get("resumed"):
                    self._append(self._cutover_text(
                        "cli.cutover.resume.ok",
                        "Cutover resumed: stage {stage} on route {route}.",
                        stage=payload.get("stage"),
                        route=payload.get("active_route")), "receipt")
                else:
                    self._append(self._cutover_text(
                        "cli.cutover.resume.paused",
                        "Resume did not complete; still paused: {message}",
                        message=(payload.get("pending_pause") or {}).get(
                            "message") or "blocked"), "error")
                self._append(self._cutover_status_text(
                    self._cutover_status(authority, refresh=True)), "system")
                return
            raise sc.CutoverValidationError(
                f"unknown cutover action {action!r}", reasons=["unknown_action"])
        except sc.CutoverError as exc:
            self._cutover_draft = None if exc.code == "stale_decision" else getattr(
                self, "_cutover_draft", None)
            text = self._cutover_text(
                "tui.cutover.error", "Cutover refused [{code}]: {message}",
                code=exc.code, message=exc.message)
            if exc.reasons:
                text += "\n" + self._cutover_text(
                    "tui.cutover.reasons", "Reasons: {reasons}",
                    reasons=", ".join(exc.reasons))
            pause = getattr(exc, "pause", None)
            if isinstance(pause, dict) and pause:
                text += "\n" + self._cutover_text(
                    "tui.cutover.pause_reason", "Pause: {reason} (resumable: {resumable})",
                    reason=pause.get("message") or pause.get("reason_code"),
                    resumable=bool(pause.get("resumable")))
            self._append(text, "error")
        except (ValueError, OSError) as exc:
            self._append(self._cutover_text(
                "tui.cutover.error", "Cutover refused [{code}]: {message}",
                code="invalid_request", message=str(exc)), "error")

    # --- WP-9902: unified project inbox / supervision / attempt compare ------
    def _inbox_text(self, key: str, fallback: str, **kw) -> str:
        value = i18n.t(key, lang=self.lang, **kw)
        if value == key:
            try:
                return fallback.format(**kw)
            except (KeyError, ValueError):
                return fallback
        return value

    def _inbox_backend_mod(self, names):
        """The first importable backend module among `names` (Slice 6A may not
        have landed yet; the TUI must degrade honestly, never crash)."""
        import importlib
        pkg = type(self).__module__.rsplit(".", 1)[0]  # ...pedacito.tui
        base = pkg.rsplit(".", 1)[0] if "." in pkg else pkg
        for name in names:
            try:
                return importlib.import_module(f"{base}.{name}")
            except Exception:
                continue
        return None

    def _inbox_root(self):
        return str(getattr(self, "root", "") or "")

    def _inbox_collect(self):
        """Collect the unified inbox payload from the backend, or None."""
        mod = self._inbox_backend_mod(("inbox", "project_inbox"))
        if mod is None:
            return None
        fn = _resolve_catalog_fn(mod, ("snapshot", "collect_inbox", "build_inbox",
                                       "inbox_payload", "summary"))
        if fn is None:
            return None
        ok, val = _try_call_shapes(fn, self._inbox_root())
        return val if ok else None

    def _inbox_entries(self, payload):
        """Flatten a defensive payload into (label, key, items) tuples."""
        if not isinstance(payload, dict):
            return []
        body = payload.get("inbox") if isinstance(payload.get("inbox"), dict) else payload
        labels = {
            "blocked": "Blocked work", "approvals": "Pending approvals",
            "agents": "Active agents", "sessions": "Sessions",
            "worktrees": "Worktrees", "notes": "Notes", "spend": "Spend",
            "results": "Results",
        }
        meta_keys = {
            "ok", "root", "generated_at", "group_by", "total", "counts",
            "summary", "hierarchy", "pointers", "items", "lazy",
            "side_effects", "mode", "version", "requirements",
            "chain_of_recall", "supervision",
        }
        sources = []
        cats = body.get("categories")
        if isinstance(cats, dict):
            sources.append(cats)
        sources.append(body)
        groups = []
        seen = set()
        for source in sources:
            for key, raw in source.items():
                if key in meta_keys or key in seen:
                    continue
                items = raw if isinstance(raw, list) else (
                    raw.get("items") if isinstance(raw, dict)
                    and isinstance(raw.get("items"), list) else None)
                if items is None:
                    if raw is None or raw == "":
                        continue
                    items = [raw]
                if not items:
                    continue
                seen.add(key)
                groups.append((labels.get(key, key.replace("_", " ")), key, items))
        return groups

    def _inbox_supervision_payload(self):
        mod = self._inbox_backend_mod(("supervision",))
        if mod is None:
            return None
        fn = _resolve_catalog_fn(mod, ("supervision_status", "status"))
        if fn is None:
            return None
        ok, val = _try_call_shapes(fn, root=self._inbox_root(), observe_limit=20)
        return val if ok else None

    def _inbox_actionable(self, row):
        """Silence by default: only actionable / blocking / hard-stop rows."""
        if not isinstance(row, dict):
            return False
        sev = str(row.get("severity") or row.get("level") or "").lower()
        if sev in ("actionable", "blocking", "hard_stop", "hard-stop"):
            return True
        return bool(row.get("actionable") or row.get("blocking") or row.get("hard_stop"))

    # --- WP-91001B: /remote paired-device grant status & revocation ---------
    # Host-side loopback admin. The TUI runs on the host machine, so it may
    # read the paired-device grant registry and revoke devices through the
    # same loopback endpoints the GUI "Pair Phone" modal uses. Nothing here
    # runs at startup and no model call is involved: every request happens
    # only while the command itself is executing, and the device-supplied
    # strings are always passed through `_untrusted_text` before rendering.
    # This is deliberately separate from the `/control` session-remoting
    # concept (`self._control_remote`): `/remote` manages device grants.
    def _remote_usage(self) -> None:
        self._append(self._tt(
            "tui.remote.usage",
            "Usage: /remote [revoke DEVICE_ID|--all] "
            "[grant DEVICE_ID PRESET]"), "error")

    def _remote_device_line(self, d) -> str:
        if not isinstance(d, dict):
            return "  - " + _untrusted_text(str(d))
        name = _untrusted_text(str(d.get("name") or d.get("id") or "?"))
        dev_id = _untrusted_text(str(d.get("id") or "?"))
        preset = str(d.get("preset") or "view_only")
        label = _untrusted_text(str(d.get("preset_label") or preset))
        caps = d.get("capabilities")
        caps_text = ", ".join(_untrusted_text(str(c)) for c in caps) \
            if isinstance(caps, list) and caps else "-"
        grant_id = _untrusted_text(str(d.get("grant_id") or "-"))
        expiry = self._remote_ts_text(
            d.get("grant_expires_at") or d.get("expires_at"))
        if d.get("revoked"):
            state = self._tt("tui.remote.state_revoked", "REVOKED")
        elif d.get("active"):
            state = self._tt("tui.remote.state_active", "active")
        else:
            state = self._tt("tui.remote.state_inactive", "inactive")
        read_only = "" if d.get("read_only") else " " + self._tt(
            "tui.remote.not_readonly", "(read/write grant)")
        return (
            f"  - {name} [{dev_id}] {state}{read_only}\n"
            f"      preset: {label} ({preset}) \u00b7 capabilities: {caps_text}\n"
            f"      grant: {grant_id} \u00b7 expires: {expiry}")

    @staticmethod
    def _remote_ts_text(value) -> str:
        if value in (None, ""):
            return "-"
        try:
            ts = float(value)
            if ts > 1e12:
                ts /= 1000.0
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
        except (TypeError, ValueError, OverflowError, OSError):
            return _untrusted_text(str(value))

    def _integrations_command(self, arg: str) -> None:
        """WP-91003: /integrations (alias /ide) — on-demand auto-detected
        editors (VS Code, Zed), local MCP servers and the optional
        Node/TypeScript runtime status with plain-language EN/ES guidance.

        Everything is explicit opt-in: nothing is enabled, downloaded or
        started unless the user asks, and nothing here paints on the default
        screen (Invariant 7). The offline Python core boundary is untouched:
        the command only *reports*, or enables on request through the
        `ide_detect` helpers imported defensively so a missing or broken
        module degrades to a clear message instead of crashing the session."""
        tt = self._tt
        parts = str(arg or "").split()
        sub = parts[0].lower() if parts else "list"
        rest = parts[1:]
        es = i18n.normalize_lang(self.lang) == "es"

        try:
            from .. import ide_detect
        except Exception as exc:
            self._append(tt(
                "tui.integrations.unavailable",
                "Editor detection unavailable: {err}",
                err=f"{type(exc).__name__}: {exc}"), "error")
            return

        def _fn(*names):
            for name in names:
                fn = getattr(ide_detect, name, None)
                if callable(fn):
                    return fn
            return None

        if sub in ("help", "usage"):
            self._append(tt(
                "tui.integrations.usage",
                "Usage:\n"
                "  /integrations [list]        show detected editors, local MCP servers and the Node/TypeScript runtime status\n"
                "  /integrations enable editor|runtime ID\n"
                "                              one-click opt-in enablement (never automatic)\n"
                "  /integrations connect mcp ID\n"
                "                              opt-in connect a detected local MCP server"),
                "system")
            return

        if sub in ("", "list", "status", "ls", "detect"):
            data: dict = {}
            detect = _fn("detect_integrations", "detect_all", "detect", "snapshot")
            if detect is not None:
                ok, val = _try_call_shapes(detect)
                if ok is False:
                    self._append(tt(
                        "tui.integrations.detect_failed",
                        "Detection failed: {err}",
                        err=f"{val}"), "error")
                    return
                if ok and isinstance(val, dict):
                    data = val
            if "editors" not in data:
                ed = _fn("detect_editors", "editors")
                if ed is not None:
                    ok, val = _try_call_shapes(ed)
                    if ok and val is not None:
                        data["editors"] = val
            if "runtime" not in data:
                rt = _fn("detect_runtime", "runtime_status", "runtime")
                if rt is not None:
                    ok, val = _try_call_shapes(rt)
                    if ok and val is not None:
                        data["runtime"] = val
            if "mcp_servers" not in data:
                ms = _fn("detect_mcp_servers", "detect_local_mcp", "local_mcp_servers")
                if ms is not None:
                    ok, val = _try_call_shapes(ms)
                    if ok and val is not None:
                        data["mcp_servers"] = val

            editors = data.get("editors") or []
            if not isinstance(editors, (list, tuple)):
                editors = []
            servers = data.get("mcp_servers") or data.get("local_mcp") or []
            if not isinstance(servers, (list, tuple)):
                servers = []
            runtime = data.get("runtime") or {}
            if not isinstance(runtime, dict):
                runtime = {}

            lines = [tt(
                "tui.integrations.title",
                "Detected editors, local MCP servers and the optional runtime:")]
            if not editors:
                lines.append(tt(
                    "tui.integrations.no_editors",
                    "  No VS Code or Zed installation detected on this machine."))
            for item in editors:
                entry = item if isinstance(item, dict) else {"id": str(item), "name": str(item)}
                eid = str(entry.get("id") or entry.get("name") or "?")
                name = str(entry.get("name") or eid)
                installed = entry.get("installed")
                state = tt("tui.integrations.detected", "installed") \
                    if installed is not False and installed != "no" \
                    else tt("tui.integrations.not_detected", "not detected")
                line = f"  {name} \u2014 {state}"
                path = str(entry.get("path") or "")
                if path:
                    line += f" ({path})"
                lines.append(line)
            if not servers:
                lines.append(tt(
                    "tui.integrations.no_mcp",
                    "  No local MCP servers detected."))
            for item in servers:
                entry = item if isinstance(item, dict) else {"id": str(item), "name": str(item)}
                mid = str(entry.get("id") or entry.get("name") or "?")
                name = str(entry.get("name") or mid)
                line = f"  MCP {name}"
                command = str(entry.get("command") or "")
                if command:
                    line += f" ({command})"
                lines.append(line)
            for rt_name in ("node", "typescript"):
                rt = runtime.get(rt_name)
                if isinstance(rt, str):
                    rt = {"status": rt}
                if not isinstance(rt, dict):
                    rt = {}
                status = str(rt.get("status") or "unknown")
                status_label = {
                    "present": tt("tui.integrations.rt_present", "present"),
                    "missing": tt("tui.integrations.rt_missing", "missing"),
                    "incompatible": tt("tui.integrations.rt_incompatible",
                                       "incompatible"),
                }.get(status, tt("tui.integrations.rt_unknown", "unknown"))
                version = str(rt.get("version") or "")
                line = (f"  {rt_name}: {status_label}"
                        + (f" ({version})" if version else ""))
                guidance = ""
                if es:
                    guidance = str(rt.get("guidance_es") or rt.get("guidance") or "")
                else:
                    guidance = str(rt.get("guidance_en") or rt.get("guidance") or "")
                if guidance and status != "present":
                    line += f"\n    {guidance}"
                lines.append(line)
            lines.append(tt(
                "tui.integrations.opt_in_note",
                "  Opt-in only: nothing was enabled, downloaded or started."
                " The offline Python core needs none of this."))
            self._append("\n".join(lines), "system")
            return

        if sub in ("enable", "connect", "on"):
            if len(rest) < 2:
                self._append(tt(
                    "tui.integrations.enable_need_target",
                    "Usage: /integrations enable editor|runtime ID "
                    "(or: /integrations connect mcp ID)"), "system")
                return
            if sub == "connect":
                kind, target = "mcp", rest[0]
            else:
                kind, target = rest[0].lower(), rest[1]
            enable = _fn("enable", "enable_integration", "enable_editor",
                         "request_enable", "opt_in")
            if enable is None:
                self._append(tt(
                    "tui.integrations.enable_unavailable",
                    "Enablement is not available in this build; the core "
                    "stays fully functional offline."), "error")
                return
            ok, val = _try_call_shapes(enable, kind=kind, id=target)
            if ok is None:
                ok, val = _try_call_shapes(enable, kind, target)
            if ok and _inbox_result_ok(val):
                self._append(tt(
                    "tui.integrations.enabled",
                    "Enabled {kind} {id} (explicit opt-in).",
                    kind=kind, id=target), "system")
            else:
                err = "" if ok else f"{val}"
                self._append(tt(
                    "tui.integrations.enable_failed",
                    "Could not enable {kind} {id}: {err}",
                    kind=kind, id=target, err=err), "error")
            return

        self._append(tt(
            "tui.integrations.unknown_sub",
            "Unknown /integrations subcommand: {sub}",
            sub=sub), "system")

    def _extensions_command(self, arg: str) -> None:
        """WP-91002A: /extensions — the offline extensions manager.

        Everything is local (zero network): list / install / enable / disable
        / rollback / remove / test against the ``pedacito.extensions``
        capability layer, imported lazily and defensively so a missing or
        broken module degrades to a clear message instead of crashing the
        session. Nothing here paints on the default screen (Invariant 7):
        output only ever appears in response to an explicit command."""
        parts = str(arg or "").split()
        sub = parts[0].lower() if parts else "list"
        rest = parts[1:]
        tt = self._tt

        def _fail(err: str) -> None:
            self._append(tt("tui.extensions.failed",
                            "failed: {err}", err=err), "error")

        # Defensive import: extensions are an optional capability layer.
        try:
            from .. import extensions as ext_mod
        except Exception as exc:
            self._append(tt("tui.extensions.unavailable",
                            "Extensions module unavailable: {err}",
                            err=f"{type(exc).__name__}: {exc}"), "error")
            return

        def _manager():
            # `/extensions` manages the per-user store; never treat the open
            # project root as the user extension store.
            try:
                return ext_mod.ExtensionManager(
                    None, scope="user", cfg=getattr(self, "cfg", None))
            except TypeError:
                # Older contract: ExtensionManager(root=None, *, scope="user").
                return ext_mod.ExtensionManager(
                    root=None, scope="user", cfg=getattr(self, "cfg", None))

        def _rows(mgr):
            installed = mgr.list_installed()
            rows = []
            for item in (installed if isinstance(installed, (list, tuple))
                         else []):
                if isinstance(item, dict):
                    rows.append(dict(item))
                else:
                    rows.append({
                        "name": str(getattr(item, "name", "") or ""),
                        "version": str(getattr(item, "version", "") or ""),
                        "enabled": bool(getattr(item, "enabled", False)),
                    })
            return rows

        try:
            if sub in ("", "list", "status", "ls"):
                mgr = _manager()
                rows = _rows(mgr)
                if not rows:
                    self._append(tt(
                        "tui.extensions.none",
                        "No extensions installed yet. Try: /extensions install <path-or-name>"),
                        "system")
                    return
                lines = [tt("tui.extensions.title",
                            "Installed extensions ({n}):",
                            n=str(len(rows)))]
                for row in rows:
                    status = str(row.get("status") or "")
                    enabled = row.get("enabled") is not False \
                        and status not in ("disabled", "crashed")
                    if status in ("disabled", "crashed", "mounted"):
                        # Real manager states win over the generic label so a
                        # crashed extension never reads as plain "enabled".
                        state = status
                    else:
                        state = tt("tui.extensions.state_enabled", "enabled") \
                            if enabled else tt("tui.extensions.state_disabled",
                                               "disabled")
                    version = str(row.get("version") or "")
                    label = str(row.get("name") or "?") + (
                        " v" + version if version else "")
                    lines.append(tt(
                        "tui.extensions.row",
                        "  {name} \u2014 {state}",
                        name=label, state=state))
                self._append("\n".join(lines), "system")
                return
            if sub == "install":
                source = rest[0] if rest else ""
                if not source:
                    self._append(tt(
                        "tui.extensions.install_need_source",
                        "Usage: /extensions install <path-or-name> [--trust]"),
                        "system")
                    return
                trust = any(p.lower() in ("--trust", "-t") for p in rest[1:])
                mgr = _manager()
                mgr.install(source, trust=trust)
                self._append(tt("tui.extensions.installed",
                                "Installed {name}.", name=source), "system")
                return
            if sub in ("enable", "disable", "rollback", "remove"):
                name = rest[0] if rest else ""
                if not name:
                    self._append(tt(
                        "tui.extensions.name_required",
                        "Usage: /extensions {sub} <name>", sub=sub), "system")
                    return
                mgr = _manager()
                result = getattr(mgr, sub)(name)
                # A crashing extension must never read as plain "enabled":
                # surface the real manager state (Invariant: honest status).
                if sub == "enable" and isinstance(result, dict) and \
                        str(result.get("state") or "") == "crashed":
                    _fail(str(result.get("error") or "")
                          or "extension crashed while loading")
                    return
                key = {"enable": "tui.extensions.enabled",
                       "disable": "tui.extensions.disabled",
                       "rollback": "tui.extensions.rolled_back",
                       "remove": "tui.extensions.removed"}[sub]
                default = {"enable": "Extension {name} enabled.",
                           "disable": "Extension {name} disabled.",
                           "rollback": "Extension {name} rolled back.",
                           "remove": "Extension {name} removed."}[sub]
                self._append(tt(key, default, name=name), "system")
                return
            if sub == "test":
                path = rest[0] if rest else ""
                if not path:
                    self._append(tt(
                        "tui.extensions.test_need_path",
                        "Usage: /extensions test <path>"), "system")
                    return
                result = ext_mod.test_extension(path)
                ok = bool(result) and (
                    not isinstance(result, dict) or result.get("ok") is not False)
                detail = ""
                if isinstance(result, dict):
                    detail = str(result.get("detail") or "")
                if ok:
                    self._append(tt("tui.extensions.test_ok",
                                    "Extension test passed: {path}",
                                    path=path), "system")
                else:
                    _fail(detail or tt("tui.extensions.test_failed",
                                       "Extension test failed: {path}",
                                       path=path))
                return
            self._append(tt("tui.extensions.unknown_sub",
                            "Unknown /extensions subcommand: {sub}", sub=sub),
                          "system")
        except Exception as exc:
            _fail(f"{type(exc).__name__}: {exc}")

    def _profile_lora_command(self, arg: str) -> None:
        """WP-91002B: `/profile lora_adapter [ID|none]` — show, attach or
        clear the LoRA adapter attached to the active profile.

        Discovery is a lazy, defensive import of
        ``discovery.discover_lora_adapters`` (the backend slice may land in
        parallel): when the helper is missing or raises, the command degrades
        to showing the configured value only. Persistence goes through
        ``gui.settings_api.apply_changes`` — the same comment-preserving TOML
        edit the GUI profile editor uses, so raw custom values survive."""
        tt = self._tt
        tokens = str(arg or "").split()
        value_tokens = tokens[1:]
        cfg = self.cfg
        active = str(getattr(cfg, "active_profile", "") or "")
        bodies = getattr(cfg, "profiles", None) or {}
        body = bodies.get(active) if isinstance(bodies, dict) else None
        body = body if isinstance(body, dict) else {}
        current = str(body.get("lora_adapter", "") or "")

        def _row_fields(row):
            if isinstance(row, dict):
                rid = str(row.get("id") or row.get("name") or "")
                return (rid, str(row.get("source") or ""),
                        str(row.get("path") or ""),
                        str(row.get("name") or ""))
            rid = str(getattr(row, "id", "") or getattr(row, "name", "") or "")
            return (rid, str(getattr(row, "source", "") or ""),
                    str(getattr(row, "path", "") or ""),
                    str(getattr(row, "name", "") or ""))

        # Best-effort discovery: zero calls when the backend helper is absent.
        # Prefer the per-profile view (same one the GUI settings payload uses),
        # then the plain config-level discovery.
        rows: list = []
        discovery_note = ""
        try:
            from .. import discovery as discovery_mod
            discover = getattr(discovery_mod, "discover_lora_adapters", None)
            for_profile = getattr(
                discovery_mod, "discover_lora_adapters_for_profile", None)
        except Exception:
            discover = None
            for_profile = None
        attempts = []
        if callable(for_profile):
            attempts.append(lambda: for_profile(cfg, active))
        if callable(discover):
            attempts.append(lambda: discover(cfg, profile=active))
            attempts.append(lambda: discover(cfg))
        for attempt in attempts:
            try:
                found = attempt()
            except Exception:
                continue
            if isinstance(found, (list, tuple)):
                rows = [r for r in found if r is not None]
                break
        if not attempts:
            discovery_note = tt(
                "tui.lora.discovery_unavailable",
                "Discovery unavailable \u2014 showing the configured value only.")

        if not value_tokens:
            label = current if current else tt("tui.lora.none",
                                               "(none \u2014 base model)")
            lines = [tt("tui.lora.title",
                        "LoRA adapter for profile {profile}: {value}",
                        profile=active or "?", value=label)]
            if discovery_note:
                lines.append(discovery_note)
            elif not rows:
                lines.append(tt("tui.lora.none_found",
                                "No compatible LoRA adapters discovered."))
            else:
                lines.append(tt("tui.lora.discovered",
                                "Discovered adapters:"))
                for row in rows:
                    rid, source, rpath, _rname = _row_fields(row)
                    shown = rid + (("  " + rpath) if rpath and rpath != rid
                                   else "")
                    lines.append(tt("tui.lora.row", "  [{source}] {name}",
                                    source=source or "server", name=shown))
            lines.append(tt("tui.lora.usage",
                            "Usage: /profile lora_adapter <id-or-name>|none"))
            self._append("\n".join(lines), "system")
            return

        raw = " ".join(value_tokens).strip()
        if raw.lower() in ("none", "clear", "off"):
            new_value = ""
        else:
            # Resolve against the discovered rows first (id, name, path or
            # file basename); anything else is kept verbatim as the raw
            # config value.
            new_value = raw
            for row in rows:
                rid, _source, rpath, rname = _row_fields(row)
                base = rpath.replace("\\", "/").rpartition("/")[2] if rpath else ""
                if raw in (rid, rpath, rname, base) or raw.lower() in (
                        rid.lower(), rname.lower(), base.lower()):
                    new_value = rid or rpath or raw
                    break

        persist_note = ""
        try:
            import tomllib

            from ..gui import settings_api
            saved_file = ""
            last_err: Exception | None = None
            # Persist into whichever config file actually defines the profile,
            # so a project-config profile is never silently duplicated into
            # the user config (and vice versa).
            for which in ("user", "project"):
                try:
                    path = settings_api.config_path(which)
                except Exception:
                    continue  # no open project, etc. — just skip this file
                if not path.exists():
                    continue
                try:
                    with open(path, "rb") as fh:
                        data = tomllib.load(fh)
                    if active not in (data.get("profiles") or {}):
                        continue
                    revision = settings_api._file_revision(path)
                    if new_value:
                        settings_api.apply_changes(
                            which, active, {"lora_adapter": new_value}, [],
                            expected_revision=revision)
                    else:
                        settings_api.apply_changes(
                            which, active, {}, ["lora_adapter"],
                            expected_revision=revision)
                    saved_file = which
                    break
                except Exception as exc:
                    last_err = exc
            if saved_file:
                persist_note = tt("tui.lora.saved",
                                  " (saved to the {file} config)",
                                  file=saved_file)
            else:
                raise last_err or RuntimeError(
                    "no config file defines this profile")
        except Exception as exc:
            persist_note = tt("tui.lora.save_failed",
                              " (in memory only \u2014 could not save to the "
                              "config: {err})",
                              err=f"{type(exc).__name__}: {exc}")
        # Live cfg mirror: new tasks/derives pick the adapter up immediately.
        if isinstance(bodies, dict) and isinstance(bodies.get(active), dict):
            if new_value:
                bodies[active]["lora_adapter"] = new_value
            else:
                bodies[active].pop("lora_adapter", None)
        self._dirty = True
        cal_note = tt("tui.lora.calibration",
                      " Attaching, removing or swapping a LoRA adapter "
                      "invalidates this profile's calibration \u2014 "
                      "recalibrate before trusting card values.")
        if new_value:
            self._append(tt("tui.lora.set",
                            "LoRA adapter for {profile} set to {value}.{note}",
                            profile=active or "?", value=new_value,
                            note=persist_note + cal_note), "system")
        else:
            self._append(tt("tui.lora.cleared",
                            "LoRA adapter removed from {profile} "
                            "(base model).{note}",
                            profile=active or "?",
                            note=persist_note + cal_note), "system")

    def _trajectories_command(self, arg: str) -> None:
        """WP-91002B: `/trajectories export [PATH]` — sanitized
        Pedacito-format JSONL trajectory export.

        The backend helper (``trajectories.export_jsonl``) is imported lazily
        and called defensively: a missing/broken module, an unknown signature
        or a failure degrades to a clear message, never a crashed session.
        Redaction happens in the backend; nothing is uploaded."""
        tt = self._tt
        parts = str(arg or "").split()
        sub = parts[0].lower() if parts else ""
        if sub not in ("export", "exportar"):
            self._append(tt(
                "tui.trajectories.usage",
                "Usage: /trajectories export [PATH] \u2014 writes sanitized "
                "Pedacito-format JSONL trajectories (redacted; secrets and "
                "private host paths never leak)."), "system")
            return
        out_path = parts[1] if len(parts) > 1 else ""
        try:
            from .. import trajectories as traj_mod
            export_jsonl = getattr(traj_mod, "export_jsonl", None)
        except Exception as exc:
            self._append(tt("tui.trajectories.unavailable",
                            "Trajectory export unavailable: {err}",
                            err=f"{type(exc).__name__}: {exc}"), "error")
            return
        if not callable(export_jsonl):
            self._append(tt("tui.trajectories.unavailable",
                            "Trajectory export unavailable: {err}",
                            err="trajectories.export_jsonl is missing"),
                          "error")
            return
        root = getattr(self, "root", None)
        target = out_path or None
        result = None
        last_err: Exception | None = None
        # The backend slice may still be settling on a signature; try the
        # plausible call shapes once each and keep the first success.
        for call in (
                lambda: export_jsonl(root, target),
                lambda: export_jsonl(target),
                lambda: export_jsonl(out_path=target),
                lambda: export_jsonl(),
        ):
            try:
                result = call()
                break
            except TypeError as exc:
                last_err = exc
                continue
            except Exception as exc:
                self._append(tt("tui.trajectories.failed",
                                "Trajectory export failed: {err}",
                                err=f"{type(exc).__name__}: {exc}"), "error")
                return
        if result is None and last_err is not None:
            self._append(tt("tui.trajectories.unavailable",
                            "Trajectory export unavailable: {err}",
                            err=f"{type(last_err).__name__}: {last_err}"),
                          "error")
            return
        if isinstance(result, dict):
            count = result.get("count", result.get("steps", ""))
            path = str(result.get("path", "") or target or "?")
            redacted = result.get("redacted", "")
            skipped = result.get("skipped", "")
            self._append(tt(
                "tui.trajectories.done",
                "Exported {count} trajectory step(s) to {path} "
                "(redacted fields: {redacted}, skipped: {skipped}).",
                count=str(count), path=path, redacted=str(redacted),
                skipped=str(skipped)), "system")
            return
        if result is None:
            self._append(tt("tui.trajectories.done",
                            "Exported {count} trajectory step(s) to {path} "
                            "(redacted fields: {redacted}, skipped: "
                            "{skipped}).",
                            count="?", path=str(target or "?"),
                            redacted="?", skipped="?"), "system")
            return
        self._append(tt("tui.trajectories.done",
                        "Exported {count} trajectory step(s) to {path} "
                        "(redacted fields: {redacted}, skipped: {skipped}).",
                        count="?", path=str(result), redacted="?",
                        skipped="?"), "system")

    # --- WP-91004: /enterprise — advanced enterprise providers & ceilings ----
    # Invariant 7 companion: Azure OpenAI, AWS Bedrock and Google Vertex AI
    # never appear in the default provider surfaces; this explicit command is
    # the headless/TUI entry point to view and configure them plus the managed
    # spend ceilings. Read-only by default; only `set`/`clear` write, through
    # the same CAS-protected settings_api path the GUI uses.
    _ENTERPRISE_KEYS = (
        "azure_openai_base_url", "api_version", "azure_deployment",
        "azure_auth_mode", "bedrock_base_url", "region", "vertex_base_url",
        "project_id", "location", "service_tier", "retention", "http_proxy",
        "https_proxy", "ca_bundle_path", "credential_id",
        "strict_cost_budget", "max_cost", "daily_max_cost",
    )
    _ENTERPRISE_NUMBERS = ("max_cost", "daily_max_cost")

    def _enterprise_view(self, tt) -> list[str]:
        """The read-only enterprise configuration summary lines."""
        lines = [tt("tui.enterprise.header",
                    "Enterprise providers (advanced \u2014 never in the "
                    "default provider pickers):")]
        providers = (
            ("azure-openai", ("azure_openai_base_url", "azure_deployment",
                              "api_version", "azure_auth_mode")),
            ("aws-bedrock", ("bedrock_base_url", "region")),
            ("google-vertex", ("vertex_base_url", "project_id", "location")),
        )
        for pid, keys in providers:
            lines.append(tt("tui.enterprise.provider",
                            "  {provider}:", provider=pid))
            shown = False
            for field in keys:
                val = getattr(self.cfg, field, None)
                if val in (None, ""):
                    continue
                shown = True
                lines.append(f"    {field} = {val}")
            if not shown:
                lines.append(tt("tui.enterprise.unconfigured",
                                "    (not configured)"))
        shared = ("service_tier", "retention", "http_proxy", "https_proxy",
                  "ca_bundle_path", "credential_id")
        for field in shared:
            val = getattr(self.cfg, field, None)
            if val not in (None, ""):
                lines.append(f"  {field} = {val}")
        strict = bool(getattr(self.cfg, "strict_cost_budget", False))
        max_cost = getattr(self.cfg, "max_cost", 0.0) or 0.0
        daily = getattr(self.cfg, "daily_max_cost", 0.0) or 0.0
        lines.append(tt("tui.enterprise.ceilings",
                        "  Managed spend ceilings: strict={strict} "
                        "max_cost=${max_cost:.2f} daily_max_cost=${daily:.2f}",
                        strict="on" if strict else "off",
                        max_cost=float(max_cost), daily=float(daily)))
        lines.append(tt("tui.enterprise.tls_note",
                        "  TLS stays fail-closed: a custom CA bundle adds "
                        "trust, certificate verification can never be "
                        "disabled."))
        return lines

    def _enterprise_command(self, arg: str) -> None:
        """`/enterprise [azure|bedrock|vertex]` view, or
        `/enterprise set KEY VALUE` / `/enterprise clear KEY` to configure.

        Secrets are never printed or accepted here: credentials live in the
        named credential store (`/auth`), referenced by id only."""
        tt = self._tt
        parts = str(arg or "").split(None, 1)
        action = parts[0].lower() if parts else ""
        if action in ("", "show", "status", "list"):
            self._append("\n".join(self._enterprise_view(tt)), "system")
            self._append(tt(
                "tui.enterprise.usage",
                "Usage: /enterprise [azure|bedrock|vertex] to focus one "
                "provider, or /enterprise set KEY VALUE / clear KEY "
                "(keys: " + ", ".join(self._ENTERPRISE_KEYS) + ")."),
                "system")
            return
        if action == "set" and len(parts) > 1:
            bits = parts[1].split(None, 1)
            field = bits[0].strip().lower()
            raw = bits[1].strip() if len(bits) > 1 else ""
            if field not in self._ENTERPRISE_KEYS or not raw:
                self._append(tt(
                    "tui.enterprise.usage",
                    "Usage: /enterprise set KEY VALUE \u2014 keys: "
                    + ", ".join(self._ENTERPRISE_KEYS) + "."), "error")
                return
            if field == "azure_auth_mode":
                raw = "aad" if raw.lower() in ("aad", "entra", "oauth") \
                    else "key"
            elif field != "credential_id" and ("secret" in field or "token" in field
                                             or field.endswith("_key")):
                self._append(tt(
                    "tui.enterprise.credential_refused",
                    "Credentials are never typed here: store the key "
                    "once with /auth (keyring or encrypted headless "
                    "store), then reference it by id with "
                    "/enterprise set credential_id NAME."), "error")
                return
            value: object = raw
            if field == "strict_cost_budget":
                value = raw.lower() in ("1", "on", "true", "yes", "si", "s\u00ed")
            elif field in self._ENTERPRISE_NUMBERS:
                try:
                    value = max(0.0, float(raw))
                except ValueError:
                    self._append(tt(
                        "tui.enterprise.bad_number",
                        "{field} must be a USD amount (0 disables it).",
                        field=field), "error")
                    return
            try:
                from ..gui import settings_api
                path = settings_api.USER_CONFIG
                revision = (settings_api._file_revision(path)
                            if path.exists() else None)
                settings_api.apply_changes(
                    "user", None, {field: value}, [],
                    expected_revision=revision)
            except Exception as exc:
                self._append(tt(
                    "tui.enterprise.save_failed",
                    "Could not save {field}: {err}",
                    field=field, err=f"{type(exc).__name__}: {exc}"), "error")
                return
            # Live cfg mirror: new tasks pick the value up immediately.
            try:
                setattr(self.cfg, field, value)
                self.cfg.sources[field] = "tui /enterprise"
            except Exception:
                pass
            self._dirty = True
            self._append(tt(
                "tui.enterprise.saved",
                "Enterprise setting saved: {field} = {value} (user config).",
                field=field, value=str(value)), "receipt")
            return
        if action == "clear" and len(parts) > 1:
            field = parts[1].split(None, 1)[0].strip().lower()
            if field not in self._ENTERPRISE_KEYS:
                self._append(tt(
                    "tui.enterprise.usage",
                    "Usage: /enterprise clear KEY \u2014 keys: "
                    + ", ".join(self._ENTERPRISE_KEYS) + "."), "error")
                return
            try:
                from ..gui import settings_api
                path = settings_api.USER_CONFIG
                revision = (settings_api._file_revision(path)
                            if path.exists() else None)
                settings_api.apply_changes(
                    "user", None, {}, [field], expected_revision=revision)
            except Exception as exc:
                self._append(tt(
                    "tui.enterprise.save_failed",
                    "Could not clear {field}: {err}",
                    field=field, err=f"{type(exc).__name__}: {exc}"), "error")
                return
            self._dirty = True
            self._append(tt("tui.enterprise.cleared",
                            "Enterprise setting {field} removed from the user "
                            "config.", field=field), "receipt")
            return
        if action in ("azure", "azure_openai", "azure-openai", "bedrock",
                      "aws", "aws-bedrock", "vertex", "vertex-ai",
                      "google-vertex"):
            self._append("\n".join(self._enterprise_view(tt)), "system")
            return
        self._append(tt("tui.enterprise.usage",
                        "Usage: /enterprise [azure|bedrock|vertex] | "
                        "set KEY VALUE | clear KEY."), "error")

    def _remote_command(self, arg: str) -> None:
        from .. import remote_connect
        parts = str(arg or "").split()
        action = parts[0].lower() if parts else ""
        base_url = remote_connect.default_remote_url()
        devices_path = "/api/remote/devices"
        revoke_path = "/api/remote/revoke-device"
        grant_path = "/api/remote/grant-device"

        def _detail(payload) -> str:
            if isinstance(payload, dict):
                return str(payload.get("detail") or payload.get("error") or "")
            return str(payload or "")

        def _fail(status: int, payload) -> None:
            self._append(self._tt(
                "tui.remote.failed",
                "Remote command failed (HTTP {status}): {detail}",
                status=status, detail=_detail(payload) or "unknown"), "error")

        try:
            if action in ("", "status", "devices"):
                status, payload = remote_connect.remote_request(
                    base_url, "GET", devices_path)
                if status != 200 or not isinstance(payload, dict) \
                        or payload.get("ok") is False:
                    _fail(status, payload)
                    return
                devices = payload.get("devices")
                if not isinstance(devices, list) or not devices:
                    self._append(self._tt(
                        "tui.remote.none",
                        "No devices paired yet. Pair one from the host GUI "
                        "(Tools \u2192 Pair Phone)."), "system")
                    return
                lines = [self._tt(
                    "tui.remote.title",
                    "Paired devices and grants ({n}):",
                    n=str(len(devices)))]
                for d in devices:
                    lines.append(self._remote_device_line(d))
                self._append("\n".join(lines), "system")
                return
            if action == "revoke":
                target = parts[1] if len(parts) > 1 else ""
                if not target:
                    self._append(self._tt(
                        "tui.remote.usage_revoke",
                        "Usage: /remote revoke DEVICE_ID|--all"), "error")
                    return
                if target == "--all":
                    status, payload = remote_connect.remote_request(
                        base_url, "GET", devices_path)
                    if status != 200 or not isinstance(payload, dict):
                        _fail(status, payload)
                        return
                    devices = payload.get("devices")
                    count = 0
                    if isinstance(devices, list):
                        for d in devices:
                            if isinstance(d, dict) and d.get("active") \
                                    and not d.get("revoked") \
                                    and d.get("id"):
                                rstatus, rpayload = remote_connect \
                                    .remote_request(
                                        base_url, "POST", revoke_path,
                                        {"device_id": d["id"]})
                                if rstatus == 200:
                                    count += 1
                                else:
                                    _fail(rstatus, rpayload)
                    self._append(self._tt(
                        "tui.remote.revoked_all",
                        "Revoked {n} active device(s).", n=str(count)),
                        "system")
                    return
                status, payload = remote_connect.remote_request(
                    base_url, "POST", revoke_path, {"device_id": target})
                if status == 200:
                    self._append(self._tt(
                        "tui.remote.revoked_one",
                        "Revoked device {id}.",
                        id=_untrusted_text(target)), "system")
                else:
                    _fail(status, payload)
                return
            if action == "grant":
                if len(parts) < 3:
                    self._append(self._tt(
                        "tui.remote.usage_grant",
                        "Usage: /remote grant DEVICE_ID "
                        "[view_only|pause_approve|followup_approve]"),
                        "error")
                    return
                device_id = parts[1]
                preset = parts[2].lower()
                if preset not in _REMOTE_GRANT_PRESETS:
                    self._append(self._tt(
                        "tui.remote.bad_preset",
                        "Unknown preset {preset}. Available: {presets}",
                        preset=preset,
                        presets=", ".join(_REMOTE_GRANT_PRESETS)), "error")
                    return
                status, payload = remote_connect.remote_request(
                    base_url, "POST", grant_path,
                    {"device_id": device_id, "preset": preset})
                if status == 200 and isinstance(payload, dict) \
                        and payload.get("ok") is not False:
                    self._append(self._tt(
                        "tui.remote.granted",
                        "Grant applied: {id} -> {preset} "
                        "(grant {grant_id}, expires {expiry}).",
                        id=_untrusted_text(device_id), preset=preset,
                        grant_id=_untrusted_text(
                            str(payload.get("grant_id") or "-")),
                        expiry=self._remote_ts_text(
                            payload.get("grant_expires_at"))), "system")
                else:
                    _fail(status, payload)
                return
            self._remote_usage()
        except remote_connect.ConnectError as exc:
            self._append(self._tt(
                "tui.remote.unreachable",
                "No remote workspace server reachable at {base} ({detail})",
                base=base_url, detail=str(exc)), "error")
        except OSError as exc:                      # pragma: no cover
            self._append(self._tt(
                "tui.remote.unreachable",
                "No remote workspace server reachable at {base} ({detail})",
                base=base_url, detail=str(exc)), "error")

    def _inbox_command(self, arg: str) -> None:
        """WP-9902: /inbox [detail ID|locate REQ|revise ...|resume|supervision|
        promote TRIGGER|compare ...] — compact summary cards first; full
        diffs/logs/events load strictly on the lazy /inbox detail command."""
        parts = str(arg or "").strip().split(None, 1)
        sub = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub == "compare":
            self._inbox_compare_command(rest)
            return
        if sub in ("supervision", "observe"):
            self._inbox_supervision_command(rest)
            return
        if sub == "promote":
            if not rest:
                self._append(self._inbox_text(
                    "tui.inbox.usage_promote",
                    "Usage: /inbox promote TRIGGER_ID"), "error")
                return
            self._inbox_promote_command(rest)
            return
        if sub in ("detail", "show"):
            self._inbox_detail_command(rest)
            return
        if sub == "locate":
            if not rest:
                self._append(self._inbox_text(
                    "tui.inbox.usage_locate", "Usage: /inbox locate REQUIREMENT_ID"), "error")
                return
            self._inbox_locate_command(rest)
            return
        if sub == "revise":
            self._inbox_revise_command(rest)
            return
        if sub == "resume":
            self._inbox_resume_command(rest)
            return
        if sub in ("", "refresh", "list"):
            self._inbox_summary_command()
            return
        self._append(self._inbox_text(
            "tui.inbox.usage",
            "Usage: /inbox [detail ID | locate REQ | revise REVIEW REQ REL HUNK "
            "REPLACEMENT | resume [SESSION] | supervision | promote TRIGGER | "
            "compare [preview|run|confirm|select|integrate|status]]"), "error")

    def _inbox_summary_command(self) -> None:
        payload = self._inbox_collect()
        if payload is None:
            self._append(self._inbox_text(
                "tui.inbox.unavailable",
                "Project Inbox backend is not available yet (Slice 6A module missing)."), "system")
            return
        groups = self._inbox_entries(payload)
        if not groups:
            self._append(self._inbox_text(
                "tui.inbox.empty", "Inbox: nothing needs attention right now."), "system")
            return
        lines = [self._inbox_text("tui.inbox.title", "Project Inbox")]
        for label, key, items in groups:
            shown = items if key != "results" else items[:8]
            lines.append(f"  {label} ({len(items)}):")
            for it in shown:
                if isinstance(it, dict):
                    title = _fmt_inbox_scalar(
                        it.get("title") or it.get("label") or it.get("id")
                        or it.get("requirement") or it.get("session_id") or "?")
                    extra = _fmt_inbox_scalar(
                        it.get("summary") or it.get("detail") or it.get("reason") or "", 70)
                    sev = str(it.get("severity") or it.get("level") or "").lower()
                    tag = f" [{sev}]" if sev in ("hard_stop", "blocking", "actionable") else ""
                    req = str(it.get("requirement") or it.get("requirement_id") or "")
                    lines.append(f"    - {title}{tag}"
                                 + (f" ({req})" if req else "")
                                 + (f": {extra}" if extra else ""))
                else:
                    lines.append(f"    - {_fmt_inbox_scalar(it)}")
            if len(shown) < len(items):
                lines.append(f"    \u2026 and {len(items) - len(shown)} more")
        lines.append(self._inbox_text(
            "tui.inbox.hint",
            "Lazy detail: /inbox detail ID · locate: /inbox locate REQ · "
            "supervision: /inbox supervision · compare: /inbox compare"))
        self._append("\n".join(_untrusted_text(ln) for ln in lines), "system")

    def _inbox_detail_command(self, ident: str) -> None:
        mod = self._inbox_backend_mod(("inbox", "project_inbox"))
        if mod is None:
            self._append(self._inbox_text(
                "tui.inbox.unavailable",
                "Project Inbox backend is not available yet (Slice 6A module missing)."), "system")
            return
        fn = _resolve_catalog_fn(mod, ("detail", "inbox_detail", "entry_detail"))
        if fn is None:
            self._append(self._inbox_text(
                "tui.inbox.detail_unsupported",
                "The inbox backend does not expose a detail loader yet."), "system")
            return
        ok, val = _try_call_shapes(fn, self._inbox_root(), item_id=str(ident))
        if not ok or val is None:
            self._append(self._inbox_text(
                "tui.inbox.detail_error", "Could not load details for {id}.", id=str(ident)), "error")
            return
        lines = [self._inbox_text("tui.inbox.detail_title", "Inbox detail: {id}", id=str(ident))]
        if isinstance(val, dict):
            for key in ("summary", "title", "status", "text"):
                if key in val and val[key]:
                    lines.append(f"  {key}: {_fmt_inbox_scalar(val[key], 300)}")
            for key in ("diffs", "hunks", "worktree_diff", "turns",
                        "events", "event_trace", "logs", "evidence",
                        "verification_evidence", "unresolved_claims", "claims"):
                if key in val and val[key]:
                    lines.append(f"  {key}: ({len(val[key]) if isinstance(val[key], list) else '?'}"
                                 f" entries)")
                    for row in (val[key] if isinstance(val[key], list) else [])[:5]:
                        lines.append("    · " + _fmt_inbox_scalar(row, 160))
            nested = val.get("session")
            if isinstance(nested, dict):
                for key in ("title", "status", "summary"):
                    if nested.get(key):
                        lines.append(f"  session.{key}: {_fmt_inbox_scalar(nested[key], 200)}")
        else:
            lines.append("  " + _fmt_inbox_scalar(val, 600))
        self._append("\n".join(_untrusted_text(ln) for ln in lines), "system")

    def _inbox_locate_command(self, requirement: str) -> None:
        mod = self._inbox_backend_mod(("inbox", "project_inbox"))
        fn = _resolve_catalog_fn(mod, ("locate", "locate_requirement",
                                       "requirement_locate")) if mod else None
        if fn is None:
            self._append(self._inbox_text(
                "tui.inbox.locate_unsupported",
                "The inbox backend does not expose requirement locate yet."), "system")
            return
        ok, val = _try_call_shapes(fn, self._inbox_root(), requirement,
                                   requirement_id=str(requirement))
        if not ok or not _inbox_result_ok(val):
            self._append(self._inbox_text(
                "tui.inbox.locate_error", "Locate failed for {req}: {err}",
                req=str(requirement),
                err=_fmt_inbox_scalar((val or {}).get("detail")
                                      if isinstance(val, dict) else val, 200)), "error")
            return
        self._append(self._inbox_text(
            "tui.inbox.located", "Requirement {req} located: {where}",
            req=str(requirement), where=_fmt_inbox_scalar(val, 200)), "system")

    def _inbox_revise_command(self, rest: str) -> None:
        parts = rest.split(None, 4)
        if len(parts) < 4:
            self._append(self._inbox_text(
                "tui.inbox.usage_revise",
                "Usage: /inbox revise REVIEW_ID REQUIREMENT REL HUNK_INDEX [REPLACEMENT]"), "error")
            return
        review_id, requirement, rel, hunk_idx = parts[:4]
        replacement = parts[4] if len(parts) > 4 else ""
        mod = self._inbox_backend_mod(("inbox", "project_inbox"))
        fn = _resolve_catalog_fn(mod, ("revise_hunk", "hunk_revise", "revise")) if mod else None
        if fn is None:
            self._append(self._inbox_text(
                "tui.inbox.revise_unsupported",
                "The inbox backend does not expose hunk revision yet."), "system")
            return
        try:
            idx = int(hunk_idx)
        except ValueError:
            self._append(self._inbox_text(
                "tui.inbox.revise_bad_index", "HUNK_INDEX must be an integer."), "error")
            return
        payload = {"review_id": review_id, "requirement_id": requirement,
                   "rel": rel, "hunk_index": idx,
                   "replacement": replacement, "after": replacement}
        ok, val = _try_call_shapes(fn, self._inbox_root(), review_id, **payload)
        if not ok or not _inbox_result_ok(val):
            self._append(self._inbox_text(
                "tui.inbox.revise_error", "Hunk revision failed: {err}",
                err=_fmt_inbox_scalar((val or {}).get("detail")
                                      if isinstance(val, dict) else val, 200)), "error")
            return
        self._append(self._inbox_text(
            "tui.inbox.revised",
            "Hunk revision requested ({rel} #{idx}); refreshing from server truth.",
            rel=rel, idx=idx), "system")
        self._inbox_summary_command()

    def _inbox_resume_command(self, ident: str) -> None:
        mod = self._inbox_backend_mod(("inbox", "project_inbox"))
        fn = _resolve_catalog_fn(mod, ("resume", "resume_session")) if mod else None
        if fn is None:
            self._append(self._inbox_text(
                "tui.inbox.resume_unsupported",
                "The inbox backend does not expose resume yet."), "system")
            return
        ident_s = str(ident or "").strip()
        ok, val = _try_call_shapes(fn, self._inbox_root(),
                                   session_id=ident_s, item_id=ident_s)
        if not ok or not _inbox_result_ok(val):
            self._append(self._inbox_text(
                "tui.inbox.resume_error", "Resume failed: {err}",
                err=_fmt_inbox_scalar((val or {}).get("detail")
                                      if isinstance(val, dict) else val, 200)), "error")
            return
        self._append(self._inbox_text(
            "tui.inbox.resumed", "Resume requested: {where}",
            where=_fmt_inbox_scalar(val, 200)), "system")

    def _inbox_supervision_command(self, rest: str) -> None:
        payload = self._inbox_supervision_payload()
        if payload is None:
            self._append(self._inbox_text(
                "tui.inbox.supervision_unavailable",
                "Supervision status is not available yet."), "system")
            return
        mode = str(payload.get("default_mode") or payload.get("mode") or "observe")
        promoted = payload.get("promoted") or []
        log = payload.get("observe_log") or []
        lines = [self._inbox_text("tui.inbox.supervision_title",
                                  "Supervision mode: {mode}", mode=mode)]
        if promoted:
            lines.append(self._inbox_text(
                "tui.inbox.supervision_promoted",
                "Promoted (active) triggers: {n}", n=len(promoted)))
            for tid in promoted[:10]:
                lines.append(f"  - {_fmt_inbox_scalar(tid)}")
        actionable = [r for r in log if self._inbox_actionable(r)]
        if log:
            lines.append(self._inbox_text(
                "tui.inbox.observe_count",
                "Observe log: {n} proposed trigger(s), 0 side effects",
                n=payload.get("observe_count", len(log))))
            for row in (actionable or log[-5:]):
                lines.append(
                    f"  - {row.get('observe_id', '')} [{row.get('trigger_kind', '')}] "
                    + _fmt_inbox_scalar(row.get("proposed_action") or row.get("task"), 120))
        else:
            lines.append(self._inbox_text(
                "tui.inbox.observe_empty", "Observe log is empty."))
        self._append("\n".join(_untrusted_text(ln) for ln in lines), "system")

    def _inbox_promote_command(self, trigger_id: str) -> None:
        mod = self._inbox_backend_mod(("supervision",))
        fn = _resolve_catalog_fn(mod, ("promote_trigger", "promote")) if mod else None
        if fn is None:
            self._append(self._inbox_text(
                "tui.inbox.promote_unsupported",
                "Supervision promote is not available yet."), "system")
            return
        ok, val = _try_call_shapes(
            fn, trigger_id, root=self._inbox_root(), by="tui")
        if not ok:
            self._append(self._inbox_text(
                "tui.inbox.promote_error", "Promote failed: {err}", err=str(val)), "error")
            return
        self._append(self._inbox_text(
            "tui.inbox.promoted",
            "Trigger {tid} promoted to active execution.", tid=str(trigger_id)), "system")
        self._inbox_supervision_command("")

    # --- /inbox compare: isolated attempt comparison -------------------------
    def _inbox_compare_command(self, rest: str) -> None:
        parts = rest.split(None, 1)
        sub = parts[0].lower() if parts else "status"
        rest2 = parts[1].strip() if len(parts) > 1 else ""
        mod = self._inbox_backend_mod(("attempt_compare", "attemptcompare"))
        if mod is None:
            self._append(self._inbox_text(
                "tui.inbox.compare_unavailable",
                "Attempt comparison backend is not available yet (Slice 6A module missing)."), "system")
            return
        if sub in ("preview", "run"):
            args = rest2.split()
            attempts = 2
            if "--attempts" in args:
                i = args.index("--attempts")
                try:
                    attempts = max(2, int(args[i + 1]))
                except (IndexError, ValueError):
                    pass
                args = args[:i] + args[i + 2:]
            prompt = " ".join(args).strip()
            if not prompt:
                self._append(self._inbox_text(
                    "tui.inbox.compare_usage",
                    "Usage: /inbox compare preview PROMPT [--attempts N]"), "error")
                return
            fn = _resolve_catalog_fn(mod, (
                "preview_attempts", "preview_attempt_compare",
                "attempt_compare_preview", "preview"))
            if fn is None:
                self._append(self._inbox_text(
                    "tui.inbox.compare_no_preview",
                    "The attempt-compare backend does not expose a preview yet."), "system")
                return
            ok, val = _try_call_shapes(
                fn, self._inbox_root(), task=prompt, count=attempts)
            if not ok:
                self._append(self._inbox_text(
                    "tui.inbox.compare_preview_error", "Preview failed: {err}", err=str(val)), "error")
                return
            body = val.get("preview") if isinstance(val, dict) and isinstance(val.get("preview"), dict) else (val or {})
            max_spend = body.get("combined_max_spend_usd",
                                body.get("max_spend", body.get("ceiling")))
            try:
                spend_txt = "$" + format(float(max_spend), ".2f")
            except (TypeError, ValueError):
                spend_txt = _fmt_inbox_scalar(max_spend, 40)
            self._inbox_compare_state = {
                "prompt": prompt, "attempts": attempts,
                "preview_token": str(body.get("preview_token", body.get("token", ""))),
                "max_spend": max_spend,
                "compare_id": str(body.get("compare_id", "")),
            }
            self._append(self._inbox_text(
                "tui.inbox.compare_ceiling",
                "Combined maximum spend before dispatch: {spend} ({n} attempts). "
                "Review it, then run /inbox compare confirm to dispatch.",
                spend=spend_txt, n=attempts), "system")
            return
        if sub == "confirm":
            st = getattr(self, "_inbox_compare_state", None)
            if not st or not st.get("prompt"):
                self._append(self._inbox_text(
                    "tui.inbox.compare_need_preview",
                    "Run /inbox compare preview PROMPT first; dispatch needs an acknowledged spend ceiling."), "system")
                return
            fn = _resolve_catalog_fn(mod, (
                "run_compare", "dispatch_attempt_compare",
                "run_attempt_compare", "dispatch"))
            if fn is None:
                self._append(self._inbox_text(
                    "tui.inbox.compare_no_dispatch",
                    "The attempt-compare backend does not expose dispatch yet."), "system")
                return
            ok, val = _try_call_shapes(fn, self._inbox_root(), task=st["prompt"],
                                       count=st["attempts"])
            if not ok:
                self._append(self._inbox_text(
                    "tui.inbox.compare_dispatch_error", "Dispatch failed: {err}", err=str(val)), "error")
                return
            run = val.get("run") if isinstance(val, dict) and isinstance(val.get("run"), dict) else (val or {})
            self._inbox_compare_state["run"] = run
            self._append(self._inbox_text(
                "tui.inbox.compare_dispatched",
                "Isolated attempts dispatched: {n}", n=st["attempts"]), "system")
            self._inbox_compare_status_text(run)
            return
        if sub in ("select", "integrate"):
            attempt_id = rest2.split()[0] if rest2.split() else ""
            if not attempt_id:
                self._append(self._inbox_text(
                    "tui.inbox.compare_need_attempt",
                    "Usage: /inbox compare {action} ATTEMPT_ID", action=sub), "error")
                return
            st = getattr(self, "_inbox_compare_state", {}) or {}
            run = st.get("run") or {}
            run_id = str(run.get("compare_id") or run.get("run_id")
                         or run.get("id") or st.get("compare_id") or "")
            if sub == "select":
                fn = _resolve_catalog_fn(mod, ("select_winner", "select_attempt", "select"))
                if fn is None:
                    self._append(self._inbox_text(
                        "tui.inbox.compare_no_action",
                        "The attempt-compare backend does not expose {action} yet.", action=sub), "system")
                    return
                ok, val = _try_call_shapes(fn, self._inbox_root(), run_id, attempt_id,
                                           by="tui")
            else:
                fn = _resolve_catalog_fn(mod, ("integrate", "integrate_attempt",
                                               "request_integration"))
                if fn is None:
                    self._append(self._inbox_text(
                        "tui.inbox.compare_no_action",
                        "The attempt-compare backend does not expose {action} yet.", action=sub), "system")
                    return
                ok, val = _try_call_shapes(fn, self._inbox_root(), run_id, attempt_id,
                                           verify=True, note="tui /inbox compare integrate")
            if not ok or not _inbox_result_ok(val):
                self._append(self._inbox_text(
                    "tui.inbox.compare_action_error",
                    "{action} failed: {err}", action=sub,
                    err=_fmt_inbox_scalar((val or {}).get("detail")
                                          if isinstance(val, dict) else val, 200)), "error")
                return
            updated = (val.get("comparison") if isinstance(val, dict)
                       and isinstance(val.get("comparison"), dict) else None)
            self._append(self._inbox_text(
                "tui.inbox.compare_done",
                "{action} recorded for {aid}; history, edits and budget boundaries preserved.",
                action=sub, aid=attempt_id), "system")
            self._inbox_compare_status_text(updated or run)
            return
        # status / unknown
        st = getattr(self, "_inbox_compare_state", None) or {}
        self._inbox_compare_status_text(st.get("run") or {})

    def _inbox_compare_status_text(self, run) -> None:
        attempts = run.get("attempts") if isinstance(run, dict) else None
        if not isinstance(attempts, list) or not attempts:
            self._append(self._inbox_text(
                "tui.inbox.compare_no_results", "No attempt results yet."), "system")
            return
        lines = [self._inbox_text(
            "tui.inbox.compare_results",
            "Attempt comparison {rid}:", rid=str(run.get("compare_id")
                                                 or run.get("run_id") or run.get("id") or ""))]
        for a in attempts:
            if not isinstance(a, dict):
                lines.append(f"  - {_fmt_inbox_scalar(a)}")
                continue
            label = str(a.get("attempt_id") or a.get("id") or a.get("label") or "?")
            cost = _fmt_inbox_scalar(a.get("cost", a.get("cost_usd", a.get("spend"))), 20)
            tests = _fmt_inbox_scalar(a.get("tests", a.get("test_results")), 40)
            iv = a.get("interventions", a.get("intervention_count", "?"))
            mark = " *" if (a.get("winner") or a.get("selected")) else ""
            lines.append(f"  - {label}{mark}: cost {cost} · tests {tests} · interventions {iv}")
        self._append("\n".join(_untrusted_text(ln) for ln in lines), "system")

    # --- dispatch ----------------------------------------------------------
    def handle_line(self, line: str) -> bool:
        """Handle one prompt line. Returns False when the session should end."""
        text = str(line or "").strip()
        if not text:
            return not self._quit
        if text.lower() in ("quit", "exit", "q"):
            self._request_quit()
            self._append(i18n.t("tui.goodbye", lang=self.lang), "system")
            return False
        if text.startswith("/"):
            self._slash(text)
        elif not self._reject_busy("Prompt"):
            self._route_plain_text(text)
        return not self._quit

    def _slash(self, line: str) -> None:
        parts = line[1:].split(None, 1)
        raw_cmd = parts[0] if parts else ""
        resolved = resolve_tui_command("/" + raw_cmd)
        cmd = resolved[1:] if resolved.startswith("/") else resolved
        arg = parts[1].strip() if len(parts) > 1 else ""
        # Check before echoing, mirroring a turn, switching roots or consuming
        # attachments. Inspection and live controls remain available.
        sub = arg.split(None, 1)[0].lower() if arg else ""
        if (cmd in ("undo", "checkout", "rewind", "reset", "new", "auto", "auto!",
                    "goal", "plan", "run", "fix", "fork", "clone", "update")
                or (cmd in ("branch", "switch", "resume", "arena") and arg)
                or (cmd == "campaign" and sub in ("restore", "run"))
                or (cmd == "worktree" and sub in ("merge", "cherry-pick"))
                or (cmd == "agents" and sub in ("retry", "followup"))
                or (cmd == "issue" and sub in ("start", "approve"))
                # WP-91002A: extension install/remove mutate the workspace
                # files, so they wait for an idle session like /undo does.
                or (cmd == "extensions" and sub in ("install", "remove"))
                # WP-91003: opt-in enablement writes integration config, so
                # it also waits for an idle session like the writers do.
                or (cmd in ("integrations", "ide") and sub in ("enable", "connect"))
                # WP-91002B: a trajectory export writes a file; keep it off
                # a busy session's transcript window like the other writers.
                or (cmd == "trajectories" and sub == "export")
                # WP-91004: /enterprise set|clear writes the user config, so
                # it waits for an idle session like the other writers.
                or (cmd == "enterprise" and sub in ("set", "clear"))):
            if self._reject_busy(f"/{cmd}"):
                return
        if cmd == "control":
            action, _, text = arg.partition(" ")
            self._control_action(action or "status", text, explicit_control=True)
            return
        if cmd in ("steer", "queue-next", "pause", "cancel", "hunks",
                   "retry", "revise-hunk", "compare") or (
                cmd == "resume" and not arg and (
                    self._control_remote or self._local_control().paused)):
            self._control_action(cmd, arg)
            return
        if cmd == "btw":
            # Side questions never echo into the coding transcript.
            self._btw_command(arg)
            return
        if cmd == "how":
            # Ephemeral help: zero transcript mutation / KV-cache safe.
            self._how_command(arg)
            return
        if cmd == "ask":
            self.run_ask(arg)
            return
        if cmd == "cutover":
            self._cutover_command(arg)
            return
        if cmd == "inbox":
            self._inbox_command(arg)
            return
        if cmd == "remote":
            self._remote_command(arg)
            return
        if cmd == "extensions":
            self._extensions_command(arg)
            return
        if cmd in ("integrations", "ide"):
            self._integrations_command(arg)
            return
        if cmd == "trajectories":
            self._trajectories_command(arg)
            return
        if cmd == "enterprise":
            self._enterprise_command(arg)
            return
        self._append(f"\u00bb {line}", "user")

        if cmd in ("quit", "exit", "q"):
            self._request_quit()
            self._append(i18n.t("tui.goodbye", lang=self.lang), "system")
            return
        if cmd in ("help", "h", "?"):
            self._append(help_text(self.lang), "system")
            return
        if cmd == "keys":
            self._append(keys_text(self.lang), "system")
            return
        if cmd == "map":
            self._map_command()
            return
        if cmd == "files":
            self._files_command()
            return
        if cmd == "lang":
            self._lang_command(arg)
            return
        if cmd in ("preset", "presets", "preajuste", "preajustes"):
            self._preset_command(arg)
            return
        if cmd == "persona":
            self._persona_command(arg)
            return
        if cmd == "picard":
            self._picard_command(arg)
            return
        if cmd == "a11y":
            self._a11y_command(arg)
            return
        if cmd == "image":
            self._image_command(arg)
            return
        if cmd == "attach":
            self._attach_command(arg)
            return
        if cmd == "scroll":
            self._scroll_command(arg)
            return
        if cmd == "mouse":
            self._mouse_command(arg)
            return
        if cmd in ("status", "telemetry"):
            if self._control_remote and not arg:
                self._control_action("status")
                return
            self._append(self.status_report(route_prompt=arg), "system")
            return
        if cmd == "security":
            self._security(arg)
            return
        if cmd == "autopsy":
            self._autopsy_command(arg)
            return
        if cmd == "debug-report":
            self._debug_report_command(arg)
            return
        if cmd == "bench":
            self._bench_command(arg)
            return
        if cmd == "reload":
            self._reload_packages()
            return
        if cmd == "create-skill":
            self._create_skill_command(arg)
            return
        if cmd == "theme":
            self._theme(arg)
            return
        if cmd == "cost":
            if not arg:
                # Preserve the historical no-argument /cost behavior.
                self._append(self.status_report(), "system")
            else:
                self._cost_command(arg)
            return
        if cmd == "steps":
            try:
                n = max(1, int(arg))
            except ValueError:
                self._append("Usage: /steps N", "error")
                return
            self.cfg.max_steps = n
            if self.agent is not None:
                self.agent.cfg = self.cfg
            self._append(f"max_steps = {n}", "system")
            return
        if cmd == "new":
            self.run_new(arg)
            return
        if cmd == "chat-mode":
            self._chat_mode_command(arg)
            return
        if cmd == "auto":
            self._auto_with_nudge(arg)
            return
        if cmd == "auto!":
            self.run_auto(arg)
            return
        if cmd == "goal":
            self.run_goal(arg)
            return
        if cmd == "plan":
            if arg.strip().lower() == "execute":
                self._execute_plan()
            elif arg.strip().lower() == "clear":
                self._clear_plan()
            else:
                self.show_plan(arg)
            return
        if cmd == "pin":
            self._pin(arg)
            return
        if cmd == "context":
            self._context(arg)
            return
        if cmd == "queue":
            self._queue(arg)
            return
        if cmd == "rules":
            self._rules(arg)
            return
        if cmd == "recipes":
            self._recipes_command(arg)
            return
        if cmd == "import":
            self._import_command(arg)
            return
        if cmd in ("consolidate", "compact"):
            self._consolidate()
            return
        if cmd in ("profile", "profiles"):
            if cmd == "profile" and arg.strip().lower() in (
                    "show", "run", "reset"):
                self._profiler_command(arg)
                return
            # WP-91002B: /profile lora_adapter <id-or-name>|none — show, set
            # or clear the LoRA adapter attached to the active profile.
            first_tok = arg.split(None, 1)[0].lower().replace("-", "_") \
                if arg.strip() else ""
            if cmd == "profile" and first_tok == "lora_adapter":
                self._profile_lora_command(arg)
                return
            self._profiles(arg)
            return
        if cmd == "model":
            self._model(arg)
            return
        if cmd == "models":
            self._models_command(arg)
            return
        if cmd in ("auto-delegate", "autodelegate", "auto-route", "autoroute"):
            self._toggle("auto_route_specialties", arg, "Auto-Delegate",
                         glyph="✦")
            return
        if cmd == "think":
            self._think(arg)
            return
        if cmd == "effort":
            self._effort(arg)
            return
        if cmd == "skill-doctor":
            self._skill_doctor()
            return
        if cmd in ("mode", "exec-mode"):
            self._mode(arg)
            return
        if cmd in ("loop", "bucle"):
            self._loop(arg)
            return
        if cmd == "hybrid":
            self._hybrid(arg)
            return
        if cmd == "arena":
            self._arena(arg)
            return
        if cmd == "servers":
            self._servers(arg)
            return
        if cmd == "unload":
            self._unload(arg)
            return
        if cmd == "creative":
            self._creative(arg)
            return
        if cmd == "apply":
            self._apply_toggle(arg)
            return
        if cmd == "verify":
            self._verify(arg)
            return
        if cmd in ("skills", "habilidades"):
            self._skills(arg)
            return
        if cmd == "voice":
            self._voice(arg)
            return
        if cmd == "copy":
            self._copy_command(arg)
            return
        if cmd == "auth":
            self._auth_command(arg)
            return
        if cmd == "ignore":
            self._ignore_command(arg)
            return
        if cmd == "bell":
            self._bell_command(arg)
            return
        if cmd == "think-view":
            self._live_reasoning_expanded = not bool(
                getattr(self, "_live_reasoning_expanded", False))
            self._append("reasoning view: "
                         + ("expanded" if self._live_reasoning_expanded
                            else "collapsed"), "system")
            return
        if cmd == "skill":
            self._skill(arg)
            return
        if cmd == "memory":
            self._memory(arg)
            return
        if cmd == "procs":
            self._procs(arg)
            return
        if cmd == "agents":
            self._agents_command(arg)
            return
        if cmd == "campaign":
            self._campaign(arg)
            return
        if cmd == "diff":
            self._diff_command(arg)
            return
        if cmd == "git":
            self._git(arg)
            return
        if cmd == "critic":
            self._critic(arg)
            return
        if cmd == "issue":
            self._issue_command(arg)
            return
        if cmd == "checkpoints":
            self._checkpoints(arg)
            return
        if cmd == "export":
            self._export(arg)
            return
        if cmd == "checkout":
            self._checkout(arg)
            self.refresh_diff_pane()
            return
        if cmd == "undo":
            self._undo(force="--force" in arg.split(),
                       selective="--selective" in arg.split())
            self.refresh_diff_pane()
            return
        if cmd == "sessions":
            # WP-9705: the grouped /sessions browser (read-only listing with
            # explicit pin/archive writes only).
            self._toggle_sessions_browser()
            return
        if cmd == "tree":
            self._tree(arg)
            return
        if cmd in ("branch", "switch"):
            self._branch(arg)
            return
        if cmd == "fork":
            self._fork(arg)
            return
        if cmd == "clone":
            self._clone(arg)
            return
        if cmd == "rewind":
            self._rewind(arg)
            return
        if cmd == "resume":
            self._resume(arg)
            return
        if cmd == "worktree":
            self._worktree(arg)
            return
        if cmd == "visual":
            # WP-9903: on-demand visual debugging (capture / redacted preview /
            # consent-gated send / before-after replay).
            self._visual_command(arg)
            return
        if cmd == "tools":
            self._tools_command(arg)
            return
        if cmd == "run":
            self._run_command(arg)
            return
        if cmd == "fix":
            self._fix_last_crash()
            return
        if cmd == "update":
            self._update(arg)
            return
        if cmd == "expand":
            self._expand_command(arg, expand=True)
            return
        if cmd == "collapse":
            self._expand_command(arg, expand=False)
            return
        if cmd == "reset":
            self._reset()
            return
        if cmd == "sidebar":
            self.sidebar = not self.sidebar
            shown = self.sidebar and self._size()[0] >= 100
            self._append(i18n.t("tui.sidebar.on" if shown else "tui.sidebar.off",
                                lang=self.lang), "system")
            if self.sidebar and not shown:
                self._append(i18n.t("tui.sidebar.needs_width", lang=self.lang),
                             "system")
            self._dirty = True
            return
        if cmd == "clear":
            self.transcript = []
            self.tool_cards = []
            self._tool_call_starts.clear()
            self._headless_sent = 0
            self.activity = []
            self.modified = []
            self._headless_activity_sent = 0
            self._last_model_warning = ""
            self._sr_seen_keys = set()
            self.sidebar_scroll_offset = 0
            self.scroll_to_bottom()
            self._scroll_seen_total = 0
            self._scroll_seen_width = 0
            self._append(i18n.t("tui.transcript_cleared", lang=self.lang),
                         "system")
            self._dirty = True
            return
        if self._custom_command(cmd, arg):
            return
        self._append(i18n.t("tui.unknown_command", lang=self.lang, cmd=cmd),
                     "error")

    def handle_command(self, line: str) -> bool:
        """Compatibility alias for callers that drive the session directly."""
        return self.handle_line(line)

    def _cost_command(self, arg: str) -> None:
        """Read-only `/cost session [ID]` and `/cost tree [ID]` reports."""
        parts = str(arg or "").strip().split()
        action = parts[0].lower() if parts else ""
        aliases = {
            "sesion": "session", "sesión": "session",
            "arbol": "tree", "árbol": "tree",
        }
        action = aliases.get(action, action)
        if action not in ("session", "tree") or len(parts) > 2:
            self._append(self._usage_text(
                "usage", "Usage: /cost session [ID] | /cost tree [ID]"),
                "error")
            return
        ident = parts[1] if len(parts) == 2 else None
        if action == "session":
            report = self._usage_report(
                scope="session",
                session_id=ident,
                root_task_id="" if ident is not None else None,
                refresh=True,
            )
        else:
            report = self._usage_report(
                scope="tree",
                session_id="",
                root_task_id=ident,
                refresh=True,
            )
        # Keep an explicit /cost report as the footer evidence when the TUI
        # has no active session/root binding of its own.  A failed lookup
        # clears the prior report so the footer fails closed to unknown.
        self._usage_opened_report = report if isinstance(report, dict) else None
        self._usage_opened_report_root = str(getattr(self, "root", "") or "")
        self._append_usage_text(self._usage_report_text(report, detail=True))

    def status_report(self, *, route_prompt: str = "") -> str:
        if self._control_remote and not route_prompt:
            return self._control_report(self._control_snapshot or {})
        # F-09: `/status <prompt>` routes that prompt through the same
        # three-tier intent router a real turn uses (semantic when configured,
        # heuristic otherwise) and records its telemetry, so the table below
        # shows the route/specialty/confidence/backend/CPU-ms for the prompt
        # instead of "no routing decision yet".
        prompt = " ".join(str(route_prompt or "").split())
        decision = None
        if prompt:
            try:
                from .. import intent_router
                decision = intent_router.route_intent(
                    prompt, self.root, self.cfg, pinned_mode="auto-route",
                    previous_route=self._last_route)
            except Exception:
                decision = None
            try:
                from .. import hybrid_routing
                _advice, specialty_telemetry = (
                    hybrid_routing.semantic_specialty_route(prompt, self.cfg))
                self.cfg.__dict__["_semantic_specialty_telemetry"] = (
                    specialty_telemetry if isinstance(specialty_telemetry, dict)
                    else {})
            except Exception:
                pass
        t = self.telemetry()
        bar, _color, state = _meter(t["context_utilization_pct"], 16)
        lang = self.lang
        tr = lambda key, **kw: i18n.t(f"tui.status.{key}", lang=lang, **kw)  # noqa: E731
        writes_val = tr("writes_on") if self.apply else tr("writes_off")
        creative_val = (
            "ON" if getattr(self.cfg, "creative_mode", False)
            else ("auto" if getattr(self.cfg, "creative_auto", True) else "off")
        )
        # WP-8106: show "ON (local only)" when delegation stays on local
        # profiles (auto_route_allow_hosted off), so the status is honest about
        # whether a cloud profile can be delegated to.
        if getattr(self.cfg, "auto_route_specialties", False):
            route_val = ("ON" if getattr(self.cfg, "auto_route_allow_hosted",
                                         False) else "ON (local only)")
        else:
            route_val = "OFF"
        from ..llm.thinking_wire import resolve_requested_thinking_level
        think_val = resolve_requested_thinking_level(self.cfg)
        effort_val = (
            getattr(self.cfg, "thinking_level", "default")
            if getattr(self.cfg, "thinking_level", "default") != "default"
            else (getattr(self.cfg, "reasoning_effort", "default") or "default")
        )
        streams_val = getattr(self.cfg, "max_concurrency", 0) or "auto"
        lines = [
            tr("title"),
            f"  {tr('profile'):<8}: {self.profile}",
            f"  {tr('model'):<8}: {getattr(self.cfg, 'model', '?')}",
            f"  {tr('writes'):<8}: {writes_val}",
            f"  {tr('creative'):<8}: {creative_val}",
            f"  {tr('context'):<8}: [{bar}] {t['context_utilization_pct']:.1f}% "
            f"({t['last_prompt_tokens']:,} / {t['context_tokens']:,})"
            + ("  HIGH" if state == "high" else ""),
            f"  {tr('turn'):<8}: +{t['last_prompt_tokens']:,} in / "
            f"+{t['last_completion_tokens']:,} out",
            f"  {tr('session'):<8}: {t['session_prompt_tokens']:,} in / "
            f"{t['session_completion_tokens']:,} out",
            f"  {tr('speed'):<8}: "
            + tr("speed_value",
                 last=f"{t['last_tok_per_s']:.1f}",
                 avg=f"{t['avg_tok_per_s']:.1f}"),
            f"  {tr('cache'):<8}: "
            + tr("cache_value", pct=f"{t['cache_hit_pct']:.1f}"),
            f"  {tr('folds'):<8}: {t['folds']}",
            self._hardware_perf_line(t, 120),
            f"  {tr('active'):<8}: {_active_label(t['active_model_role'])}",
            f"  {tr('routing'):<8}: "
            + tr("routing_value", route=route_val, think=think_val),
            f"  {tr('class'):<8}: "
            + tr("class_value", klass=self._model_class(),
                 effort=effort_val, streams=streams_val),
            f"  {tr('mode'):<8}: {getattr(self.cfg, 'execution_mode', 'two_phase') or 'two_phase'}"
            f" {_safe_glyph(_SWAP_ARROW, '->')} {self._resolved_execution_mode()}",
            f"  {tr('loop'):<8}: {self._loop_value()}",
        ]
        card = getattr(self.cfg, "_card", None)
        if not isinstance(card, dict):
            try:
                card = modelcard.load(self.cfg)
            except Exception:
                card = None
        if isinstance(card, dict):
            score = (card.get("measured") or {}).get("overall")
            if isinstance(score, (int, float)):
                # Cards store a 0..1 fraction from calibration; older/mock
                # cards may already hold a 10-point score. Scale only the
                # fraction so both shapes render on the same /10 scale.
                value = float(score)
                score_txt = f"{(value * 10 if value <= 1.0 else value):.1f}"
            else:
                score_txt = "?"
            lines.append(
                f"  {tr('model_card')}: "
                + tr("model_card_calibrated", score=score_txt))
            try:
                meta = modelcard.card_meta(card)
            except Exception:
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            measured_card = card.get("measured") if isinstance(
                card.get("measured"), dict) else {}
            is_image_card = (
                bool(meta.get("is_image_model"))
                or bool(card.get("is_image_model"))
                or str(card.get("modality") or "").strip().lower() == "image"
                or "image_ok" in measured_card
            )
            if "image_ok" in meta:
                image_ok = bool(meta.get("image_ok"))
            else:
                image_ok = bool(measured_card.get("image_ok"))
            if is_image_card and not image_ok:
                for detail in _image_card_failure_details(card, meta):
                    lines.append(f"  {tr('model_card')}: {detail}")
        else:
            lines.append(f"  {tr('model_card')}: {tr('model_card_none')}")
        try:
            specs = roles_mod.specialties_for(
                self.cfg, getattr(self.cfg, "active_profile", "") or "")
        except Exception:
            specs = ()
        lines.append(
            f"  {tr('specialties')}: "
            + (", ".join(specs) if specs else tr("none")))
        lines.extend(self._router_status_lines(tr, decision=decision))
        stats = t.get("stats") if isinstance(t.get("stats"), dict) else {}
        by_site = stats.get("by_site") if isinstance(stats, dict) else {}
        lines.append(f"  {tr('by_site')}")
        if isinstance(by_site, dict) and by_site:
            for site, row in sorted(by_site.items()):
                row = row if isinstance(row, dict) else {}
                lines.append(
                    f"    {site:<12} {_as_int(row.get('calls')):>3} calls  "
                    f"{_as_int(row.get('prompt_tokens')):>8,} in  "
                    f"{_as_int(row.get('completion_tokens')):>7,} out  "
                    f"{_as_int(row.get('cached_tokens')):>8,} cached")
        else:
            lines.append(f"    {tr('no_calls')}")
        if self.last_run_failure or self._perm_waiting or self._control_planes or self._prompt_queue:
            state = self._local_snapshot()
            if (state["pending_approvals"] or state["blockers"] or state["paused"]
                    or state["pending"] or state["queued"]):
                lines.extend(self._control_lines(state))
        # Explicit status/cost refreshes use an authorized read-only ledger
        # view. The summary stays separate from the live legacy telemetry.
        report = self._usage_report(refresh=True)
        lines.extend(["", self._usage_report_text(report, detail=False)])
        return "\n".join(lines)

    def _router_status_lines(self, tr, *, decision=None) -> list[str]:
        """The optional CPU semantic router: enabled state, backend, model,
        threshold, package availability, and the last routing decision.

        `decision` is the preview from `/status <prompt>`; when supplied its
        real confidence is shown even on a heuristic fallback (whose router
        confidence is 0.00), and the backend is appended to the last-route
        line so every routing field is visible."""
        cfg = self.cfg
        enabled = bool(getattr(cfg, "semantic_router_enabled", False))
        try:
            from .. import semantic_router as semantic_router_mod
            installed = bool(semantic_router_mod.router_available())
            default_model = semantic_router_mod.DEFAULT_ROUTER_MODEL
        except Exception:
            installed = False
            default_model = ""
        try:
            threshold = float(getattr(cfg, "semantic_router_threshold", 0.65))
        except (TypeError, ValueError):
            threshold = 0.65
        model = str(getattr(cfg, "semantic_router_model", "") or default_model)
        state = tr("router_on") if enabled else tr("router_off")
        backend = "model2vec" if enabled else "heuristic"
        package = tr("router_pkg_ok") if installed else tr("router_pkg_missing")
        if enabled and not installed:
            # No model2vec: the router really runs heuristic, so say that
            # instead of "ON (model2vec)" next to "package missing".
            lines = [f"  {tr('router'):<8}: fallback -> heuristic ({package})"]
        else:
            lines = [f"  {tr('router'):<8}: "
                     + tr("router_value", state=state, backend=backend,
                          model=model, threshold=f"{threshold:.2f}",
                          package=package)]
        try:
            from .. import hybrid_routing
            last = hybrid_routing.last_routing(cfg)
        except Exception:
            last = {}
        if last:
            latency = last.get("latency_ms")
            confidence = last.get("confidence")
            if decision is not None and not float(confidence or 0.0):
                # A heuristic fallback records router_confidence 0.00; the
                # decision's own confidence is the useful number to show.
                confidence = decision.confidence
            line = (
                f"  {tr('last_route'):<8}: "
                + tr("last_route_value",
                     route=last.get("route") or "-",
                     specialty=last.get("specialty") or "-",
                     confidence=f"{float(confidence or 0.0):.2f}",
                     latency="-" if latency is None else f"{float(latency):.1f}",
                     fallback=last.get("fallback_reason") or "-"))
            backend = str(last.get("backend") or "")
            if backend:
                line += f" | backend {backend}"
            lines.append(line)
        else:
            lines.append(f"  {tr('last_route'):<8}: {tr('last_route_none')}")
        return lines

    def _model_class(self) -> str:
        try:
            from .. import config as config_mod
            return config_mod.capability_profile(self.cfg)
        except Exception:
            return "?"

    def _resolved_execution_mode(self) -> str:
        try:
            from .. import config as config_mod
            return config_mod.resolve_execution_mode(self.cfg)
        except Exception:
            return "?"

    # --- session toggles ---------------------------------------------------
    def _consolidate(self) -> None:
        messages = getattr(self.agent, "_messages", None) if self.agent else None
        compact_result = None
        if messages:
            try:
                from .. import context_manager as context_manager_mod
                manager = context_manager_mod.ContextManager(
                    self.cfg,
                    provider_kind=str(getattr(self.cfg, "provider", "") or ""),
                )
                compact_result = manager.compact(
                    messages, mode="consolidate", keep_pairs=2)
                if not compact_result.prefix_preserved:
                    raise RuntimeError(
                        "context compaction changed messages[0:2]")
            except Exception as exc:
                self._append(f"compact failed: {exc}", "error")
                return
        try:
            result = memory_mod.consolidate_session(
                self.root, self.cfg, messages)
        except OSError as exc:
            self._append(f"consolidate failed: {exc}", "error")
            return
        self.resume_context = memory_mod.handoff_prompt(result["summary"],
                                                        self.root)
        self._resume_ctx_from_store = False
        try:
            if self.client is not None:
                self.client.last_prompt_tokens = int(result["after_tokens"])
        except Exception:
            pass
        # Even a telemetry-less session (headless, no client yet) must show the
        # meter drop immediately after compaction. Only the CURRENT context
        # estimate moves; the cumulative `session_prompt_tokens` is preserved
        # (ARCH-27: /compact must not reset the session-wide prompt total).
        self._event_prompt = int(result["after_tokens"])
        self._context_override = int(result["after_tokens"])
        path_display = str(result["path"])
        try:
            path_display = Path(result["path"]).resolve().relative_to(
                self.root.resolve()).as_posix()
        except Exception:
            path_display = Path(result["path"]).name
        self._append(
            f"consolidated: ~{result['before_tokens']:,} -> "
            f"~{result['after_tokens']:,} tokens\n"
            f"  next task starts from the handoff: {path_display}", "system")
        if compact_result is not None and compact_result.compacted:
            self._append(i18n.t(
                "tui.compact.result", lang=self.lang,
                before=compact_result.tokens_before,
                after=compact_result.tokens_after), "system")
        self._append(self._format_handoff_tui(result.get("summary") or ""),
                     "receipt")
        self._sync_telemetry()
        self._dirty = True

    def _format_handoff_tui(self, summary: str) -> str:
        """Render the compacted handoff as clean TUI lines (no raw `#`)."""
        lines: list[str] = []
        for raw in str(summary or "").splitlines():
            stripped = raw.strip()
            if not stripped:
                if lines and lines[-1] != "":
                    lines.append("")
                continue
            if stripped.startswith("#"):
                title = stripped.lstrip("#").strip()
                if title:
                    lines.append(title)
            elif stripped.startswith(("- ", "* ")):
                lines.append("  - " + stripped[2:].strip())
            else:
                lines.append("  " + stripped)
        while lines and lines[-1] == "":
            lines.pop()
        return "\n".join(lines)

    def _format_profiles_tui(self, rows: list[dict]) -> str:
        """Narrow-friendly profile summary: one block per profile, no rigid
        CLI table columns that shatter mid-word in the transcript."""
        lines = [f"Profiles ({len(rows)}):"]
        for p in rows:
            mark = "*" if p.get("active") else " "
            name = str(p.get("name") or "?")
            model = str(p.get("model") or "-")
            lines.append(f"{mark} {name} \u2014 {model}")
            meta: list[str] = []
            tier = str(p.get("tier") or "-")
            meta.append(f"tier {tier}")
            if p.get("is_image"):
                meta.append("fit n/a")
            else:
                fit = f"{p['fit']:.2f}" if p.get("fit") is not None else "-"
                if p.get("spread"):
                    fit += f" +-{p['spread']:.2f}"
                meta.append(f"fit {fit}")
            if p.get("eval") is not None:
                meta.append(f"eval {p['eval']:.0%}")
            if p.get("tok_per_s") is not None:
                meta.append(f"{p['tok_per_s']:.0f} tok/s")
            if p.get("context_fits"):
                meta.append(f"ctx {p['context_fits'] / 1000:.0f}k")
            status = str(p.get("status") or "-")
            if status == "ok" and p.get("age_days") is not None:
                status = f"ok ({p['age_days']:.0f}d)"
            if p.get("warnings"):
                status += " !"
            meta.append(f"status {status}")
            lines.append("  " + " \u00b7 ".join(meta))
            # WP-9806A: visible per-token rates + provenance on every row
            # (explicit "Unknown / unverified" when nothing resolved, "$0
            # local" for local GPU endpoints).
            rates = p.get("profile_rates")
            lines.append("  " + self._profile_rates_line(
                rates,
                hosted=bool(p.get("is_hosted")),
                tier=str(p.get("tier") or "")))
            tags = ", ".join(p.get("specialties") or ()) or "-"
            lines.append(f"  specialties: {tags}")
            for warning in p.get("warnings") or ():
                lines.append(
                    f"  ! {profiles_mod._compact_warning(warning)}")
        return "\n".join(lines)

    def _profile_rates_line(self, rates, *, hosted: bool = False,
                            tier: str = "") -> str:
        """`/profiles` one-liner: resolved rates + provenance/effective date
        (WP-9806A). Local GPU endpoints read "$0 local"; a missing or
        unverified resolution reads "Unknown / unverified"."""
        lang = self.lang
        tr = lambda key, **kw: i18n.t(key, lang=lang, **kw)  # noqa: E731
        local = (not hosted) and tier != "hosted"
        summary = _rates_summary_text(rates, local, tr)
        provenance = _rates_provenance_text(rates, tr)
        return tr("tui.rates.line", rates=summary, source=provenance)

    def _profile_rates_block(self, rates) -> str:
        """`/profile show` Pricing & Rates block: the same resolved rates the
        GUI editor shows, plus the provenance/effective date and a hint that
        `price_*` overrides can pin or clear the rates (WP-9806A)."""
        lang = self.lang
        tr = lambda key, **kw: i18n.t(key, lang=lang, **kw)  # noqa: E731
        name = str(getattr(self.cfg, "active_profile", "") or "")
        hosted = False
        try:
            hosted = bool(roles_mod.profile_is_hosted(self.cfg, name)) \
                if name else False
        except Exception:
            hosted = False
        local = not hosted
        lines = [
            tr("tui.profile.rates_title"),
            "  " + tr("tui.rates.line",
                      rates=_rates_summary_text(rates, local, tr),
                      source=_rates_provenance_text(rates, tr)),
            "  " + tr("tui.profile.rates_hint"),
        ]
        return "\n".join(lines)

    def _profiles(self, arg: str) -> None:
        if not arg:
            try:
                rows = profiles_mod.list_profiles(self.cfg)
            except Exception as exc:
                self._append(f"could not list profiles: {exc}", "error")
                return
            if not rows:
                self._append("No profiles defined in the config. The default "
                             "profile is in use.", "system")
                return
            self._append(self._format_profiles_tui(rows), "system")
            return
        if arg not in (getattr(self.cfg, "profiles", None) or {}):
            self._append(f"No profile named '{arg}'.", "error")
            return
        # WP-9701: a user-initiated `/profile <name>` switch (also the
        # Ctrl+P/Ctrl+L cycle target) is an explicit selection. Mark it on the
        # session cfg BEFORE derive_config resolves the policy, so the single
        # resolver honors the picked profile ahead of mode ranking
        # (model_policy_mode="balanced" can never silently substitute another
        # profile), and the derived cfg keeps the marker before LLMClient
        # binds. Internal role/scout/specialist derivations never pass through
        # here, so they stay unmarked.
        from .. import model_policy as model_policy_mod
        prev_explicit = model_policy_mod.explicit_profile_selection(self.cfg)
        model_policy_mod.mark_explicit_profile_selection(self.cfg, arg)
        try:
            new_cfg = roles_mod.derive_config(self.cfg, arg)
        except Exception as exc:
            # Half-applied switch: restore the previous explicit selection
            # ("" unmarks) so the old profile is never mislabeled.
            if prev_explicit:
                model_policy_mod.mark_explicit_profile_selection(
                    self.cfg, prev_explicit)
            else:
                self.cfg._explicit_profile = ""
                self.cfg._explicit_profile_selection = False
            self._append(f"could not switch profile: {exc}", "error")
            return
        if new_cfg is None:
            self._append(f"could not switch profile: '{arg}' is unknown.",
                         "error")
            return
        # Belt-and-braces: the derived cfg keeps the marker for the profile
        # the user actually picked, before the client binds.
        model_policy_mod.mark_explicit_profile_selection(
            new_cfg,
            str(getattr(new_cfg, "active_profile", "") or arg))
        self.cfg = new_cfg
        self.client = llm_mod.LLMClient(new_cfg)
        self._configure_client_for_tui(self.client)
        self._event_active = ""
        try:
            events_mod.attach(self.client, events_mod.get(self.root, new_cfg))
        except Exception:
            pass
        if self.idx is not None:
            self.agent = agent_mod.Agent(self.idx, self.client, new_cfg)
        self._attach_runtime()
        self._sync_telemetry()
        self._append(f"now using profile {new_cfg.active_profile} "
                     f"(model {new_cfg.model}, effort "
                     f"{getattr(new_cfg, 'reasoning_effort', 'default')})",
                     "system")
        self._dirty = True

    def _profile_is_image(self, name: str) -> bool:
        """True when profile `name` is an image generator (no chat surface).

        Such a profile must never be a Ctrl+P/Ctrl+L target: switching the
        coding model to an image-only endpoint would leave the session unable
        to answer. Detection is best-effort and never raises.
        """
        try:
            body = (getattr(self.cfg, "profiles", None) or {}).get(name) or {}
            modality = str(body.get("modality") or "").strip()
            model = str(body.get("model") or "")
            from .. import imagegen
            if modality or model:
                return bool(imagegen.is_image_model(
                    model, modality=modality or None))
            from .. import modelcard
            from .. import roles as roles_mod
            card = roles_mod._profile_card(self.cfg, name)
            return bool(modelcard._card_is_image(card or {}))
        except Exception:
            return False

    def _endpoint_is_strictly_local(self, base: str) -> bool:
        """Host-first locality for the Ctrl+P guard (B-38/H5-36).

        `config._endpoint_is_local(base, provider)` trusts an explicit local
        provider label, so a hosted profile that inherits the config's
        `provider = "lemonade"` while pointing at `api.deepseek.com` would look
        local. For the cycle/badge safety check a named public host is hosted
        regardless of that label; loopback/LAN IPs and `*.local` names stay
        local, and a single-label intranet hostname is treated as local.
        """
        base = str(base or "").strip()
        if not base:
            return True
        try:
            import ipaddress

            from ..config import _LOCAL_HOSTS, _endpoint_is_local, _hostname
            host = _hostname(base)
            if not host or host in _LOCAL_HOSTS or host.endswith(".local"):
                return True
            try:
                addr = ipaddress.ip_address(host)
            except ValueError:
                addr = None
            if addr is not None:
                return bool(_endpoint_is_local(base, ""))
            return "." not in host
        except Exception:
            return True

    def _profile_is_local(self, name: str) -> bool:
        """True when profile `name` points at a local/self-hosted endpoint.

        A profile that names no `base_url` is treated as local/eligible: the
        cycle cannot know it is hosted, and callers such as the profile-cycle
        tests use bare profile dicts. Only an explicit non-local URL is
        excluded (B-38/H5-36 local-only guard).
        """
        try:
            body = (getattr(self.cfg, "profiles", None) or {}).get(name) or {}
            base = str(body.get("base_url") or "").strip()
            if not base:
                return True
            return self._endpoint_is_strictly_local(base)
        except Exception:
            return True

    def _current_target_is_local(self) -> bool:
        """Whether the ACTIVE target is local (profile URL, else config URL)."""
        try:
            active = str(getattr(self.cfg, "active_profile", "") or "")
            body = (getattr(self.cfg, "profiles", None) or {}).get(active) or {}
            base = str(body.get("base_url")
                       or getattr(self.cfg, "base_url", "") or "").strip()
            if not base:
                return True
            return self._endpoint_is_strictly_local(base)
        except Exception:
            return True

    def _cycle_profile(self, delta: int) -> None:
        """Cycle configured profiles only at safe turn boundaries (TUI-04:
        gated on `_task_running`, not the session-lifetime `_running`).

        B-38/H5-36: while `auto_route_allow_hosted` is off and the session is
        on a local target, the cycle candidate list is local chat profiles
        only. One keypress can therefore never silently land on a paid hosted
        API (or an image-only profile). An explicit `/profile <name>` still
        switches anywhere on purpose.
        """
        if bool(getattr(self, "_task_running", False)
                or getattr(self, "_busy", False)):
            self._append("Cannot switch model mid-run; wait for turn to finish.",
                         "system")
            self._dirty = True
            return
        profiles = list((getattr(self.cfg, "profiles", None) or {}).keys())
        if not profiles:
            self._append("No configured profiles to cycle.", "system")
            return
        allow_hosted = bool(getattr(self.cfg, "auto_route_allow_hosted", False))
        if not allow_hosted and self._current_target_is_local():
            eligible = [name for name in profiles
                        if self._profile_is_local(name)
                        and not self._profile_is_image(name)]
            if not eligible:
                self._append("No local chat profiles to cycle; hosted routing "
                             "is off (set auto_route_allow_hosted = true to "
                             "include them).", "system")
                self._dirty = True
                return
            profiles = eligible
        active = str(getattr(self.cfg, "active_profile", "") or "")
        if active in profiles:
            index = profiles.index(active)
        else:
            index = -1 if delta >= 0 else 0
        target = profiles[(index + int(delta)) % len(profiles)]
        self._profiles(target)

    def _skill_doctor(self) -> None:
        report = skills_mod.skill_doctor(self.root, self.cfg)
        self._append(
            f"Skill doctor: {len(report.entries)} skills, "
            f"{report.total_tokens} tokens total "
            f"(active budget ~{report.active_budget_tokens} tokens).",
            "system")
        for row in report.entries:
            warnings = f" — {', '.join(row.warnings)}" if row.warnings else ""
            last = row.last_triggered_at or "never"
            self._append(
                f"{row.name} [{row.scope}]: {row.tokens} tokens, "
                f"{row.trigger_count} triggers, last {last}{warnings}",
                "system")
        self._dirty = True

    # --- WP-9805A: structured failure diagnosis & redacted bug reports -------

    @staticmethod
    def _autopsy_truncate(text: str, max_lines: int = 40) -> str:
        """Bound a multi-line report for the transcript pane."""
        lines = str(text or "").splitlines()
        if len(lines) <= max_lines:
            return "\n".join(lines)
        return "\n".join(lines[:max_lines]) + "\n… (+%d more lines)" % (
            len(lines) - max_lines)

    def _autopsy_command(self, arg: str) -> None:
        """/autopsy [RUN_ID]: the shared WP-9805A structured diagnostic record.

        Read-only, 100% offline: zero model calls and zero network calls.
        Classification comes strictly from structured event/doctor fields,
        never from model prose (WP-9805A structured-only invariant). Works
        with no active project too: `root=None` yields the offline
        unknown/healthy record instead of a refusal."""
        lang = self.lang
        tr = lambda key, **kw: i18n.t(f"tui.autopsy.{key}", lang=lang, **kw)  # noqa: E731
        from .. import autopsy as autopsy_mod

        tokens = str(arg or "").strip().split()
        if len(tokens) > 1:
            self._append(tr("usage"), "system")
            return
        run_id = tokens[0] if tokens else "last"
        root = Path(self.root) if self.root else None
        # --- shared structured diagnostic record (WP-9805A) ------------------
        record: dict | None = None
        builder = getattr(autopsy_mod, "build_diagnostic_record", None)
        if builder is not None:
            try:
                record = dict(builder(root, run_id or "last", self.cfg,
                                      include_doctor=self.cfg is not None,
                                      timeline_limit=40))
            except Exception:
                record = None
        if record is not None:
            failure = str(record.get("failure_class") or "unknown")
            label_key = f"diag.class.{failure}"
            failure_label = i18n.t(label_key, lang=lang)
            if failure_label == label_key:
                failure_label = failure
            healthy = bool(record.get("healthy"))
            status_word = str(record.get("status") or "")
            state = {"healthy": tr("healthy"),
                     "failed": tr("status_failed"),
                     "unknown": tr("status_unknown")}.get(
                status_word, tr("not_healthy") if status_word
                else (tr("healthy") if healthy else tr("status_unknown")))
            lines = [tr("header", run=run_id or "last"),
                     tr("failure_class", failure=failure_label),
                     tr("status", state=state),
                     tr("zero_calls")]
            facts = [str(f) for f in (record.get("observed_facts") or ())]
            for fact in facts[:8]:
                lines.append("  - " + fact)
            ids = [str(i) for i in (record.get("evidence_ids")
                    or record.get("cited_evidence") or ())]
            if ids:
                lines.append(tr("evidence_ids", ids=", ".join(ids[:12])))
            next_check = str(record.get("next_read_only_check") or "")
            if not next_check:
                checks = [str(c) for c in (record.get("next_read_only_checks")
                                           or ())]
                next_check = checks[0] if checks else ""
            if next_check:
                lines.append(tr("next_check", check=next_check))
            timeline = list(record.get("timeline") or ())
            if timeline:
                lines.append(tr("timeline_summary",
                                count=len(timeline)))
                for item in timeline[:5]:
                    if isinstance(item, dict):
                        bits = [str(item.get("id") or ""),
                                str(item.get("kind") or ""),
                                str(item.get("failure_class") or "")]
                        lines.append("  - " + " ".join(
                            b for b in bits if b).strip())
            recovery = [str(r) for r in (record.get("recovery") or ())]
            if recovery:
                lines.append(tr("recovery"))
                for row in recovery[:6]:
                    lines.append("  - " + row)
        else:
            lines = []
        # --- legacy typed-event autopsy (kept for parity with the CLI) -------
        if root is not None:
            try:
                result = autopsy_mod.autopsy(root, run_id or "last")
                if not record:
                    lines.append(tr("header", run=run_id or "last"))
                lines.append(tr("category", category=i18n.t(
                    f"autopsy.category.{result.category}", lang=lang)))
                for item in result.evidence:
                    lines.append("  " + autopsy_mod.render_evidence(item))
                if result.incomplete:
                    lines.append(tr("incomplete"))
                lines.append(tr("next"))
                for code in result.next_steps:
                    lines.append("  - " + i18n.t(f"autopsy.next.{code}",
                                                 lang=lang))
            except Exception as exc:
                if not record:
                    self._append(tr("failed", error=str(exc)), "error")
                    self._dirty = True
                    return
        elif not record:
            # No project AND no structured-record builder: keep the old guard.
            self._append(tr("no_project"), "system")
            self._dirty = True
            return
        self._append(self._autopsy_truncate("\n".join(lines)), "system")
        self._dirty = True

    def _debug_report_command(self, arg: str) -> None:
        """/debug-report [json|recheck]: the redacted, shareable bug report.

        Local-first: the deterministic packet and Markdown are produced with
        zero model calls and zero network calls (model synthesis is never used
        from the TUI default path). `recheck` re-runs the full redaction
        pipeline over the generated Markdown and reports every scrub, so a
        manual edit that re-introduces a secret or private path is caught
        before the report leaves the machine. Nothing is ever uploaded from
        the TUI: you copy the text yourself."""
        lang = self.lang
        tr = lambda key, **kw: i18n.t(f"tui.debug_report.{key}", lang=lang, **kw)  # noqa: E731
        from .. import autopsy as autopsy_mod

        tokens = str(arg or "").strip().lower().split()
        as_json = "json" in tokens
        recheck = "recheck" in tokens
        if any(tok not in ("json", "recheck") for tok in tokens):
            self._append(tr("usage"), "system")
            return
        root = Path(self.root) if self.root else None
        cfg = self.cfg
        try:
            report = autopsy_mod.generate_debug_report(
                root, cfg, run_id="last", client=None, use_model=False)
        except Exception as exc:
            self._append(tr("failed", error=str(exc)), "error")
            self._dirty = True
            return
        stats = dict(report.redaction_stats or {})
        text = report.markdown
        if recheck:
            # Post-edit recheck analog: run the backend redaction gate over
            # the finished Markdown. Any secret/path that survived (or a later
            # edit re-introduced) is scrubbed here and counted.
            gate = getattr(autopsy_mod, "recheck_redaction", None)
            if gate is not None:
                result = gate(report.markdown, root=root)
                second_count = int(result.get("count") or 0)
                cleaned = str(result.get("text") or "")
                findings = [f"{f.get('kind', '?')}={f.get('count', '?')}"
                            for f in (result.get("findings") or ())]
            else:  # very old backend: fall back to the raw pipeline
                second: dict[str, int] = {}
                cleaned = autopsy_mod.redact_debug_text(
                    report.markdown, root=root, stats=second)
                second_count = sum(second.values())
                findings = [f"{k}={v}" for k, v in sorted(second.items()) if v]
            if second_count:
                self._append(tr("recheck_scrubbed",
                                counts=", ".join(findings) or "1"), "warn")
                # Show the post-recheck text, not the leftover-bearing draft.
                text = cleaned
            else:
                self._append(tr("recheck_clean"), "system")
        if as_json:
            payload = autopsy_mod.debug_report_payload(report)
            payload["redaction_stats"] = stats
            text = json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str)
        header = tr("json_header") if as_json else tr(
            "header", redacted=sum(stats.values()) if stats else 0)
        self._append(header, "system")
        self._append(self._autopsy_truncate(text, max_lines=120), "system")
        self._append(tr("redacted_note"), "system")
        self._dirty = True

    def _models_command(self, arg: str) -> None:
        """`/models [ID]`: alias for listing configured/available models, or
        switching directly to an id just like `/model ID`. `catalog ...`
        dispatches to the signed out-of-band catalog lifecycle (WP-9806B)."""
        text = str(arg or "").strip()
        if text:
            parts = text.split()
            if parts[0].lower() == "catalog":
                self._models_catalog_command(" ".join(parts[1:]))
                return
            self._model(text)
            return
        lines = [f"Active model: {getattr(self.cfg, 'model', '?')}"
                 f" (profile {self.profile})"]
        try:
            rows = profiles_mod.list_profiles(self.cfg)
        except Exception as exc:
            rows = []
            lines.append(f"  ! could not list profiles: {exc}")
        if rows:
            lines.append(f"Profiles ({len(rows)}):")
            for row in rows:
                mark = "*" if row.get("active") else " "
                model_id = str(row.get("model") or "-")
                server = str(row.get("server") or "")
                suffix = f" @ {server}" if server else ""
                lines.append(f"  {mark} {row.get('name')} \u2014 {model_id}{suffix}")
        else:
            base = str(getattr(self.cfg, "base_url", "") or "")
            lines.append(f"  - {getattr(self.cfg, 'model', '?')}"
                         + (f" @ {base}" if base else ""))
            lines.append("  No named profiles configured; use /model ID to switch.")
        self._append("\n".join(lines), "system")

    def _models_catalog_command(self, arg: str) -> None:
        """`/models catalog status|check|preview [FILE]|apply [FILE]|pin REV|
        import FILE|rollback`: drive the signed out-of-band model catalog
        (WP-9806B) through the real `pedacito.model_catalog` API. Local file
        arguments (preview FILE / apply FILE / import FILE) never touch the
        network; check / preview without FILE / apply without FILE fetch the
        configured bundle URL and are refused while offline. Every failure is
        reported as readable text, never raised."""
        from .. import i18n as i18n_mod
        from .. import model_catalog

        lang = self.lang

        def tr(key, **kw):
            return i18n_mod.t("tui.models.catalog." + key, lang=lang, **kw)

        words = str(arg or "").split()
        action = words[0].lower() if words else "status"
        rest = words[1:]
        known = ("status", "check", "preview", "apply", "pin", "import",
                 "rollback")
        if action in ("", "help"):
            self._append(tr("usage"), "system")
            return
        if action not in known:
            self._append(tr("unknown_action", action=action), "error")
            self._append(tr("usage"), "system")
            return
        if action == "pin" and not rest:
            self._append(tr("pin_usage"), "error")
            return
        if action == "import" and not rest:
            self._append(tr("import_usage"), "error")
            return

        bundle_text = ""
        if action in ("preview", "apply", "import") and rest:
            path = Path(" ".join(rest))
            try:
                bundle_text = path.read_text(encoding="utf-8")
            except OSError as exc:
                self._append(tr("import_read_failed", path=str(path),
                                detail=str(exc)[:200]), "error")
                return
            if not bundle_text.strip():
                self._append(tr("import_empty"), "error")
                return

        # Resolve the real Slice 5A API per source: a FILE argument stays
        # local (bundle functions); without one, check/preview/apply go
        # through the configured bundle URL and must respect offline mode.
        # `cfg` always travels as a keyword, never positionally, so the
        # kwarg-based call below can never collide with it.
        if action == "preview" and bundle_text:
            fn = _resolve_catalog_fn(model_catalog,
                                     _CATALOG_FN_CANDIDATES["preview"])
            args: tuple = (bundle_text,)
        elif action == "preview":
            fn = _resolve_catalog_fn(model_catalog,
                                     _CATALOG_FN_CANDIDATES["preview_check"])
            args = ()
        elif action == "apply" and bundle_text:
            fn = _resolve_catalog_fn(model_catalog,
                                     _CATALOG_FN_CANDIDATES["apply_bundle"])
            args = (bundle_text,)
        elif action == "apply":
            fn = _resolve_catalog_fn(model_catalog,
                                     _CATALOG_FN_CANDIDATES["apply"])
            args = ()
        else:
            fn = _resolve_catalog_fn(model_catalog,
                                     _CATALOG_FN_CANDIDATES[action])
            if action == "pin":
                args = (rest[0],)
            elif action == "import":
                args = (bundle_text,)
            else:  # status / check / rollback
                args = ()
        if fn is None:
            self._append(tr("unavailable"), "error")
            return
        if action in ("check",) or (action in ("preview", "apply")
                                    and not bundle_text):
            if _catalog_offline(self.cfg):
                self._append(tr("offline_check"), "system")
                return
        kwargs: dict = {"cfg": self.cfg}
        if action == "import":
            # `/models catalog import FILE` verifies AND activates; the bare
            # library default only previews.
            kwargs["apply"] = True
        try:
            res = _call_catalog_fn(fn, *args, **kwargs)
        except Exception as exc:  # never crash the transcript loop
            self._append(tr("failed", action=action,
                            detail=f"{type(exc).__name__}: {str(exc)[:200]}"),
                         "error")
            return
        self._append(self._format_catalog_result(action, res, tr), "system")

    def _format_catalog_result(self, action: str, res, tr) -> str:
        """Human-readable `/models catalog` output from the real
        `pedacito.model_catalog` result mappings (diff fields are lists of
        model keys plus a `pricing_changes` list of {key, old, new})."""
        if res is None:
            return tr("unavailable")
        if isinstance(res, str):
            return res
        if not isinstance(res, dict):
            return tr("done")

        def err_text() -> str:
            detail = (str(res.get("error") or res.get("detail") or "").strip()
                      or tr("failed", action=action, detail="?"))
            known = res.get("known_revisions")
            if known:
                detail += f" (known: {', '.join(str(k) for k in known)})"
            return detail

        if res.get("ok") is False:
            return tr("failed", action=action, detail=err_text())
        active = res.get("active") if isinstance(res.get("active"), dict) else {}
        rev = str(res.get("active_revision") or res.get("to_revision")
                  or active.get("revision") or "").strip()
        if action == "status":
            lines = []
            if rev or active:
                head = tr("status_header", revision=rev or "?",
                          schema=str(active.get("schema_version") or "?"))
                eff = str(active.get("effective_date") or "").strip()
                if eff:
                    head += " \u00b7 " + tr("status_effective", date=eff)
                verified = str(active.get("verified_at") or "").strip()
                if verified:
                    head += " \u00b7 " + tr("status_verified",
                                           date=verified[:10])
                lines.append(head)
                lines.append(tr("status_source",
                                source=str(active.get("source") or "?")))
                count = active.get("entry_count")
                if count is not None:
                    lines.append(tr("status_entries", count=count))
                if not active.get("signature_verified", True):
                    lines.append(tr("status_unverified"))
            else:
                lines.append(tr("status_none"))
            pinned = res.get("pinned")
            if isinstance(pinned, dict):
                pinned = pinned.get("revision") or ""
            if pinned:
                lines.append(tr("status_pinned", revision=str(pinned)))
            else:
                lines.append(tr("status_unpinned"))
            for key, msg_key in (("cache_path", "status_cache"),
                                 ("lkg_path", "status_lkg")):
                val = str(res.get(key) or "").strip()
                if val:
                    lines.append(tr(msg_key, path=val))
            if res.get("offline"):
                lines.append(tr("status_offline"))
            last_err = str(res.get("last_error") or "").strip()
            if last_err:
                lines.append(tr("status_last_error", detail=last_err))
            return "\n".join(lines)
        if action == "check":
            if res.get("offline") and not res.get("checked"):
                return tr("offline_check")
            if res.get("update_available"):
                body = tr("check_available",
                          revision=str(res.get("to_revision") or "?"))
                return "\n".join([body] + _catalog_diff_lines(res, tr))
            return tr("check_same", revision=rev or "?")
        if action == "preview":
            head = tr("preview_head",
                      from_rev=str(res.get("from_revision") or "?"),
                      to_rev=str(res.get("to_revision") or "?"))
            return "\n".join([head] + _catalog_diff_lines(res, tr))
        if action == "pin":
            if res.get("pinned") is None:
                return tr("pin_cleared")
            body = tr("pin_done", revision=str(res.get("pinned") or rev or "?"))
            if res.get("activated"):
                body += " " + tr("pin_activated")
            return body
        if action == "rollback":
            return tr("rollback_done", revision=rev or "?")
        if action in ("apply", "import"):
            if res.get("unchanged"):
                return tr("apply_unchanged", revision=rev or "?")
            if res.get("applied"):
                label = tr("import_done" if action == "import" else "apply_done",
                           revision=rev or "?")
                return "\n".join([label] + _catalog_diff_lines(res, tr))
            if res.get("previewed") or res.get("valid"):
                head = tr("preview_head",
                          from_rev=str(res.get("from_revision") or "?"),
                          to_rev=str(res.get("to_revision") or "?"))
                return "\n".join([head] + _catalog_diff_lines(res, tr))
            return tr("done")
        return tr("done")

    def _model(self, arg: str) -> None:
        if not arg:
            self._append(f"model: {getattr(self.cfg, 'model', '?')}",
                         "system")
            return
        new_cfg = copy.copy(self.cfg)
        new_cfg.model = arg
        new_cfg.active_profile = ""
        new_cfg.sources = dict(getattr(self.cfg, "sources", {}) or {})
        new_cfg.sources["model"] = "/model"
        try:
            self.client = llm_mod.LLMClient(new_cfg)
        except Exception as exc:
            self._append(f"could not create a client for {arg}: {exc}",
                         "error")
            return
        self.cfg = new_cfg
        self._event_active = ""
        try:
            events_mod.attach(self.client, events_mod.get(self.root, new_cfg))
        except Exception:
            pass
        if self.idx is not None:
            self.agent = agent_mod.Agent(self.idx, self.client, new_cfg)
        self._attach_runtime()
        self._sync_telemetry()
        badge = self._model_fit_badge(arg)
        suffix = f" \u2014 fit: {badge}" if badge else ""
        self._append(f"now using model {arg}{suffix}", "system")

    def _scroll_command(self, arg: str) -> None:
        parts = arg.split()
        action = parts[0].lower() if parts else ""
        try:
            amount = int(parts[1]) if len(parts) > 1 else None
        except ValueError:
            amount = None
        height = self._size()[1]
        half = max(1, self._transcript_viewport_height(height) // 2)
        side_half = max(1, self._body_height(height) // 2)
        if action in ("", "status"):
            self._append(
                f"scroll: {self.scroll_offset} line(s) back; "
                f"sidebar {self.sidebar_scroll_offset} line(s); "
                f"max {self.max_scroll()}", "system")
            return
        target = self.scroll_offset
        if action in ("up", "back"):
            target = self.scroll_transcript(
                amount if amount is not None else half)
        elif action in ("down", "forward"):
            target = self.scroll_transcript(
                -(amount if amount is not None else half))
        elif action == "top":
            target = self.scroll_to_top()
        elif action in ("bottom", "live"):
            target = self.scroll_to_bottom()
            self.sidebar_scroll_offset = 0
        elif action == "sidebar-up":
            self.scroll_sidebar(amount if amount is not None else side_half)
        elif action == "sidebar-down":
            self.scroll_sidebar(-(amount if amount is not None else side_half))
        else:
            try:
                target = max(0, min(self.max_scroll(), int(action)))
            except ValueError:
                self._append("Usage: /scroll up|down|top|bottom|N", "error")
                return
        self._append(f"scroll: {target} line(s) back "
                     f"(live bottom = 0)", "system")
        # The receipt itself must not perturb the requested scripted position.
        if action == "top":
            self.scroll_to_top()
        elif action in ("bottom", "live"):
            self.scroll_to_bottom()
        elif action not in ("sidebar-up", "sidebar-down"):
            self.scroll_to_bottom()
            self.scroll_transcript(target)

    def _mouse_command(self, arg: str) -> None:
        value = arg.strip().lower()
        if value in ("", "toggle"):
            self._toggle_mouse()
        elif value in ("on", "true", "yes", "1", "sgr"):
            self._toggle_mouse(True)
        elif value in ("off", "false", "no", "0", "native"):
            self._toggle_mouse(False)
        else:
            self._append("Usage: /mouse [on|off]", "error")

    def _toggle(self, attr: str, arg: str, label: str, *,
                glyph: str = "") -> None:
        value = arg.strip().lower()
        if value in ("", "toggle"):
            setattr(self.cfg, attr, not bool(getattr(self.cfg, attr, False)))
        elif value in ("on", "true", "yes", "1"):
            setattr(self.cfg, attr, True)
        elif value in ("off", "false", "no", "0"):
            setattr(self.cfg, attr, False)
        else:
            self._append(f"Usage: /{label.lower().replace(' ', '-')} on|off",
                         "error")
            return
        try:
            self.cfg.sources[attr] = "tui toggle"
        except Exception:
            pass
        prefix = f"{_safe_glyph(glyph, '*')} " if glyph else ""
        self._append(f"{prefix}{label}: "
                     f"{'ON' if getattr(self.cfg, attr, False) else 'OFF'}",
                     "system")

    def _think(self, arg: str) -> None:
        """`/think [default|off|on|low|medium|high|xhigh]`: inspect or set the
        live session thinking level for the active model."""
        from .. import thinking as thinking_mod
        from ..llm.thinking_wire import (
            build_thinking_wire,
            resolve_requested_thinking_level,
        )

        raw_model = str(getattr(self.cfg, "model", "") or "")
        clean_model, _ = thinking_mod.parse_inline_thinking(raw_model)
        model_id = clean_model or raw_model
        base_url = str(getattr(self.cfg, "base_url", "") or "")
        provider = str(getattr(self.cfg, "provider", "") or "")
        server_kind = str(getattr(self.cfg, "server_kind", "") or "")
        card = getattr(self.cfg, "_card", None)
        spec = thinking_mod.resolve_thinking_spec(
            model_id, base_url=base_url, provider=provider,
            server_kind=server_kind,
            model_card=card if isinstance(card, dict) else None,
            cfg=self.cfg)

        value = arg.strip().lower()
        if not value:
            inline_eff = (getattr(self.client, "inline_effort", "")
                          if self.client is not None else "")
            requested = resolve_requested_thinking_level(
                self.cfg, inline_effort=inline_eff)
            effective = (
                "default" if requested == "default"
                else (spec.clamp_level(requested)
                      if spec.supports_thinking else requested)
            )
            ceiling = thinking_mod.max_thinking_ceiling(self.cfg)
            options = spec.dropdown_options()
            supported_txt = (
                "N/A (non-thinking)"
                if spec.mode == "none" or not options
                else " | ".join(options)
            )
            hint_level = (
                spec.levels[0]
                if requested == "default" and spec.levels and not spec.ui_hint
                else requested
            )
            wire = build_thinking_wire(
                self.cfg, level=hint_level, spec=spec,
                server_kind=server_kind, provider_id=provider)
            hint = spec.ui_hint or wire.ui_hint
            configured = str(getattr(self.cfg, "thinking_level", "default")
                             or "default")
            lines = [
                f"Thinking: {effective} (configured: {configured})",
                f"Model: {model_id} | mode: {spec.mode} | supported: {supported_txt}",
            ]
            if ceiling:
                lines.append(f"Ceiling (max_thinking_level): {ceiling}")
            if hint:
                lines.append(f"Note: {hint}")
            lines.append("Usage: /think [default|off|on|low|medium|high|xhigh]")
            self._append("\n".join(lines), "system")
            return

        if value == "toggle":
            norm = ("on" if bool(getattr(self.cfg, "disable_thinking", False))
                    else "off")
        elif value == "auto":
            norm = "default"
        else:
            norm = thinking_mod.normalize_level(value)
        if norm not in thinking_mod.CANONICAL_THINKING_LEVELS:
            self._append(
                "Usage: /think [default|off|on|low|medium|high|xhigh]",
                "error",
            )
            return

        if spec.mode == "none":
            if norm == "default":
                self.cfg.thinking_level = "default"
                self.cfg.disable_thinking = False
                self.cfg.reasoning_effort = "default"
                try:
                    self.cfg.sources["thinking_level"] = "tui /think"
                except Exception:
                    pass
                self._append(
                    f"Thinking: default (model '{model_id}' is non-thinking; mode: none)",
                    "system",
                )
                return
            self._append(
                f"Model '{model_id}' does not support thinking controls "
                "(mode: none; supported: N/A (non-thinking)).",
                "error",
            )
            return

        if spec.mode == "always_on_levels" and norm == "off":
            valid = ", ".join(spec.levels)
            self._append(
                f"Model '{model_id}' is always-thinking ({spec.mode}) and "
                f"cannot be turned off. Valid levels: {valid}.",
                "error",
            )
            return

        if norm == "default":
            capped = "default"
            effective = "default"
        else:
            capped = resolve_requested_thinking_level(
                self.cfg, thinking_level=norm)
            effective = spec.clamp_level(capped)

        if self.client is not None and hasattr(self.client, "inline_effort"):
            self.client.inline_effort = ""
        self.cfg.thinking_level = effective
        self.cfg.disable_thinking = (effective == "off")
        self.cfg.reasoning_effort = (
            "max" if effective == "xhigh"
            else ("default" if effective == "on" else effective)
        )
        try:
            self.cfg.sources["thinking_level"] = "tui /think"
            self.cfg.sources["disable_thinking"] = "tui /think"
            self.cfg.sources["reasoning_effort"] = "tui /think"
        except Exception:
            pass

        wire = build_thinking_wire(
            self.cfg, level=effective, spec=spec,
            server_kind=server_kind, provider_id=provider)
        hint = spec.ui_hint or wire.ui_hint
        notes: list[str] = []
        if norm != "default" and capped != norm:
            ceiling = thinking_mod.max_thinking_ceiling(self.cfg)
            notes.append(f"clamped by max_thinking_level ({ceiling})")
        elif norm != "default" and effective != capped:
            notes.append(f"clamped to {spec.mode} spec ({effective})")
        if hint:
            notes.append(hint)
        label = ("OFF" if effective == "off"
                 else ("ON" if effective == "on" else effective))
        msg = f"Thinking: {label} ({spec.mode})"
        if notes:
            msg += " \u2014 " + "; ".join(notes)
        self._append(msg, "system")

    def _effort(self, arg: str) -> None:
        """`/effort [default|off|minimal|low|medium|high|max]`: compatibility
        alias delegating to the unified thinking-level logic."""
        from .. import thinking as thinking_mod
        from ..llm.thinking_wire import resolve_requested_thinking_level

        value = arg.strip().lower()
        if not value:
            current = str(getattr(self.cfg, "reasoning_effort", "default")
                          or "default")
            self._append(
                f"Reasoning effort: {current}\n"
                "Usage: /effort default|off|minimal|low|medium|high|max", "system")
            return
        if value in ("auto", "none"):
            value = "off" if value == "none" else "default"
        if value not in ("default", "off", "on", "minimal", "low", "medium",
                         "high", "max", "xhigh"):
            self._append(
                "Usage: /effort default|off|minimal|low|medium|high|max",
                "error")
            return
        if self.client is not None:
            self.client.inline_effort = ""
        canonical = thinking_mod.normalize_level(value)
        if canonical == "default":
            unified = "default"
            legacy = "default"
        else:
            unified = resolve_requested_thinking_level(
                self.cfg, thinking_level=canonical)
            if value in ("minimal", "low", "medium", "high", "max", "off"):
                from ..llm.client import resolve_effective_effort
                legacy = resolve_effective_effort(self.cfg, cli_effort=value)
            else:
                legacy = ("max" if unified == "xhigh"
                          else ("default" if unified == "on" else unified))
        self.cfg.reasoning_effort = legacy
        self.cfg.thinking_level = unified
        self.cfg.disable_thinking = (unified == "off")
        try:
            self.cfg.sources["reasoning_effort"] = "tui /effort"
            self.cfg.sources["thinking_level"] = "tui /effort"
            self.cfg.sources["disable_thinking"] = "tui /effort"
        except Exception:
            pass
        klass = ""
        try:
            from .. import config as config_mod
            klass = config_mod.capability_profile(self.cfg)
        except Exception:
            pass
        self._append(
            f"Reasoning effort: {legacy}"
            + (f" ({klass})" if klass else "")
            + (" \u2014 no field is sent at default"
               if legacy == "default" else
               " \u2014 sent as reasoning_effort, clamped by "
               "max_effort_level"),
            "system")

    def _mode(self, arg: str) -> None:
        """`/mode [two_phase|interleaved|auto|direct|micro_step|deep_refactor]`
        (alias `/exec-mode`): switch the task execution engine live. No
        argument shows the configured mode and what it resolves to for the
        active model."""
        from .. import config as config_mod
        value = arg.strip().lower().replace("-", "_")
        usage = ("Usage: /mode two_phase|interleaved|auto|direct|"
                 "micro_step|deep_refactor")
        if not value:
            current = str(getattr(self.cfg, "execution_mode", "two_phase")
                          or "two_phase")
            self._append(
                f"Execution mode: {current} "
                f"(resolved: {self._resolved_execution_mode()})\n{usage}",
                "system")
            return
        if value not in ("two_phase", "interleaved", "auto", "direct",
                         "micro_step", "deep_refactor"):
            self._append(usage, "error")
            return
        self.cfg.execution_mode = value
        try:
            self.cfg.sources["execution_mode"] = "tui /mode"
        except Exception:
            pass
        try:
            resolved = config_mod.resolve_execution_mode(self.cfg)
        except Exception:
            resolved = value
        self._append(f"Execution mode: {value} (resolved: {resolved})",
                     "system")

    _LOOP_MODES = ("auto", "two_phase", "interleaved", "direct",
                   "micro_step", "deep_refactor")

    def _loop_value(self, override: str | None = None) -> str:
        """The `<mode> (<why>)` half of the loop line for /loop and /status."""
        from .. import config as config_mod
        lang = self.lang
        manual = i18n.t("tui.loop.manual_override", lang=lang)
        try:
            decision = config_mod.select_execution_loop(
                self.cfg, task=str(getattr(self.cfg, "_current_task", "") or ""))
        except Exception:
            decision = None
        if decision is None:
            return self._resolved_execution_mode()
        reason = (manual if override or decision.override_applied
                  else decision.rationale)
        fallback = ""
        if decision.fallback_from:
            fallback = " " + i18n.t("tui.loop.fallback_from", lang=lang,
                                    mode=decision.fallback_from)
        return f"{decision.mode} ({reason}){fallback}"

    def _loop_report(self, override: str | None = None) -> str:
        """One compact `Loop: <mode> (<why>)` line for /loop and /status."""
        label = i18n.t("tui.status.loop", lang=self.lang)
        return f"{label}: {self._loop_value(override)}"

    def _loop(self, arg: str) -> None:
        """`/loop [MODE]` (alias `/bucle`): show the current effective loop and
        why the selector picked it, or set an explicit override for this
        session. Explicit overrides win over the auto selector for every
        later turn."""
        value = arg.strip().lower().replace("-", "_")
        usage = ("Usage: /loop " + "|".join(self._LOOP_MODES))
        if not value:
            self._append(f"{self._loop_report()}\n{usage}", "system")
            return
        if value not in self._LOOP_MODES:
            self._append(usage, "error")
            return
        self.cfg.execution_mode = value
        try:
            self.cfg.sources["execution_mode"] = "tui /loop"
        except Exception:
            pass
        self._append(self._loop_report(override=value), "system")

    def _hybrid(self, arg: str) -> None:
        """`/hybrid [off | <architect_provider> <architect_model>]`: arm the
        split-stage architect/editor pipeline for this session. A single
        token names a profile (its model comes from the profile body) or a
        bare model id on the active endpoint."""
        value = arg.strip()
        if not value:
            on = bool(getattr(self.cfg, "hybrid_routing", False))
            provider = str(getattr(self.cfg, "architect_provider", "") or "")
            model = str(getattr(self.cfg, "architect_model", "") or "")
            detail = (f" — architect {provider + '/' if provider else ''}"
                      f"{model}" if model else "")
            self._append(
                f"Hybrid routing: {'ON' if on else 'OFF'}{detail}\n"
                "Usage: /hybrid off | /hybrid <architect_provider> "
                "<architect_model>", "system")
            return
        if value.lower() in ("off", "false", "no", "0"):
            self.cfg.hybrid_routing = False
            try:
                self.cfg.sources["hybrid_routing"] = "tui /hybrid"
            except Exception:
                pass
            self._append("Hybrid routing: OFF", "system")
            return
        parts = value.split()
        if len(parts) == 1:
            name = parts[0]
            body = (self.cfg.profiles or {}).get(name)
            if body is not None:
                provider = name
                model = str((body or {}).get("model") or "").strip()
                if not model:
                    self._append(f"Profile '{name}' names no model.", "error")
                    return
            else:
                provider, model = "", name
        else:
            provider, model = parts[0], parts[1]
        if model == str(getattr(self.cfg, "model", "") or ""):
            self._append("The architect model equals the editor model; "
                         "hybrid would pay twice for one brain. Pick a "
                         "different architect.", "error")
            return
        self.cfg.hybrid_routing = True
        self.cfg.architect_provider = provider
        self.cfg.architect_model = model
        for key in ("hybrid_routing", "architect_provider", "architect_model"):
            try:
                self.cfg.sources[key] = "tui /hybrid"
            except Exception:
                pass
        self._append(
            f"Hybrid routing: ON — Stage 1 architect "
            f"{provider + '/' if provider else ''}{model}, Stage 2 editor "
            f"{self.cfg.model}", "system")

    # --- arena and profiles ------------------------------------------------
    def _arena_scorecard(self, state: dict) -> str:
        state = state or {}
        lines = [f"Arena {state.get('arena_id', '?')} — "
                 f"{str(state.get('prompt') or '')[:100]}"]
        for side in ("a", "b"):
            rec = (state.get("contestants") or {}).get(side) or {}
            mark = "\u2713" if rec.get("ok") else "\u2717"
            provider = str(rec.get("provider") or "")
            lines.append(
                f"  {side.upper()} {mark} "
                f"{provider + '/' if provider else ''}{rec.get('model', '?')}"
                f" — {len(rec.get('files_changed') or [])} file(s), "
                f"{rec.get('elapsed_sec', 0)}s, "
                f"{rec.get('tok_per_sec', 0)} tok/s, "
                f"{int(rec.get('total_tokens', 0) or 0):,} tokens")
            for rel in (rec.get("files_changed") or [])[:8]:
                lines.append(f"      {rel}")
            summary = str(rec.get("summary") or "").strip()
            if summary:
                lines.append("      " + summary.splitlines()[0][:120])
        if state.get("winner"):
            lines.append(f"  winner applied: {str(state['winner']).upper()}")
        return "\n".join(lines)

    def _arena(self, arg: str) -> None:
        """`/arena <provider_a>:<model_a> <provider_b>:<model_b> <prompt>`
        runs both contestants in isolated sandboxes; `/arena apply a|b`
        adopts a winner; bare `/arena` shows the last scorecard."""
        from .. import arena as arena_mod
        value = arg.strip()
        if not value:
            state = arena_mod.last_arena(self.root)
            if state is None:
                self._append(
                    "Usage: /arena <provider_a>:<model_a> <provider_b>:<model_b>"
                    " <prompt>\n       /arena apply a|b", "system")
                return
            self._append(self._arena_scorecard(state), "system")
            return
        parts = value.split(None, 1)
        if parts[0].lower() == "apply":
            self._arena_apply(parts[1].strip() if len(parts) > 1 else "")
            return
        tokens = value.split(None, 2)
        if len(tokens) < 3 or not tokens[2].strip():
            self._append(
                "Usage: /arena <provider_a>:<model_a> <provider_b>:<model_b>"
                " <prompt>", "error")
            return
        spec_a, spec_b, prompt = tokens[0], tokens[1], tokens[2].strip()
        self._evict_servers()
        self._append(f"arena: {spec_a} vs {spec_b} — both run in isolated "
                     "sandboxes; the workspace stays untouched ...", "system")

        def work():
            return arena_mod.run_arena_comparison(self.root, prompt,
                                                  spec_a, spec_b, self.cfg)

        def on_done(holder):
            error = holder.get("error")
            if error is not None:
                if isinstance(error, KeyboardInterrupt):
                    pass
                elif isinstance(error, arena_mod.ArenaError):
                    self._append(f"arena: {error}", "error")
                else:
                    self._append(f"ERROR: {type(error).__name__}: {error}",
                                 "error")
                self._report_run_telemetry(holder)
                self._redraw(force=True)
                return
            state = holder.get("result") or {}
            self._last_arena_id = str(state.get("arena_id") or "")
            self._append(self._arena_scorecard(state), "system")
            self._append("Apply a winner with /arena apply a  or  /arena apply b",
                         "system")
            self._report_run_telemetry(holder)
            self._redraw(force=True)

        self._dispatch_task(work, on_done)

    def _arena_apply(self, arg: str) -> None:
        from .. import arena as arena_mod
        winner = arg.strip().lower()
        if winner not in ("a", "b"):
            self._append("Usage: /arena apply a|b", "error")
            return
        arena_id = str(getattr(self, "_last_arena_id", "") or "")
        if not arena_id:
            state = arena_mod.last_arena(self.root)
            arena_id = str((state or {}).get("arena_id") or "")
        if not arena_id:
            self._append("No arena to apply — run /arena first.", "error")
            return
        try:
            out = arena_mod.apply_arena_winner(self.root, arena_id, winner)
        except (arena_mod.ArenaError, checkpoints_mod.CheckpointError,
                OSError) as exc:
            self._append(f"arena apply: {exc}", "error")
            return
        # The workspace changed under the index: rebuild it before the next
        # task gathers (same fresh static index a newly opened project gets).
        try:
            self.idx = index_mod.build([str(self.root)], self.cfg, client=None,
                                       root=self.root, summarise=False,
                                       verbose=False)
            self.agent = agent_mod.Agent(self.idx, self._ensure_client(), self.cfg)
        except Exception:
            pass
        self._append(
            f"Arena winner applied: {out['model']} — "
            f"{len(out['files_changed'])} file(s) changed.\n"
            f"Checkpoint {out['post_checkpoint']} (undo with /undo).",
            "receipt")
        self._redraw(force=True)

    def _profiler_command(self, arg: str) -> None:
        """`/profile show|run|reset`: the CLI's profiler actions in the TUI."""
        from .. import profiler
        action = (arg or "show").strip().lower()
        probe = None
        if action == "reset":
            path = profiler.reset()
            changed = ""
            try:
                from .. import config as config_mod
                from .. import config_editor
                config_path = Path(
                    getattr(self.cfg, "_config_path", "")
                    or config_mod.USER_CONFIG)
                changed = config_editor.disable_auto_tune_opt_in(
                    config_path,
                    str(getattr(self.cfg, "active_profile", "") or ""))
            except Exception:
                changed = ""
            try:
                self.cfg.auto_tune = False
                self.cfg.sources["auto_tune"] = "user (TUI /profile reset)"
            except Exception:
                pass
            message = f"Dropped cached profiling measurements ({path}). "
            if changed:
                message += f"Set auto_tune = false in {changed}. "
            else:
                message += ("No explicit auto_tune = true was found in the "
                            "selected config file. ")
            message += "auto_tune is off for this session."
            self._append(message, "system")
            return
        if action == "run":
            if not servers_mod.is_local_url(self.cfg.base_url):
                self._append(
                    f"{profiler.HOSTED_PROBE_REFUSAL}: {self.cfg.model} on "
                    f"{self.cfg.base_url} (speed probes are local-only).",
                    "system")
                return
            self._append(
                f"Probing {self.cfg.model} on {self.cfg.base_url} "
                "(one prefill, one tiny completion)...", "system")

            def work():
                probe = profiler.probe_model_speed(
                    self.cfg.base_url, self.cfg.model, self.cfg, force=True)
                if not probe.get("ok"):
                    self._append("Probe failed: "
                                 + str(probe.get("detail") or
                                       "the server did not answer"), "error")
                    return
                report = profiler.build_report(self.cfg, probe=probe,
                                               fetch_metadata=True)
                self._append(profiler.format_profile_report(report), "system")
                rates = (report.get("profile_rates")
                         if isinstance(report, dict) else None)
                self._append(self._profile_rates_block(rates), "system")
            # WP-9107: a local speed probe is a blocking LLM round-trip; run it
            # on the cancellable worker thread.
            self._run_heavy(work)
            return
        report = profiler.build_report(self.cfg, probe=probe,
                                       fetch_metadata=True)
        self._append(profiler.format_profile_report(report), "system")
        # WP-9806A: the same Pricing & Rates block the GUI editor shows.
        rates = report.get("profile_rates") if isinstance(report, dict) else None
        self._append(self._profile_rates_block(rates), "system")

    # --- servers -----------------------------------------------------------
    def _servers(self, arg: str = "") -> None:
        """`/servers`: live VRAM/RAM plus each configured local server.
        `/servers pin|unpin SERVER [MODEL]` toggles Lemonade's LRU exemption
        for a loaded model."""
        parts = arg.strip().split(None, 2)
        if parts and parts[0].lower() in ("pin", "unpin"):
            if len(parts) < 2:
                self._append(
                    "usage: /servers pin SERVER [MODEL]  |  "
                    "/servers unpin SERVER [MODEL]", "error")
                return
            action = parts[0].lower()
            target = parts[1]
            model = parts[2].strip() if len(parts) > 2 else ""
            try:
                result = servers_mod.pin_server_model(
                    target, model, action == "pin", self.cfg)
            except Exception as exc:
                self._append(f"{action} failed: {exc}", "error")
                return
            name = result.get("server") or target
            chosen = str(result.get("model") or "").strip()
            detail = str(result.get("detail") or "").strip()
            label = ("SKIPPED" if result.get("skipped")
                     else "OK" if result.get("ok") else "FAILED")
            self._append(
                f"{label} {action} {name}"
                + (f" \u00b7 {chosen}" if chosen else "")
                + (f" \u2014 {detail}" if detail else ""),
                "system" if result.get("ok") else "error")
            return
        def work():
            try:
                payload = servers_mod.server_summary(self.cfg)
            except Exception as exc:
                self._append(f"could not read local servers: {exc}", "error")
                return
            # B14: the probe's `all_models_loaded` is the authoritative
            # residency set (the same one the GUI uses). Rebuild the row around
            # it so a cached/stale `loaded_models` list can never mask what the
            # server actually has resident right now.
            states: list[dict] = []
            for raw_state in payload.get("servers") or []:
                state = dict(raw_state)
                authoritative = state.get("all_models_loaded")
                if isinstance(authoritative, list):
                    loaded = [str(m) for m in authoritative
                              if str(m or "").strip()]
                    state["all_models_loaded"] = loaded
                    state["loaded_models"] = loaded
                    state["loaded_model"] = loaded[0] if len(loaded) == 1 else ""
                    state["loaded"] = bool(loaded)
                states.append(state)
            lines = [servers_mod.format_server_states(
                states, payload.get("memory"))]
            active_model = str(getattr(self.cfg, "model", "") or "").strip()
            if active_model:
                lines.append(f"  active model: {active_model}")
            # WP-91000 Slice 1B: honest fit badges on /servers. The verdict is
            # parsed locally from the model id plus the cached hardware
            # snapshot (no network), and a RAM-basis verdict renders "Fits
            # RAM"/"Tight in RAM"/"Too large for RAM", never "Fits VRAM".
            for mid in self._servers_fit_models(states, active_model):
                badge = self._model_fit_badge(mid, payload.get("memory"))
                if badge:
                    lines.append(f"  fit {mid}: {badge}")
            self._append("\n".join(lines), "system")
        # WP-9107: `/servers` probes every local server daemon; run it on the
        # cancellable worker thread.
        self._run_heavy(work)

    @staticmethod
    def _servers_fit_models(states, active_model: str) -> list[str]:
        """The loaded (plus active) model ids /servers shows fit badges for,
        de-duplicated and order-stable."""
        seen: list[str] = []
        for state in states if isinstance(states, list) else []:
            if not isinstance(state, dict):
                continue
            for raw in (state.get("loaded_models") or []):
                mid = str(raw or "").strip()
                if mid and mid not in seen:
                    seen.append(mid)
        if active_model and active_model not in seen:
            seen.append(active_model)
        return seen

    def _model_fit_badge(self, model_id: str, mem: dict | None = None) -> str:
        """The honest fit badge for one model id, or "" when unknown.

        Pure-local: the verdict comes from `discovery.model_fit_classification`
        (model-id parameter/quant parsing plus the cached hardware snapshot);
        nothing here probes the server, so the badge never adds a wait."""
        model_id = str(model_id or "").strip()
        if not model_id:
            return ""
        try:
            from .. import discovery
            if mem is None:
                mem = servers_mod.get_hardware_memory()
            vram = float((mem.get("vram") or {}).get("total_gb") or 0)
            ram = float((mem.get("ram") or {}).get("total_gb") or 0)
            fit = discovery.model_fit_classification(
                model_id=model_id, size_bytes=0,
                vram_gb=vram, ram_gb=ram, auto_detect=False)
            if str(fit.get("classification") or "") == "unknown":
                return ""
            return _honest_fit_label(fit, lang=self.lang)
        except Exception:
            return ""

    def _unload(self, arg: str) -> None:
        """`/unload [server]`: unload one server, or every idle local server."""
        target = arg.strip()

        def work():
            try:
                if target:
                    results = [servers_mod.unload_server_model(
                        target, "", self.cfg)]
                else:
                    results = servers_mod.unload_all_local_servers(self.cfg)
            except Exception as exc:
                self._append(f"unload failed: {exc}", "error")
                return
            if not results:
                self._append("No resident model on any configured local "
                             "server.", "system")
                return
            lines = ["Unload results"]
            for result in results:
                ok = bool(result.get("ok"))
                name = result.get("server") or result.get("base_url") or "?"
                detail = str(result.get("detail") or "").strip()
                model = str(result.get("model") or "").strip()
                lines.append(
                    f"  {'OK' if ok else 'FAILED'} {name}"
                    + (f" \u00b7 {model}" if model else "")
                    + (f" \u2014 {detail}" if detail else ""))
            try:
                mem = servers_mod.get_hardware_memory()
                lines.append(f"  {servers_mod.memory_badge(mem)}")
            except Exception:
                pass
            self._append("\n".join(lines),
                         "system" if all(r.get("ok") for r in results)
                         else "error")
        # WP-9107: unload evicts VRAM through the local-server daemon; run it
        # on the cancellable worker thread.
        self._run_heavy(work)

    def _evict_servers(self) -> None:
        """Auto-evict handshake before a run starts on this profile's server."""
        try:
            result = servers_mod.evict_other_local_servers(
                getattr(self.cfg, "active_profile", "") or self.cfg.base_url,
                self.cfg)
        except Exception:
            return
        evicted = [r for r in result.get("evicted", []) if r]
        if evicted:
            names = ", ".join(str(r.get("server") or r.get("base_url") or "?")
                              for r in evicted)
            self._append(
                f"Unloaded {names} from another local server so this run can "
                "use the VRAM/RAM.", "system")

    # --- workflow flags ----------------------------------------------------
    def _creative(self, arg: str) -> None:
        """Tri-state creative/design mode: on forces the Builder persona for
        every task, off keeps surgical edits everywhere, auto detects design
        tasks. No argument cycles auto -> on -> off."""
        value = arg.strip().lower()
        if value in ("on", "true", "yes", "1"):
            self.cfg.creative_mode = True
        elif value in ("off", "false", "no", "0"):
            self.cfg.creative_mode = False
            self.cfg.creative_auto = False
        elif value in ("auto", "detect"):
            self.cfg.creative_mode = False
            self.cfg.creative_auto = True
        elif value in ("", "toggle"):
            if self.cfg.creative_mode:
                self.cfg.creative_mode = False
                self.cfg.creative_auto = False
            elif getattr(self.cfg, "creative_auto", True):
                self.cfg.creative_mode = True
            else:
                self.cfg.creative_auto = True
        else:
            self._append("Usage: /creative on|off|auto", "error")
            return
        try:
            self.cfg.sources["creative_mode"] = "tui toggle"
            self.cfg.sources["creative_auto"] = "tui toggle"
        except Exception:
            pass
        if self.cfg.creative_mode:
            state = "ON (every task)"
        elif getattr(self.cfg, "creative_auto", True):
            state = "AUTO (detect design tasks)"
        else:
            state = "OFF (surgical edits)"
        self._append(f"Creative mode: {state}", "system")

    # ---- WP-9901B Slice 4B: opt-in read-only critic pass ---------------------

    def _critic(self, arg: str) -> None:
        """`/critic [on|off|status|PROFILE]`: toggle cfg.critic_pass and set an
        optional reviewer profile (cfg.critic_profile). Any other token is
        taken as a profile name. Persisted to the user config through the
        same settings API the GUI toggles use."""
        raw = str(arg or "").strip()
        value = raw.lower()
        cfg = self.cfg
        if value in ("", "status", "show"):
            on = bool(getattr(cfg, "critic_pass", False))
            profile = str(getattr(cfg, "critic_profile", "") or "").strip()
            self._append("\n".join([
                "Critic Pass (critic_pass): " + ("ON" if on else "OFF")
                + " \u2014 a read-only adversarial critic reviews finished work"
                  " before it is declared done; its findings are recorded with"
                  " the result. The critic itself never writes files.",
                "Reviewer profile (critic_profile): "
                + (profile if profile else "(same as active profile)"),
                "Usage: /critic on|off|status|PROFILE",
            ]), "system")
            return
        changes: dict = {}
        if value in ("on", "true", "yes", "1"):
            changes["critic_pass"] = True
        elif value in ("off", "false", "no", "0"):
            changes["critic_pass"] = False
        elif value in ("toggle",):
            changes["critic_pass"] = not bool(getattr(cfg, "critic_pass", False))
        else:
            # Any other token names the reviewer profile (e.g. /critic reviewer).
            changes["critic_profile"] = raw
        self._critic_persist(changes)

    def _critic_persist(self, changes: dict) -> None:
        """Apply /critic changes to the live config and persist them to the
        user config file via gui.settings_api (same mechanism as /preset)."""
        persist_note = ""
        try:
            from ..gui import settings_api
            path = settings_api.USER_CONFIG
            revision = (settings_api._file_revision(path)
                        if path.exists() else None)
            settings_api.apply_changes("user", None, changes, [],
                                       expected_revision=revision)
            persist_note = " (saved to user config)"
        except Exception as exc:
            persist_note = (f" (in memory only \u2014 could not save to the"
                            f" user config: {exc})")
        for key, val in changes.items():
            setattr(self.cfg, key, val)
            try:
                self.cfg.sources[key] = "tui /critic"
            except Exception:
                pass
        if self.agent is not None:
            try:
                self.agent.cfg = self.cfg
            except Exception:
                pass
        self._dirty = True
        if "critic_pass" in changes:
            self._append("Critic Pass: "
                         + ("ON" if bool(changes["critic_pass"]) else "OFF")
                         + persist_note, "system")
        if "critic_profile" in changes:
            profile = str(changes["critic_profile"] or "").strip()
            self._append("Critic reviewer profile: "
                         + (profile or "(same as active profile)")
                         + persist_note, "system")

    # ---- WP-9901B Slice 4B: revision-bound issue-to-PR workflow --------------

    def _issue_import(self):
        """Lazy `pedacito.issue_workflow` import with a readable error."""
        try:
            from .. import issue_workflow as issue_wf
            return issue_wf, None
        except Exception as exc:  # ImportError or a half-landed backend slice
            return None, ("The issue workflow backend is not available yet "
                          f"(pedacito.issue_workflow: {exc}).")

    def _wf_get(self, task, *names):
        """First non-empty field from a dict-shaped or object-shaped task."""
        for name in names:
            try:
                v = task.get(name) if isinstance(task, dict) \
                    else getattr(task, name, None)
            except Exception:
                v = None
            if v not in (None, ""):
                return v
        return ""

    def _issue_call(self, issue_wf, name, *args, **kwargs):
        """Call an issue_workflow helper, dropping unsupported kwargs when an
        older/newer backend signature differs (defensive while Slice 4A lands)."""
        fn = getattr(issue_wf, name, None)
        if not callable(fn):
            raise AttributeError(
                f"pedacito.issue_workflow has no {name}()")
        try:
            return fn(*args, **kwargs)
        except TypeError:
            return fn(*args)

    def _issue_summary(self, issue_wf, task):
        """Best-effort dict summary for a task record."""
        tid = self._wf_get(task, "id", "task_id")
        if tid:
            for call in (lambda: issue_wf.task_summary(self.root, tid),
                         lambda: issue_wf.task_summary(task)):
                try:
                    s = call()
                except Exception:
                    continue
                if isinstance(s, dict):
                    return s
        return task if isinstance(task, dict) else {}

    def _issue_ci_state(self, issue_wf, summary):
        """CI classification, preferring the backend's own classifier."""
        classify = getattr(issue_wf, "classify_ci_state", None)
        if callable(classify):
            for arg in (summary, self._wf_get(summary, "ci_state", "ci")):
                try:
                    val = classify(arg)
                except Exception:
                    continue
                if val:
                    return str(val)
        return str(self._wf_get(summary, "ci_state", "ci_classification",
                                "ci_status"))

    def _issue_render(self, issue_wf, task) -> None:
        """Concise status panel lines for one revision-bound task."""
        s = self._issue_summary(issue_wf, task)
        tid = self._wf_get(s, "id", "task_id")
        lines = [
            f"Issue-to-PR task #{tid} \u2014 {self._wf_get(s, 'issue_ref', 'issue')}"
            + (f" \u2014 {self._wf_get(s, 'title')}"
               if self._wf_get(s, "title") else ""),
            f"  stage/status: "
            f"{self._wf_get(s, 'status', 'stage', 'state') or '?'}",
        ]
        rev = str(self._wf_get(s, "revision", "rev"))
        head = str(self._wf_get(s, "head_sha", "head", "sha"))
        if rev or head:
            lines.append(f"  revision: {rev or '?'}"
                         + (f"   head_sha: {head[:12]}" if head else ""))
        ci = self._issue_ci_state(issue_wf, s)
        if ci:
            lines.append(f"  CI: {ci}")
        elapsed = self._wf_get(s, "elapsed_to_verified_sec",
                               "elapsed_to_verified")
        if elapsed not in ("", None):
            try:
                e = float(elapsed)
                el = (f"{e:.0f}s" if e < 60
                      else (f"{e / 60:.0f}m {e % 60:.0f}s" if e < 3600
                            else f"{e / 3600:.1f}h"))
            except (TypeError, ValueError):
                el = str(elapsed)
            lines.append(f"  elapsed_to_verified: {el}")
        iv = self._wf_get(s, "human_interventions", "interventions")
        if iv not in ("", None):
            lines.append(f"  human interventions: {iv}")
        self._append("\n".join(lines), "system")

    def _issue_command(self, arg: str) -> None:
        """`/issue`: list, start, inspect, resume, approve, deny or interrupt
        revision-bound issue-to-PR workflow tasks (WP-9901B).

        Usage:
          /issue [list]
          /issue start REF [--offline] [--brief PATH]
          /issue show ID
          /issue resume ID
          /issue approve ID REVISION HEAD_SHA --authorize
          /issue deny ID | /issue interrupt ID
        """
        usage = ("Usage: /issue [list | start REF [--offline] [--brief PATH]"
                 " | show ID | resume ID | approve ID REVISION HEAD_SHA"
                 " --authorize | deny ID | interrupt ID]")
        issue_wf, err = self._issue_import()
        if issue_wf is None:
            self._append(err, "error")
            return
        try:
            parts = shlex.split(arg)
        except ValueError:
            parts = arg.split()
        if not parts or parts[0].lower() in ("list", "ls"):
            try:
                tasks = issue_wf.list_tasks(self.root)
            except Exception as exc:
                self._append(f"Could not list issue workflow tasks: {exc}",
                             "error")
                return
            if not tasks:
                self._append(
                    "No issue workflow tasks yet. Start one: "
                    "/issue start REF [--offline] [--brief PATH]", "system")
                return
            rows = ["Issue-to-PR tasks:"]
            for tk in tasks:
                s = self._issue_summary(issue_wf, tk)
                rev = self._wf_get(s, "revision", "rev")
                rows.append(
                    f"  #{self._wf_get(s, 'id', 'task_id')}  "
                    f"{self._wf_get(s, 'issue_ref', 'issue')}  "
                    f"{self._wf_get(s, 'status', 'stage', 'state') or '?'}"
                    + (f"  rev {rev}" if rev else ""))
            self._append("\n".join(rows), "system")
            return
        action = parts[0].lower()
        args = parts[1:]
        if action == "start":
            ref, brief, offline, bad = "", "", False, None
            i = 0
            while i < len(args):
                tok = args[i]
                if tok == "--offline":
                    offline = True
                elif tok == "--brief":
                    if i + 1 >= len(args):
                        bad = "--brief needs a PATH"
                        break
                    brief = args[i + 1]
                    i += 1
                elif tok.startswith("--brief="):
                    brief = tok.split("=", 1)[1]
                elif tok.startswith("-"):
                    bad = f"unknown option {tok}"
                    break
                elif not ref:
                    ref = tok
                else:
                    bad = f"unexpected argument {tok}"
                    break
                i += 1
            if bad or not ref:
                self._append((bad + "\n" if bad else "")
                             + "Usage: /issue start REF [--offline]"
                               " [--brief PATH]", "error")
                return
            try:
                task = self._issue_call(
                    issue_wf, "create_task", self.root, ref,
                    offline=offline, brief=brief or None)
            except Exception as exc:
                self._append(f"Could not start the issue workflow: {exc}",
                             "error")
                return
            self._issue_render(issue_wf, task)
            self._append(
                "Workflow started. Remote approval needs explicit "
                "authorization: /issue approve ID REVISION HEAD_SHA "
                "--authorize", "system")
            return
        if action == "show":
            if len(args) != 1:
                self._append("Usage: /issue show ID", "error")
                return
            try:
                task = self._issue_call(issue_wf, "load_task",
                                        self.root, args[0])
            except Exception as exc:
                self._append(f"Could not load task {args[0]}: {exc}", "error")
                return
            self._issue_render(issue_wf, task)
            return
        if action == "resume":
            if len(args) != 1:
                self._append("Usage: /issue resume ID", "error")
                return
            try:
                task = self._issue_call(issue_wf, "resume_task",
                                        self.root, args[0])
            except Exception as exc:
                self._append(f"Could not resume task {args[0]}: {exc}",
                             "error")
                return
            self._issue_render(issue_wf, task)
            self._append(
                "Resumed. If this task is running in another client (GUI), "
                "its state is refreshed there; cross-client resume reloads "
                "the record on both sides.", "system")
            return
        if action == "approve":
            if "--authorize" not in args:
                self._append(
                    "Refused: approval is a remote mutation and requires "
                    "explicit authorization.\nUsage: /issue approve ID "
                    "REVISION HEAD_SHA --authorize", "error")
                return
            ids = [a for a in args if a != "--authorize"]
            if len(ids) < 3:
                self._append("Usage: /issue approve ID REVISION HEAD_SHA "
                             "--authorize", "error")
                return
            tid, rev, head = ids[0], ids[1], ids[2]
            try:
                result = self._issue_call(
                    issue_wf, "approve_task", self.root, tid,
                    revision=rev, head_sha=head, authority=True)
            except Exception as exc:
                self._append(f"Approval refused for {tid}: {exc}", "error")
                return
            if isinstance(result, dict) and result.get("ok") is False:
                if result.get("stale"):
                    self._append(
                        "Stale approval refused: the task moved on since the "
                        "record you saw. Run /issue show " + tid
                        + " and approve the freshly displayed revision and "
                          "head SHA.", "error")
                else:
                    self._append(str(result.get("detail") or result.get(
                        "error") or "Approval refused."), "error")
                return
            self._issue_render(issue_wf, result)
            self._append(
                f"Approval recorded for {tid} (revision {rev}, head "
                f"{head[:12]}).", "receipt")
            return
        if action in ("deny", "interrupt"):
            if len(args) != 1:
                self._append(f"Usage: /issue {action} ID", "error")
                return
            fn_name = "deny_task" if action == "deny" else "interrupt_task"
            fn = getattr(issue_wf, fn_name, None)
            if not callable(fn):
                self._append(
                    f"/issue {action} is not supported by this backend build "
                    f"(pedacito.issue_workflow has no {fn_name}()).",
                    "error")
                return
            try:
                try:
                    task = fn(self.root, args[0])
                except TypeError:
                    task = fn(args[0])
            except Exception as exc:
                self._append(f"Could not {action} task {args[0]}: {exc}",
                             "error")
                return
            self._issue_render(issue_wf, task)
            return
        self._append(usage, "error")

    def _apply_toggle(self, arg: str) -> None:
        value = arg.strip().lower()
        if value in ("", "toggle"):
            self.apply = not self.apply
        elif value in ("on", "true", "yes", "1"):
            self.apply = True
        elif value in ("off", "false", "no", "0"):
            self.apply = False
        else:
            self._append("Usage: /apply on|off", "error")
            return
        self._append(f"Writes: {'ON' if self.apply else 'off (dry run)'}",
                     "system")

    def _verify(self, arg: str) -> None:
        """`/verify [on|off|status]`: control the post-edit verification
        command without touching the always-on cheap gates. `on` fills an
        empty `auto_verify` from the project's detected test command."""
        value = arg.strip().lower()
        cfg = self.cfg
        if value in ("", "status", "show"):
            cmd = str(getattr(cfg, "auto_verify", "") or "").strip()
            static = bool(getattr(cfg, "static_gate", True))
            static_s = float(getattr(cfg, "static_gate_timeout", 3.0) or 0.0)
            repair = int(getattr(cfg, "auto_repair_rounds", 2) or 0)
            rounds = int(getattr(cfg, "auto_verify_rounds", 2) or 0)
            final = bool(getattr(cfg, "auto_verify_final", False))
            ratchet = bool(getattr(cfg, "auto_green_ratchet", True))
            lock = bool(getattr(cfg, "interface_lock", True))
            timeout = int(getattr(cfg, "test_timeout", 300) or 300)
            self._append("\n".join([
                "Post-edit verify (auto_verify): "
                + (f"ON \u2014 {cmd}" if cmd
                   else "OFF (auto_verify is empty)"),
                f"Static gate (static_gate): {'ON' if static else 'OFF'} "
                f"(ruff or AST fallback, {static_s:g} s, new errors only)",
                f"Repair rounds (auto_repair_rounds): {repair}; runtime "
                f"verification rounds (auto_verify_rounds): {rounds}"
                + ("; final-only (auto_verify_final)" if final else ""),
                "Scoped tests: import-graph impacted tests only "
                f"(testsel.run_impacted), bounded by test_timeout "
                f"({timeout} s); the full suite is the verify command",
                f"Green ratchet (auto_green_ratchet): "
                f"{'ON' if ratchet else 'OFF'} (rolls back a failed Auto "
                f"step); interface lock (interface_lock): "
                f"{'ON' if lock else 'OFF'}",
            ]), "system")
            return
        if value in ("on", "true", "yes", "1"):
            cmd = str(getattr(cfg, "auto_verify", "") or "").strip()
            if cmd:
                self._append(f"Post-edit verify: ON \u2014 {cmd}", "system")
                return
            detected = ""
            try:
                detected = str(testsel.detect_test_command(
                    self.root, cfg) or "").strip()
            except Exception:
                detected = ""
            if detected:
                cfg.auto_verify = detected
                try:
                    cfg.sources["auto_verify"] = "tui /verify"
                except Exception:
                    pass
                self._append(
                    f"Post-edit verify: ON \u2014 detected {detected}",
                    "system")
            else:
                cfg.auto_verify = ""
                try:
                    cfg.sources["auto_verify"] = "tui /verify"
                except Exception:
                    pass
                self._append(
                    "Post-edit verify: no test command detected; auto_verify "
                    "stays empty.\nThe syntax/AST, static and "
                    "interface-contract gates and the scoped impacted tests "
                    "still run on every edit. Set test_command or auto_verify "
                    "in config.toml to add a full-suite check.", "system")
            return
        if value in ("off", "false", "no", "0"):
            cfg.auto_verify = ""
            try:
                cfg.sources["auto_verify"] = "tui /verify"
            except Exception:
                pass
            self._append(
                "Post-edit verify: OFF \u2014 auto_verify cleared. The "
                "syntax/AST, static and interface-contract gates and the "
                "scoped impacted tests still run on every edit.", "system")
            return
        self._append("Usage: /verify on|off|status", "error")

    # --- memory, skills and pins -------------------------------------------
    @staticmethod
    def _skill_field(row, key: str, default=None):
        """Read one skill row field from either a dict or an object row."""
        if isinstance(row, dict):
            return row.get(key, default)
        return getattr(row, key, default)

    def _skill_session_overrides(self) -> dict:
        """Session-scoped skill overrides for this TUI session (WP-9802).

        Prefers the backend helper when the skills module exposes it, then
        falls back to the per-session dict kept on this session object. The
        overrides never reach config.toml, sibling sessions or profiles.
        """
        try:
            getter = getattr(skills_mod, "get_session_skill_overrides", None)
            if callable(getter):
                return dict(getter(self) or {})
        except Exception:
            pass
        return dict(getattr(self, "_skill_tier_overrides", {}) or {})

    def _skill_tier_label(self, row) -> str:
        """Short tier status for a `/skills list` row (WP-9802)."""
        if bool(self._skill_field(row, "overridden", False)):
            return i18n.t("tui.skills.status_override", lang=self.lang)
        state = str(self._skill_field(row, "state") or "").lower()
        if state == "compact":
            return i18n.t("tui.skills.status_compact", lang=self.lang)
        if state == "gated":
            return i18n.t("tui.skills.status_gated", lang=self.lang)
        # "active", a missing tier state (older backend) and an explicit
        # active=True all render as plain Active.
        return i18n.t("tui.skills.status_active", lang=self.lang)

    def _skills_rows(self, overrides: dict):
        """List skills, passing the session overrides when the backend
        supports them (WP-9802) and falling back cleanly when it does not.
        On the legacy fallback the overrides are stamped onto the rows for
        display only; the backend owns the real session state."""
        try:
            return skills_mod.list_skills(self.root, self.cfg,
                                          session_overrides=overrides)
        except TypeError:
            rows = skills_mod.list_skills(self.root, self.cfg)
            try:
                for row in rows:
                    name = str(self._skill_field(row, "name") or "")
                    if name and overrides.get(name):
                        if isinstance(row, dict):
                            row["overridden"] = True
                        else:
                            try:
                                row.overridden = True
                            except Exception:
                                pass
            except Exception:
                pass
            return rows

    def _skills_list(self) -> None:
        """`/skills [list]`: per-skill tier status aligned to the pane width."""
        overrides = self._skill_session_overrides()
        try:
            rows = self._skills_rows(overrides)
        except Exception as exc:
            self._append(f"could not list skills: {exc}", "error")
            return
        # 80x24 and 120x36 both fit: name, scope and status are fixed-width
        # columns and the description takes only the width that is left.
        width = int(getattr(self, "width", 0) or 0) or 80
        lines = [i18n.t("tui.skills.header", lang=self.lang, count=len(rows))]
        if overrides:
            lines.append(i18n.t("tui.skills.overrides_note", lang=self.lang,
                                count=len(overrides)))
        for row in rows:
            name = str(self._skill_field(row, "name") or "")
            scope = str(self._skill_field(row, "scope") or "skill")
            desc = str(self._skill_field(row, "description") or "")
            status = self._skill_tier_label(row)
            line = (f"{_fit(name, 26)} [{scope:<7}] {_fit(status, 18)}")
            rest_w = max(0, width - 26 - 1 - 9 - 1 - 18 - 2)
            if desc and rest_w:
                line += "  " + _truncate_visible(desc, rest_w)
            lines.append(line.rstrip())
            # The exact gate reason belongs on the record, so gated rows get
            # an indented reason line instead of a truncated status column.
            if str(self._skill_field(row, "state") or "").lower() == "gated":
                reason = str(self._skill_field(row, "reason") or "").strip()
                if reason:
                    hint = i18n.t("tui.skills.gated_hint", lang=self.lang,
                                  name=name)
                    lines.append(_truncate_visible(f"    {reason} \u2014 {hint}",
                                                   width))
        self._append("\n".join(lines), "system")

    def _skills_override(self, rest: str) -> None:
        """`/skills override NAME [clear]`: a session-only tier override.

        The override lives strictly in this session's state: config.toml,
        sibling sessions and profiles stay untouched.
        """
        parts = rest.split()
        clear = False
        if parts and parts[0].lower() in ("clear", "--clear", "off"):
            clear = True
            parts = parts[1:]
        elif len(parts) > 1 and parts[-1].lower() in ("clear", "--clear",
                                                      "off"):
            clear = True
            parts = parts[:-1]
        if not parts:
            self._append(i18n.t("tui.skills.override_usage", lang=self.lang),
                         "error")
            return
        name = parts[0].lower()
        try:
            rows = self._skills_rows(self._skill_session_overrides())
        except Exception as exc:
            self._append(f"could not list skills: {exc}", "error")
            return
        if not any(str(self._skill_field(r, "name") or "").lower() == name
                   for r in rows):
            self._append(i18n.t("tui.skills.override_missing", lang=self.lang,
                                name=name), "error")
            return
        enable = not clear
        # Prefer the backend session-state helper, then sweep EVERY existing
        # override container on the session object so a stale one can never
        # keep the override alive after a clear (WP-9802 D1). Nothing here
        # touches config.toml, sibling sessions or profiles.
        setter = getattr(skills_mod, "set_session_skill_override", None)
        if callable(setter):
            try:
                setter(self, name, enable)
            except Exception:
                pass
        # Keep the local dict container alive even when the backend helper
        # wrote into another attribute, so both views of the session state
        # agree (WP-9802 D1: no stale container may win).
        store = getattr(self, "_skill_tier_overrides", None)
        if not isinstance(store, dict):
            store = {}
            self._skill_tier_overrides = store
        self._sweep_skill_override_containers(name, enable)
        # Mirror the resulting session-only overrides onto the session cfg so
        # evaluate_skill_gate (catalog/select/load/tool_skill) honors them
        # in memory; never persisted to config.toml.
        self._sync_cfg_skill_overrides()
        key = ("tui.skills.override_cleared" if clear
               else "tui.skills.override_set")
        self._append(i18n.t(key, lang=self.lang, name=name), "system")
        self._skills_list()

    def _sweep_skill_override_containers(self, name: str, enable: bool) -> None:
        """Apply enable/clear to every override container on this session
        object (dict/list/set), keeping `_skill_tier_overrides` in sync and
        dropping stale containers that would resurrect a cleared override."""
        applier = getattr(skills_mod, "apply_session_override", None)
        for attr in ("_skill_tier_overrides", "skill_overrides",
                     "session_skill_overrides", "session_overrides"):
            try:
                container = getattr(self, attr, None)
            except Exception:
                container = None
            if not isinstance(container, (dict, list, set)):
                continue
            applied = False
            if callable(applier):
                try:
                    applier(container, name, enable)
                    applied = True
                except Exception:
                    applied = False
            if not applied:
                if isinstance(container, dict):
                    if enable:
                        container[name] = True
                    else:
                        container.pop(name, None)
                elif enable:
                    try:
                        container.add(name)
                    except AttributeError:
                        container.append(name)
                else:
                    try:
                        container.discard(name)
                    except AttributeError:
                        try:
                            container.remove(name)
                        except ValueError:
                            pass

    def _sync_cfg_skill_overrides(self) -> None:
        """Copy the session-only skill overrides onto the session cfg as the
        in-memory `cfg._session_skill_overrides` attribute (WP-9802). An
        empty mapping deletes the attribute so the gated default returns."""
        cfg = getattr(self, "cfg", None)
        if cfg is None or isinstance(cfg, dict):
            return
        try:
            overrides = self._skill_session_overrides()
            if overrides:
                cfg._session_skill_overrides = dict(overrides)
            else:
                try:
                    delattr(cfg, "_session_skill_overrides")
                except AttributeError:
                    cfg._session_skill_overrides = {}
        except Exception:
            pass

    def _skills(self, arg: str) -> None:
        words = arg.split(None, 1)
        action = words[0].lower() if words else "list"
        rest = words[1].strip() if len(words) > 1 else ""
        if action == "list":
            self._skills_list()
            return
        if action == "override":
            self._skills_override(rest)
            return
        if action == "show":
            if not rest:
                self._append("Usage: /skills show <name>", "error")
                return
            try:
                text, _info = skills_mod.load(
                    self.root, self.cfg, rest,
                    session_overrides=self._skill_session_overrides())
            except TypeError:
                text, _info = skills_mod.load(self.root, self.cfg, rest)
            self._append(text, "system")
            return
        if action == "draft":
            if not rest:
                self._append("Usage: /skills draft <description>", "error")
                return

            def work():
                client = self._ensure_client()
                try:
                    draft = skills_mod.draft_skill_with_llm(client, rest)
                    path = skills_mod.save_skill(self.root, scope="project",
                                                 **draft)
                except (llm_mod.LLMError, ValueError, OSError) as exc:
                    self._append(f"skills draft: {exc}", "error")
                    return
                self._append(f"Drafted skill '{draft['name']}' -> {path}",
                             "system")
            # WP-9107: drafting a skill is an LLM round-trip; run it on the
            # cancellable worker thread.
            self._run_heavy(work)
            return
        self._append(i18n.t("tui.skills.usage", lang=self.lang), "error")

    def _voice(self, arg: str) -> None:
        """Show local dictation status or transcribe an explicitly named WAV."""
        from ..voice import transcribe_wav, voice_status
        status = voice_status(self.cfg)
        target = str(arg or "").strip().strip("\"'")
        lowered = target.lower()
        if lowered in ("help", "-h", "--help"):
            self._append(
                "Usage: /voice [status|WAV] \u2014 status (or no argument) "
                "reports the local voice backend; PATH.wav transcribes a local "
                "file. help, -h and --help show this message.", "system")
            return
        if not target or lowered in ("status", "--status"):
            self._append(
                f"Local voice: {'available' if status.available else 'unavailable'} "
                f"({status.backend}; model {status.model}). "
                f"{status.install_hint or 'Use /voice PATH.wav to transcribe locally.'}",
                "system")
            return

        def work():
            result = transcribe_wav(Path(target).expanduser(), self.cfg)
            if not result.ok:
                self._append(f"voice: {result.error}", "error")
                return
            self._append(result.text, "user")
            self._append(
                "Local dictation inserted into the transcript; it was not sent "
                "to a model.", "system")
        # WP-9107: transcription loads a local speech model; run it on the
        # cancellable worker thread.
        self._run_heavy(work)

    def _skill(self, arg: str) -> None:
        """`/skill NAME` -- load a skill body into the next task's pinned
        context. The body is read through `skills.load`, validated now, and
        stored as a `skill:NAME` pin so every later task (and `/pin list`)
        sees exactly the same pinned-context mechanism as @file/@symbol."""
        name = arg.strip().lower()
        if not name:
            self._append(
                "Usage: /skill <name> \u2014 loads the full skill checklist "
                "into the next task's pinned context. `/skills` lists names.",
                "error")
            return
        try:
            text, info = skills_mod.load(
                self.root, self.cfg, name,
                session_overrides=self._skill_session_overrides())
        except TypeError:
            # Older backend without the keyword: the cfg mirror
            # (`cfg._session_skill_overrides`) still carries the override.
            text, info = skills_mod.load(self.root, self.cfg, name)
        if info is None or info.get("state") == "gated" \
                or str(text).startswith("ERROR:"):
            self._append(text, "error")
            return
        ref = f"skill:{name}"
        if ref not in self.pins:
            self.pins.append(ref)
            self._sync_pins()
        source = info.get("source") or "unknown"
        body = (text.split("\n", 1)[1] if "\n" in text else text).strip()
        self._append(
            f"Skill '{name}' pinned for the next task ({source}, "
            f"{len(body)} chars). It rides in the pinned-context block above "
            f"the map; `/pin remove {ref}` or `/pin clear` unpins it.",
            "receipt")

    def _memory(self, arg: str) -> None:
        words = arg.split(None, 1)
        action = words[0].lower() if words else "list"
        rest = words[1].strip() if len(words) > 1 else ""
        if action == "add":
            if not rest:
                self._append("Usage: /memory add <fact>", "error")
                return
            ok, msg = memory_mod.remember(self.root, rest)
            self._append(("remembered: " if ok else "memory: ") + msg,
                         "system")
            return
        if action == "forget":
            if not rest:
                self._append("Usage: /memory forget <subtext>", "error")
                return
            n = memory_mod.forget(self.root, rest)
            self._append(f"forgot {n} fact(s) matching {rest!r}", "system")
            return
        if action != "list":
            self._append("Usage: /memory [list|add FACT|forget TEXT]",
                         "error")
            return
        rows = memory_mod.entries(self.root)
        if not rows:
            self._append("(nothing remembered yet)", "system")
            return
        for scope, category, text in rows:
            self._append(f"[{scope}/{category}] {text}", "system")

    def _pin(self, arg: str) -> None:
        """`/pin [list|add REF|remove REF|clear]` -- explicit session pins."""
        words = arg.split(None, 1)
        action = words[0].lower() if words else "list"
        rest = words[1].strip() if len(words) > 1 else ""
        if action in ("list", "show", ""):
            if not self.pins:
                self._append(
                    "No session pins. Use `/pin add <file|symbol>` "
                    "(or type @file/@Class.method in a prompt).", "system")
                return
            self._append(f"Pinned context ({len(self.pins)}):", "system")
            for ref in self.pins:
                self._append(f"  {ref}", "system")
            return
        if action == "clear":
            self.pins = []
            self._sync_pins()
            self._append("Session pins cleared.", "system")
            return
        if action in ("add", "remove"):
            if not rest:
                self._append(f"Usage: /pin {action} <file|symbol>", "error")
                return
            if action == "remove":
                wanted = rest.lstrip("@").strip()
                hit = [p for p in self.pins
                       if p.lower() == wanted.lower()]
                if not hit:
                    hit = [p for p in self.pins
                           if wanted.lower() in p.lower()]
                if not hit:
                    self._append(f"Not pinned: {wanted}", "error")
                    return
                for ref in hit:
                    self.pins.remove(ref)
                self._sync_pins()
                self._append(f"Unpinned {', '.join(hit)}", "system")
                return
            target = self.idx
            if target is None:
                target = self.root
            try:
                pins = select_mod.resolve_pinned_references(rest, target)
            except Exception as exc:
                self._append(f"pin: {exc}", "error")
                return
            if not pins:
                self._append(
                    f"Could not resolve '{rest}' in this workspace. "
                    "Try an exact path or indexed symbol name.", "error")
                return
            added = []
            for pin in pins:
                ref = (pin.symbol_name if pin.kind == "symbol" else pin.path)
                if ref and ref not in self.pins:
                    self.pins.append(ref)
                    added.append(ref)
            self._sync_pins()
            if added:
                self._append("Pinned " + ", ".join(added) + " (session)",
                             "system")
            else:
                self._append("Already pinned.", "system")
            return
        self._append("Usage: /pin [list|add REF|remove REF|clear]", "error")

    def _context(self, arg: str) -> None:
        """`/context [list|import ID]` -- this session's pins, plus closed
        session imports. An import pins `session:<id>` (the same reference
        `@session:<id>` uses) so `select.py` injects only the bounded, redacted
        distilled summary into the next task's pinned-context block."""
        words = str(arg or "").split(None, 1)
        action = words[0].lower() if words else "list"
        rest = words[1].strip() if len(words) > 1 else ""
        if action in ("list", "show", ""):
            if not self.pins:
                self._append(
                    "No session pins. Use `/pin add <file|symbol>` or "
                    "`/context import <session-id>` to pin a closed session's "
                    "summary.", "system")
                return
            self._append(f"Pinned context ({len(self.pins)}):", "system")
            for ref in self.pins:
                if ref.startswith("session:"):
                    self._append(f"  * {ref}  [imported session summary]",
                                 "system")
                else:
                    self._append(f"  {ref}", "system")
            return
        if action == "import":
            if not rest:
                self._append("Usage: /context import <session-id>", "error")
                return
            self._import_context(rest)
            return
        self._append("Usage: /context [list|import ID]", "error")

    def _import_context(self, wanted: str) -> None:
        """Resolve `wanted` in the project store, then the global store, and
        pin its distilled summary. Never copies raw turns or tool output."""
        from .. import session_store

        ref_id = str(wanted or "").strip().lstrip("@").strip()
        if ref_id.lower().startswith("session:"):
            ref_id = ref_id.split(":", 1)[1].strip()
        if not ref_id:
            self._append("Usage: /context import <session-id>", "error")
            return
        record = None
        distilled = None
        try:
            with session_store.SessionStore(self.root) as store:
                record = store.get_session(ref_id)
                if record is not None:
                    distilled = store.distill_summary(record.session_id)
        except Exception as exc:
            self._append(f"context import: {exc}", "error")
            return
        if record is None:
            # Global store (the GUI's project-less mode). Only open it when it
            # already exists: importing a missing id must not create state.
            from .. import instance_paths
            global_db = (instance_paths.user_state_dir()
                         / session_store.GLOBAL_SESSIONS_SUBDIR
                         / session_store.DB_NAME)
            if global_db.exists():
                try:
                    with session_store.SessionStore(None) as store:
                        record = store.get_session(ref_id)
                        if record is not None:
                            distilled = store.distill_summary(
                                record.session_id)
                except Exception as exc:
                    self._append(f"context import: {exc}", "error")
                    return
        if record is None or distilled is None:
            self._append(
                f"context import: no session matches {ref_id!r}; run "
                "`/status` or open the session once so it is recorded.",
                "error")
            return
        if not distilled.get("ok"):
            self._append(
                "context import: " + str(distilled.get("error")
                                          or "could not distill the session"),
                "error")
            return
        ref = f"session:{record.session_id}"
        already = ref in self.pins
        if not already:
            self.pins.append(ref)
        self._sync_pins()
        title = str(distilled.get("title") or record.title or "(untitled)")
        chars = int(distilled.get("char_count") or 0)
        self._append(
            f"Imported session '{title}' ({record.session_id}): {chars} chars "
            f"of distilled summary pinned as {ref}"
            + (" (already pinned)." if already else
               f". `/pin remove {ref}` or `/pin clear` unpins it."),
            "receipt")

    def _queue(self, arg: str) -> None:
        """`/queue [list|add TEXT|edit N TEXT|cancel N|clear]` -- busy queue."""
        words = arg.split(None, 1)
        action = words[0].lower() if words else "list"
        rest = words[1].strip() if len(words) > 1 else ""
        if action in ("list", "show", ""):
            self.queue_list()
            return
        if action == "clear":
            self.queue_clear()
            return
        if action == "add":
            if not rest:
                self._append("Usage: /queue add <text>", "error")
                return
            self._control_action("queue-next", rest, local=True)
            return
        if action in ("edit", "cancel"):
            parts = rest.split(None, 1)
            if not parts:
                self._append(f"Usage: /queue {action} <N>"
                             + (" <text>" if action == "edit" else ""), "error")
                return
            try:
                index = int(parts[0])
            except ValueError:
                self._append(f"Bad index: {parts[0]}", "error")
                return
            if action == "edit":
                text = parts[1].strip() if len(parts) > 1 else ""
                if not text:
                    self._append("Usage: /queue edit <N> <text>", "error")
                    return
                self.queue_edit(index, text)
            else:
                self.queue_cancel(index)
            return
        self._append("Usage: /queue [list|add TEXT|edit N TEXT|cancel N|clear]",
                     "error")

    def _rules(self, arg: str) -> None:
        """`/rules [list|set TEXT|clear]` -- `.pedacito/rules.md`."""
        words = arg.split(None, 1)
        action = words[0].lower() if words else "list"
        rest = words[1].strip() if len(words) > 1 else ""
        path = prompts_mod.project_rules_path(self.root)
        rel = prompts_mod.RULES_REL
        if action in ("list", "show"):
            text = prompts_mod.load_project_rules(self.root)
            if text:
                self._append(f"Project rules ({rel}):", "system")
                self._append(text, "system")
            else:
                self._append(
                    f"{rel} is empty or absent. Use `/rules set <text>` "
                    "to add persistent project instructions.", "system")
            return
        if action == "set":
            if not rest:
                self._append("Usage: /rules set <text>", "error")
                return
            text = rest
            if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
                text = text[1:-1]
            try:
                prompts_mod.save_project_rules(self.root, text)
            except (OSError, ValueError) as exc:
                self._append(f"rules: {exc}", "error")
                return
            self._append(f"Project rules saved to {rel}.", "system")
            return
        if action == "clear":
            try:
                prompts_mod.save_project_rules(self.root, "")
            except (OSError, ValueError) as exc:
                self._append(f"rules: {exc}", "error")
                return
            self._append(f"Project rules cleared ({rel}).", "system")
            return
        if action == "path" and path is not None:
            self._append(str(path), "system")
            return
        if action in ("promote-sensor", "promote_sensor", "sensor"):
            self._rules_promote_sensor(rest)
            return
        self._append("Usage: /rules [list|set TEXT|clear|promote-sensor RULE "
                     "[--kind pytest|ruff|typecheck] [--dry-run]]", "error")

    # --- WP-9904 helpers: defensive backend access ---------------------------
    @staticmethod
    def _wp9904_module(name: str):
        """`pedacito.<name>` or None: the backend slices may land after the
        TUI, so every command degrades to a clear line instead of a crash."""
        try:
            import importlib
            return importlib.import_module("pedacito." + name)
        except Exception:
            return None

    @staticmethod
    def _wp9904_fn(mod, name: str):
        return getattr(mod, name, None) if mod is not None else None

    @staticmethod
    def _wp9904_call(fn, *args, **kwargs):
        """Call a backend function, dropping kwargs its signature rejects."""
        if fn is None:
            return None
        import inspect
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return fn(*args, **kwargs)
        if any(p.kind is inspect.Parameter.VAR_KEYWORD
               for p in params.values()):
            return fn(*args, **kwargs)
        return fn(*args, **{k: v for k, v in kwargs.items() if k in params})

    def _rules_promote_sensor(self, arg: str) -> None:
        """`/rules promote-sensor RULE [--kind KIND] [--dry-run] [--remove]`.

        Promotes one mechanical rule to a deterministic sensor that runs
        outside the model (fail-closed: a missing tool counts as a failure).
        """
        mod = self._wp9904_module("sensor_promotion")
        fn = self._wp9904_fn(mod, "promote_rule_to_sensor")
        if fn is None:
            self._append("rules promote-sensor: the sensor backend is not "
                         "available in this build yet.", "error")
            return
        tokens = arg.split()
        rule_words, kind, dry_run, remove_from_source = [], "pytest", False, False
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            low = tok.lower()
            if low in ("--kind", "-k") and i + 1 < len(tokens):
                kind = tokens[i + 1].strip().lower()
                i += 2
                continue
            if low.startswith("--kind="):
                kind = low.split("=", 1)[1]
                i += 1
                continue
            if low in ("--dry-run", "--dryrun", "--dry"):
                dry_run = True
                i += 1
                continue
            if low in ("--remove", "--remove-from-source"):
                remove_from_source = True
                i += 1
                continue
            rule_words.append(tok)
            i += 1
        if kind not in ("pytest", "ruff", "typecheck"):
            self._append("rules promote-sensor: --kind must be pytest, ruff "
                         "or typecheck.", "error")
            return
        rule = " ".join(rule_words).strip().strip("\"'")
        if not rule:
            self._append("Usage: /rules promote-sensor RULE [--kind "
                         "pytest|ruff|typecheck] [--dry-run]", "error")
            return
        try:
            result = self._wp9904_call(
                fn, self.root, rule=rule, kind=kind, dry_run=dry_run,
                remove_from_source=remove_from_source)
        except Exception as exc:
            self._append(f"rules promote-sensor: {exc}", "error")
            return
        if dry_run:
            self._append("Dry run: nothing was written. Drop --dry-run to "
                         "promote for real.", "system")
        else:
            self._append("Rule promoted to a deterministic sensor "
                         f"(kind={kind}); it runs outside the model and is "
                         "fail-closed.", "system")
        text = self._wp9904_describe(result)
        if text:
            self._append(text, "system")

    @staticmethod
    def _wp9904_describe(result) -> str:
        """A short, safe text view of a backend result dict/object."""
        if result is None:
            return ""
        data = result
        if not isinstance(data, dict):
            asdict = getattr(result, "as_dict", None) or getattr(
                result, "to_dict", None)
            if callable(asdict):
                try:
                    data = asdict()
                except Exception:
                    data = {}
            else:
                return _untrusted_text(str(result))[:2000]
        keys = ("id", "sensor_id", "name", "kind", "command", "status",
                "passed", "ok", "reason", "detail", "rollback_id", "applied",
                "skipped", "refused", "restored", "removed", "dry_run",
                "recipe_id", "version")
        parts = []
        for key in keys:
            if key in data and data[key] not in (None, ""):
                parts.append(f"{key}={data[key]}")
        return _untrusted_text("  " + " ".join(str(p) for p in parts))[:2000]

    def _recipes_list(self) -> None:
        mod = self._wp9904_module("evidence_recipes")
        fn = self._wp9904_fn(mod, "list_project_recipes")
        if fn is None:
            self._append("recipes: the project-recipe backend is not "
                         "available in this build yet.", "error")
            return
        try:
            try:
                rows = self._wp9904_call(fn, self.root, cfg=self.cfg)
            except TypeError:
                rows = fn(self.root)
        except Exception as exc:
            self._append(f"recipes: {exc}", "error")
            return
        if not rows:
            self._append("No project recipes yet. Promote a verified fix "
                         "with `/recipes promote problem=... fix=... "
                         "verification=...`.", "system")
            return
        for row in rows:
            data = row if isinstance(row, dict) else {}
            rid = str(data.get("id") or data.get("recipe_id")
                      or data.get("name") or "?")
            status = str(data.get("status") or "active").lower()
            badge = {"stale": "stale",
                     "retired": "retired",
                     "contradicted": "retired"}.get(status, "active")
            problem = _untrusted_text(str(data.get("problem") or ""))[:120]
            self._append(f"{rid}  [{badge}]  v{data.get('version', '?')}  "
                         f"{problem}", "system")
        self._append("`/recipes show ID` for the full problem/fix/rationale.",
                     "system")

    def _recipes_show(self, recipe_id: str) -> None:
        mod = self._wp9904_module("evidence_recipes")
        fn = self._wp9904_fn(mod, "get_project_recipe")
        if fn is None:
            self._append("recipes: the project-recipe backend is not "
                         "available in this build yet.", "error")
            return
        try:
            try:
                recipe = self._wp9904_call(fn, self.root, recipe_id,
                                           cfg=self.cfg)
            except TypeError:
                recipe = fn(self.root, recipe_id)
        except Exception as exc:
            self._append(f"recipes show: {exc}", "error")
            return
        self._append(self._wp9904_describe(recipe) or "(empty recipe)",
                     "system")
        data = recipe if isinstance(recipe, dict) else {}
        for key, label in (("problem", "problem"), ("fix", "fix"),
                           ("verification_rationale", "verification"),
                           ("prerequisites", "prerequisites"),
                           ("scope", "scope"), ("source_sha", "source_sha"),
                           ("rollback_ref", "rollback_ref")):
            value = data.get(key)
            if value in (None, "", [], ()):
                continue
            text = _untrusted_text(str(value))
            self._append(f"{label}: {text}", "system")

    def _recipes_command(self, arg: str) -> None:
        """`/recipes [list|show ID|verify ID|retire ID REASON|promote ...]`."""
        words = arg.split(None, 1)
        action = words[0].lower() if words else "list"
        rest = words[1].strip() if len(words) > 1 else ""
        mod = self._wp9904_module("evidence_recipes")
        if action == "list":
            self._recipes_list()
            return
        if action == "show":
            if not rest:
                self._append("Usage: /recipes show <ID>", "error")
                return
            self._recipes_show(rest.split()[0])
            return
        if action == "verify":
            recipe_id = rest.split()[0] if rest else ""
            if not recipe_id:
                self._append("Usage: /recipes verify <ID>", "error")
                return
            fn = self._wp9904_fn(mod, "verify_project_recipe")
            if fn is None:
                self._append("recipes: the project-recipe backend is not "
                             "available in this build yet.", "error")
                return
            try:
                try:
                    result = self._wp9904_call(fn, self.root, recipe_id,
                                               cfg=self.cfg)
                except TypeError:
                    result = fn(self.root, recipe_id)
            except Exception as exc:
                self._append(f"recipes verify: {exc}", "error")
                return
            self._append(f"Recipe {recipe_id} re-verified.", "system")
            text = self._wp9904_describe(result)
            if text:
                self._append(text, "system")
            return
        if action in ("retire", "contradict"):
            parts = rest.split(None, 1)
            recipe_id = parts[0] if parts else ""
            reason = parts[1].strip() if len(parts) > 1 else ""
            if not recipe_id or not reason:
                self._append("Usage: /recipes retire <ID> <REASON>", "error")
                return
            fn = self._wp9904_fn(mod, "contradict_project_recipe")
            if fn is None:
                self._append("recipes: the project-recipe backend is not "
                             "available in this build yet.", "error")
                return
            try:
                try:
                    result = self._wp9904_call(fn, self.root, recipe_id,
                                               reason=reason, cfg=self.cfg)
                except TypeError:
                    result = fn(self.root, recipe_id, reason=reason)
            except Exception as exc:
                self._append(f"recipes retire: {exc}", "error")
                return
            self._append(f"Recipe {recipe_id} retired "
                         f"(contradiction recorded): {reason}", "system")
            text = self._wp9904_describe(result)
            if text:
                self._append(text, "system")
            return
        if action == "promote":
            self._recipes_promote(rest)
            return
        self._append("Usage: /recipes [list|show ID|verify ID|retire ID "
                     "REASON|promote KEY=VALUE...]", "error")

    def _recipes_promote(self, arg: str) -> None:
        """`/recipes promote problem=... fix=... verification=... [k=v ...]`.

        Optional keys: verification_rationale (alias of verification),
        model_tier, model_version, prerequisites (comma list), scope (comma
        list), source_sha, rollback_ref, recipe_id, target_files (comma list).
        Three bare positional values also work: problem, fix, rationale."""
        mod = self._wp9904_module("evidence_recipes")
        fn = self._wp9904_fn(mod, "promote_project_recipe")
        if fn is None:
            self._append("recipes: the project-recipe backend is not "
                         "available in this build yet.", "error")
            return
        values: dict[str, str] = {}
        positional: list[str] = []
        for token in shlex.split(arg) if arg else []:
            if "=" in token and token[:token.index("=")].strip().isidentifier():
                key, _, value = token.partition("=")
                values[key.strip().lower()] = value.strip().strip("\"'")
            else:
                positional.append(token)
        if positional and not values:
            while len(positional) < 3:
                positional.append("")
            values = {"problem": positional[0], "fix": positional[1],
                      "verification": positional[2]}
        problem = values.get("problem", "")
        fix = values.get("fix", "")
        rationale = (values.get("verification")
                     or values.get("verification_rationale") or "")
        missing = [name for name, value in
                   (("problem", problem), ("fix", fix),
                    ("verification", rationale)) if not value]
        if missing:
            self._append(
                "recipes promote: missing " + ", ".join(missing) + ". Use "
                "key=value pairs, e.g. /recipes promote problem=\"tests "
                "flake on retry\" fix=\"seed the tmp dir\" "
                "verification=\"suite passes 10/10 twice\" "
                "[model_tier=small scope=tests]", "error")
            return

        def split_list(raw: str) -> list[str]:
            return [p.strip() for p in raw.replace(";", ",").split(",")
                    if p.strip()]

        kwargs = {
            "problem": problem,
            "fix": fix,
            "verification_rationale": rationale,
            "model_tier": values.get("model_tier", ""),
            "model_version": values.get("model_version", ""),
            "prerequisites": split_list(values.get("prerequisites", "")),
            "scope": split_list(values.get("scope", "")),
            "source_sha": values.get("source_sha", ""),
            "rollback_ref": values.get("rollback_ref", ""),
            "target_files": split_list(values.get("target_files",
                                                  values.get("files", ""))),
        }
        if values.get("recipe_id"):
            kwargs["recipe_id"] = values["recipe_id"]
        try:
            result = self._wp9904_call(fn, self.root, **kwargs)
        except Exception as exc:
            self._append(f"recipes promote: {exc}", "error")
            return
        self._append("Recipe promoted to the project's rationale memory.",
                     "system")
        text = self._wp9904_describe(result)
        if text:
            self._append(text, "system")

    def _import_command(self, arg: str) -> None:
        """`/import --dry-run PATH | --apply PATH | --rollback [ID]`."""
        words = arg.split()
        action = ""
        for tok in words:
            low = tok.lower()
            if low in ("--dry-run", "--dryrun", "--dry", "--preview"):
                action = "preview"
            elif low in ("--apply", "--doit"):
                action = "apply"
            elif low in ("--rollback", "--undo"):
                action = "rollback"
        rest = [t for t in words if not t.lower().startswith("--")]
        path = rest[0] if rest else ""
        mod = self._wp9904_module("importers")
        if not action:
            self._append(
                "Usage: /import --dry-run PATH | --apply PATH | "
                "--rollback [ID]", "error")
            return
        if action == "rollback":
            fn = self._wp9904_fn(mod, "rollback_import")
            if fn is None:
                self._append("import: the import backend is not available "
                             "in this build yet.", "error")
                return
            rollback_id = rest[0] if rest else None
            if rollback_id and not self._confirm(
                    f"Roll back import snapshot {rollback_id}? (y/N):"):
                self._append("import rollback cancelled", "system")
                return
            try:
                result = fn(self.root, rollback_id)
            except Exception as exc:
                self._append(f"import rollback: {exc}", "error")
                return
            self._append("Import rolled back.", "system")
            text = self._wp9904_describe(result)
            if text:
                self._append(text, "system")
            return
        preview_fn = self._wp9904_fn(mod, "preview_import")
        if preview_fn is None:
            self._append("import: the import backend is not available in "
                         "this build yet.", "error")
            return
        if not path:
            self._append("Usage: /import --dry-run PATH (then --apply PATH "
                         "after reviewing)", "error")
            return
        path = path.strip("\"'")
        try:
            try:
                preview = self._wp9904_call(preview_fn, self.root, path,
                                            kind="auto")
            except TypeError:
                preview = preview_fn(self.root, path)
        except Exception as exc:
            self._append(f"import: {exc}", "error")
            return
        items = self._wp9904_items(preview)
        if not items:
            self._append("Import preview: nothing importable found.", "system")
            return
        self._append(f"Import preview ({len(items)} item(s), dry-run: "
                     "nothing was written):", "system")
        for item in items[:20]:
            self._append("  " + item, "system")
        refused = self._wp9904_refusals(preview)
        if refused:
            for line in refused[:5]:
                self._append(line, "error")
            if len(refused) > 5:
                self._append(f"  \u2026 and {len(refused) - 5} more refused "
                             "entries.", "error")
            self._append("Refused entries are never imported: secrets stay "
                         "masked and execution grants (allow_shell, "
                         "allow_write, auto_route_allow_hosted) are never "
                         "carried across.", "system")
        if action == "preview":
            self._append("Dry run only. Review the list above, then run "
                         "`/import --apply " + path + "` to write it.",
                         "system")
            return
        fn = self._wp9904_fn(mod, "apply_import")
        if fn is None:
            self._append("import: the import backend is not available in "
                         "this build yet.", "error")
            return
        if refused and not self._confirm(
                "Some entries were refused (secrets/grants, never imported). "
                "Apply the remaining items anyway? (y/N):"):
            self._append("import apply cancelled", "system")
            return
        if not self._confirm(f"Apply import of {path} into this project now? "
                             "(y/N):"):
            self._append("import apply cancelled", "system")
            return
        try:
            try:
                result = self._wp9904_call(fn, self.root, path, kind="auto",
                                           on_conflict="skip")
            except TypeError:
                result = fn(self.root, path)
        except Exception as exc:
            self._append(f"import apply: {exc}", "error")
            return
        self._append("Import applied. Roll it back with "
                     "`/import --rollback`.", "system")
        text = self._wp9904_describe(result)
        if text:
            self._append(text, "system")

    @staticmethod
    def _wp9904_items(preview) -> list[str]:
        """Compact 'status source -> target' lines from a preview payload."""
        if preview is None:
            return []
        data = preview
        if not isinstance(data, dict):
            asdict = getattr(preview, "as_dict", None) or getattr(
                preview, "to_dict", None)
            if callable(asdict):
                try:
                    data = asdict()
                except Exception:
                    data = {}
        items = data.get("items") if isinstance(data, dict) else None
        lines: list[str] = []
        for item in items or []:
            if isinstance(item, dict):
                status = str(item.get("status") or item.get("action") or "?")
                src = str(item.get("source") or item.get("source_path")
                          or item.get("path") or "")
                dst = str(item.get("target") or item.get("target_path") or "")
                lines.append(_untrusted_text(f"{status}: {src} -> {dst}"))
            else:
                lines.append(_untrusted_text(str(item)))
        return lines

    @staticmethod
    def _wp9904_refusals(preview) -> list[str]:
        """Human lines for refused secrets / execution grants, if any."""
        if not isinstance(preview, dict):
            return []
        lines: list[str] = []
        for key, label in (("refused_secrets", "Refused secret (masked)"),
                           ("refused_grants", "Refused execution grant")):
            for entry in preview.get(key) or []:
                if isinstance(entry, dict):
                    name = str(entry.get("field") or entry.get("key")
                               or entry.get("name") or entry.get("grant")
                               or "?")
                    where = str(entry.get("source") or entry.get("path")
                                or "")
                    extra = str(entry.get("preview") or entry.get("masked")
                                or entry.get("reason")
                                or entry.get("value") or "")
                    lines.append(
                        f"{label}: {name} {where} {extra}".rstrip())
                else:
                    lines.append(f"{label}: {entry}")
        return [_untrusted_text(line) for line in lines]

    def _procs(self, arg: str) -> None:
        words = arg.split(None, 1)
        action = words[0].lower() if words else "list"
        rest = words[1].strip() if len(words) > 1 else ""
        if action == "list":
            try:
                self._append(processes.render_list(self.root), "system")
            except Exception as exc:
                self._append(f"could not list processes: {exc}", "error")
            return
        if action == "follow":
            # WP-9906 5s async: bounded live tail of an auto-backgrounded
            # task. Runs on the cancellable worker so the UI stays live;
            # Esc/Ctrl+C stops following (the task itself keeps running).
            if not rest:
                self._append("Usage: /procs follow <name>", "error")
                return
            name = rest.split()[0]
            self._append(f"following {name} (Esc/Ctrl+C stops following; "
                         "the task keeps running in the background)",
                         "system")

            def work():
                cancel_ev = getattr(self, "_cancel_event", None)
                return _follow_background_log(
                    self.root, name, should_stop=(cancel_ev.is_set
                                                  if cancel_ev is not None
                                                  else None))

            def on_done(holder):
                error = holder.get("error")
                if error is not None:
                    cancelled = (isinstance(error, KeyboardInterrupt)
                                 or (isinstance(error, llm_mod.LLMError)
                                     and getattr(error, "kind", "")
                                     == "cancelled"))
                    if cancelled:
                        self._append(
                            f"follow stopped; the task keeps running "
                            f"(/procs logs {name} re-reads the tail)",
                            "system")
                    else:
                        self._append(f"procs follow: {error}", "error")
                    return
                out = str(holder.get("result") or "").strip()
                self._append(out or f"no output recorded for {name}",
                             "system")

            self._dispatch_task(work, on_done)
            return
        if action in ("logs", "stop"):
            if not rest:
                self._append(f"Usage: /procs {action} <name>", "error")
                return
            try:
                if action == "logs":
                    self._append(processes.logs(self.root, rest), "system")
                else:
                    self._append(processes.stop(self.root, rest), "system")
            except Exception as exc:
                self._append(f"procs {action}: {exc}", "error")
            return
        self._append("Usage: /procs [list|logs NAME|follow NAME|stop NAME]",
                     "error")

    def _campaign(self, arg: str) -> None:
        """`/campaign` cockpit: status and operator actions, shared with the GUI."""
        from .. import campaign_cockpit as cockpit
        from . import render as render_mod
        lang = self.lang

        def tr(key, **kw):
            return i18n.t(f"tui.campaign.{key}", lang=lang, **kw)

        words = arg.split(None, 1)
        action = words[0].lower() if words else ""
        rest = words[1].strip() if len(words) > 1 else ""
        known = ("plan", "approve", "pause", "resume", "run", "steer",
                 "reassign", "gate", "restore", "takeover", "list", "status",
                 "rescue")
        try:
            if action == "rescue":
                import json as _json
                parts = rest.split(None, 1)
                step = parts[0].lower() if parts else ""
                try:
                    params = _json.loads(parts[1]) if len(parts) > 1 else {}
                except ValueError:
                    self._append("rescue: params must be valid JSON",
                                 "error")
                    return
                if not isinstance(params, dict):
                    self._append("rescue: params must be a JSON object",
                                 "error")
                    return
                try:
                    out = cockpit.rescue_action(self.root, self.cfg, step,
                                                params)
                except cockpit.CockpitError as exc:
                    self._append(tr("error", detail=exc.detail), "error")
                    return
                self._append(_json.dumps(out, indent=2, sort_keys=True,
                                         default=str), "system")
                return
            if action == "plan":
                if not rest:
                    self._append(tr("usage_plan"), "error")
                    return
                out = cockpit.plan_campaign_action(self.root, rest)
                self._append(tr("planned", id=out["campaign_id"],
                                path=out["journal_path"]), "system")
                self._append(tr("approve_hint", id=out["campaign_id"]), "system")
                return
            if action == "list":
                rows = cockpit.list_payload(self.root)["campaigns"]
                if not rows:
                    self._append(tr("none_yet"), "system")
                    return
                lines = []
                for row in rows:
                    verdict = row.get("verdict") or {}
                    vstate = (f" [{verdict['state']}]"
                              if verdict.get("state") else "")
                    lines.append(
                        f"{row['campaign_id']:<28} {row['status']:<10}"
                        f"{vstate} {row.get('goal', '')[:60]}")
                self._append("\n".join(lines), "system")
                return
            if action in ("", "status") or action not in known:
                target = rest if action in ("", "status") else arg.strip()
                cid = target.split()[0] if target else ""
                cid = cid or cockpit.latest_campaign_id(self.root)
                if not cid:
                    self._append(tr("none_yet"), "system")
                    return
                detail = cockpit.detail_payload(self.root, cid)
                lines = list(render_mod.campaign_dag_lines(detail, tr))
                # WP-9627: the same six-state verdict the CLI reports.
                verdict = detail.get("verdict") or {}
                if verdict.get("state"):
                    lines.append(f"verdict: {verdict['state']} "
                                 f"(exit {verdict.get('exit_code')}) "
                                 f"-- {verdict.get('reason', '')}")
                    for row in verdict.get("work_packages") or []:
                        lines.append(f"  {row.get('wp_id', '?'):<14} "
                                     f"{row.get('state', '?')}")
                self._append("\n".join(lines), "system")
                return
            parts = rest.split(None, 3)
            cid = parts[0] if parts else ""
            if action == "run":
                if not cid:
                    self._append(tr("usage_id", action="run"), "error")
                    return

                def work():
                    try:
                        out = cockpit.run_campaign(self.root, cid, cfg=self.cfg)
                    except cockpit.CockpitError as exc:
                        self._append(tr("error", detail=exc.detail), "error")
                        return
                    applied = len(out.get("applied") or [])
                    failed = len(out.get("failed") or [])
                    self._append(
                        f"Campaign {out.get('campaign_id') or cid}: "
                        f"{out.get('status') or 'done'} "
                        f"(applied {applied}, failed {failed})", "system")
                    verdict = out.get("verdict") or {}
                    if verdict.get("state"):
                        self._append(
                            f"verdict: {verdict['state']} "
                            f"(exit {verdict.get('exit_code')})", "system")
                # WP-9107: /campaign run executes the real agent on the
                # cancellable worker thread (permission prompts answered inline).
                self._run_heavy(work)
                return
            if action in ("approve", "pause", "resume"):
                fn = {"approve": cockpit.approve_campaign,
                      "pause": cockpit.pause_campaign,
                      "resume": cockpit.resume_campaign}[action]
                if not cid:
                    self._append(tr("usage_id", action=action), "error")
                    return
                out = fn(self.root, cid)
                self._append(tr(f"done_{action}", id=out["campaign_id"]), "system")
                if action == "resume" and out.get("budget_exceeded"):
                    self._append(tr("budget_still_paused", reason=out["budget_reason"]),
                                 "error")
                return
            if action == "steer":
                if len(parts) < 3:
                    self._append(tr("usage_steer"), "error")
                    return
                out = cockpit.steer_campaign(self.root, cid, parts[1],
                                             " ".join(parts[2:]))
                self._append(tr("done_steer", id=out["campaign_id"],
                                wp=out["wp_id"]), "system")
                return
            if action == "reassign":
                if len(parts) < 3:
                    self._append(tr("usage_reassign"), "error")
                    return
                out = cockpit.reassign_campaign(self.root, cid, parts[1], parts[2])
                self._append(tr("done_reassign", wp=out["wp_id"],
                                profile=out["profile_tier"]), "system")
                return
            if action == "gate":
                if len(parts) < 3 or parts[2].lower() not in ("approve", "reject"):
                    self._append(tr("usage_gate"), "error")
                    return
                reason = parts[3] if len(parts) > 3 else ""
                out = cockpit.gate_campaign(self.root, cid, parts[1],
                                            parts[2].lower(), reason=reason)
                self._append(tr("done_gate", wp=out["wp_id"],
                                decision=out["decision"], status=out["status"]),
                             "system")
                return
            if action in ("restore", "takeover"):
                if len(parts) < 2:
                    self._append(tr("usage_wp", action=action), "error")
                    return
                if action == "restore":
                    out = cockpit.restore_campaign_checkpoint(self.root, cid, parts[1])
                    self._append(tr("done_restore", wp=out["wp_id"],
                                    checkpoint=out["checkpoint_id"]), "system")
                else:
                    out = cockpit.takeover_campaign(self.root, cid, parts[1])
                    self._append(tr("done_takeover", wp=out["takeover_wp_id"],
                                    id=out["campaign_id"],
                                    path=out["worktree_path"] or "-"), "system")
                return
        except cockpit.CockpitError as exc:
            self._append(tr("error", detail=exc.detail), "error")
            return
        self._append(tr("usage"), "error")

    # --- child subagents control & observability (WP-9109 / Task 9H) -------
    def _tui_child_store(self) -> dict[str, dict]:
        store = getattr(self, "_tui_children", None)
        if not isinstance(store, dict):
            store = {}
            self._tui_children = store
        return store

    def _tui_child_cancel_events(self) -> dict[str, threading.Event]:
        evs = getattr(self, "_tui_child_cancels", None)
        if not isinstance(evs, dict):
            evs = {}
            self._tui_child_cancels = evs
        return evs

    def _tui_check_child_project(self, child_id: str) -> str:
        """Return an error string if `child_id` belongs to a different project."""
        cid = str(child_id or "").strip()
        if not cid or self.root is None:
            return ""
        cur_key = security.normalize_project_root(self.root)
        in_mem = self._tui_child_store().get(cid)
        if in_mem is not None:
            m_root = str(in_mem.get("project_root") or "")
            if m_root and cur_key and m_root != cur_key:
                return (
                    f"Rechazado: el hijo '{cid}' pertenece a otro proyecto ({m_root})."
                    if self.lang == "es" else
                    f"Refused cross-project child '{cid}' control (root {m_root!r} != {cur_key!r})."
                )
        try:
            from .. import session_store
            with session_store.SessionStore(self.root, read_only=True) as st:
                rec = st.get_session(cid)
                if rec is not None:
                    r_key = security.normalize_project_root(rec.project_root)
                    if r_key and cur_key and r_key != cur_key:
                        return (
                            f"Rechazado: el hijo '{cid}' pertenece a otro proyecto ({rec.project_root})."
                            if self.lang == "es" else
                            f"Refused cross-project child '{cid}' continuation (root {rec.project_root!r} != {str(self.root)!r})."
                        )
                    return ""
            with session_store.SessionStore(None, read_only=True) as gst:
                grec = gst.get_session(cid)
                if grec is not None:
                    g_key = security.normalize_project_root(grec.project_root)
                    if g_key and cur_key and g_key != cur_key:
                        return (
                            f"Rechazado: el hijo '{cid}' pertenece a otro proyecto ({grec.project_root})."
                            if self.lang == "es" else
                            f"Refused cross-project child '{cid}' continuation (root {grec.project_root!r} != {str(self.root)!r})."
                        )
        except Exception:
            pass
        return ""

    def _collect_tui_children(self) -> dict[str, dict]:
        """Aggregate child subagents from SessionStore, events.jsonl, and live TUI state."""
        import json as _json
        children: dict[str, dict] = {}
        cur_key = security.normalize_project_root(self.root) if self.root is not None else ""

        def _ensure(cid: str) -> dict:
            rec = children.get(cid)
            if rec is None:
                rec = {
                    "child_id": cid,
                    "role": "explore",
                    "brief": "",
                    "profile": "",
                    "model": "",
                    "is_hosted": False,
                    "status": "done",
                    "files_touched": [],
                    "checks": [],
                    "cost_usd": 0.0,
                    "duration_s": 0.0,
                    "worktree_branch": "",
                    "independent_verification": False,
                    "digest_preview": "",
                    "error": "",
                    "steps": [],
                    "swap": None,
                    "conflict": None,
                    "evidence_scope": [],
                    "project_root": cur_key,
                    "turns": [],
                }
                children[cid] = rec
            return rec

        # 1. Persisted child sessions in SessionStore
        if self.root is not None:
            try:
                from .. import session_store
                with session_store.SessionStore(self.root, read_only=True) as st:
                    for srec in st.list_sessions(limit=100, include_archived=True):
                        meta = dict(getattr(srec, "metadata", None) or {})
                        if not meta.get("subagent"):
                            continue
                        s_key = security.normalize_project_root(getattr(srec, "project_root", ""))
                        if s_key and cur_key and s_key != cur_key:
                            continue
                        cid = str(srec.session_id)
                        rec = _ensure(cid)
                        rec["role"] = str(meta.get("role") or rec["role"])
                        rec["brief"] = str(getattr(srec, "title", "") or rec["brief"])
                        rec["profile"] = str(meta.get("profile") or rec["profile"])
                        rec["model"] = str(meta.get("model") or getattr(srec, "model", "") or rec["model"])
                        rec["status"] = str(getattr(srec, "status", "done") or "done")
                        rec["turns"] = [
                            {
                                "role": str(getattr(t, "role", "user") or "user"),
                                "content": safety.redact(str(getattr(t, "content", "") or ""))[:400],
                            }
                            for t in st.lineage(cid)[-10:]
                        ]
            except Exception:
                pass

        # 2. Structured M9 subagent events in .pedacito/events.jsonl
        if self.root is not None:
            ev_path = Path(self.root) / ".pedacito" / "events.jsonl"
            if ev_path.is_file():
                try:
                    raw_lines = ev_path.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]
                except OSError:
                    raw_lines = []
                last_swap = None
                for ln in raw_lines:
                    if not ln.strip():
                        continue
                    try:
                        ev = _json.loads(ln)
                    except ValueError:
                        continue
                    kind = str(ev.get("event") or ev.get("kind") or "")
                    if kind == "subagent_swap":
                        last_swap = ev
                        continue
                    cid = str(ev.get("child_id") or ev.get("session_id") or "").strip()
                    if not cid or kind not in (
                        "subagent_start", "subagent_step", "subagent_finished", "subagent_conflict"
                    ):
                        continue
                    rec = _ensure(cid)
                    if ev.get("role"):
                        rec["role"] = str(ev["role"])
                    if ev.get("brief"):
                        rec["brief"] = str(ev["brief"])
                    if ev.get("profile"):
                        rec["profile"] = str(ev["profile"])
                    if ev.get("model"):
                        rec["model"] = str(ev["model"])
                    if "is_hosted" in ev:
                        rec["is_hosted"] = bool(ev["is_hosted"])
                    if ev.get("evidence_scope") is not None:
                        rec["evidence_scope"] = list(ev.get("evidence_scope") or [])
                    if kind == "subagent_start":
                        rec["status"] = str(ev.get("status") or "running")
                        if last_swap is not None and (not ev.get("run_id") or last_swap.get("run_id") == ev.get("run_id")):
                            rec["swap"] = dict(last_swap)
                    elif kind == "subagent_step":
                        rec["status"] = str(ev.get("status") or "running")
                        rec["steps"].append({
                            "step_index": ev.get("step_index") or (len(rec["steps"]) + 1),
                            "action": ev.get("action") or "step",
                            "summary": safety.redact(str(ev.get("summary") or ""))[:200],
                        })
                        if ev.get("cost_usd") is not None:
                            rec["cost_usd"] = max(float(rec["cost_usd"] or 0.0), float(ev.get("cost_usd") or 0.0))
                    elif kind == "subagent_conflict":
                        rec["conflict"] = dict(ev)
                        rec["status"] = "review"
                        for p in (ev.get("paths") or []):
                            if p not in rec["files_touched"]:
                                rec["files_touched"].append(p)
                    elif kind == "subagent_finished":
                        ok_val = bool(ev.get("ok", True))
                        rec["status"] = str(ev.get("status") or ("done" if ok_val else "failed"))
                        if "files_touched" in ev:
                            rec["files_touched"] = list(ev.get("files_touched") or [])
                        if "checks" in ev:
                            rec["checks"] = list(ev.get("checks") or [])
                        if "cost_usd" in ev:
                            rec["cost_usd"] = float(ev.get("cost_usd") or 0.0)
                        if "duration_s" in ev:
                            rec["duration_s"] = float(ev.get("duration_s") or 0.0)
                        if ev.get("worktree_branch"):
                            rec["worktree_branch"] = str(ev["worktree_branch"])
                        rec["independent_verification"] = bool(ev.get("independent_verification", False))
                        rec["error"] = safety.redact(str(ev.get("error") or ""))
                        rec["digest_preview"] = safety.redact(str(ev.get("digest_preview") or ""))

        # 3. Overlay live in-memory TUI child state (cancels / retries / followups)
        for cid, mem in self._tui_child_store().items():
            rec = _ensure(cid)
            for k, v in mem.items():
                if v not in (None, "", []):
                    rec[k] = v
                elif k in ("status", "error", "digest_preview") and k in mem:
                    rec[k] = v

        return children

    @staticmethod
    def _tui_child_status_label(status: str, lang: str) -> str:
        s = str(status or "running").strip().lower()
        if i18n.normalize_lang(lang) == "es":
            return {
                "queued": "en cola",
                "loading": "cargando",
                "running": "en curso",
                "waiting": "en espera",
                "review": "revision",
                "done": "terminada",
                "failed": "fallida",
                "cancelled": "cancelada",
            }.get(s, s)
        return s

    def _agents_command(self, arg: str) -> None:
        """`/agents [list|inspect ID|cancel ID|all|retry ID|followup ID MSG]`."""
        es = i18n.normalize_lang(self.lang) == "es"
        raw = str(arg or "").strip()
        parts = raw.split(None, 2) if raw else []
        sub = parts[0].lower() if parts else "list"

        children = self._collect_tui_children()

        if sub in ("", "list", "ls"):
            if not children:
                self._append(
                    "No hay subagentes registrados en este proyecto."
                    if es else
                    "No child subagents recorded in this project.",
                    "system",
                )
                return
            lines = [
                f"Subagentes ({len(children)}):" if es else f"Child subagents ({len(children)}):"
            ]
            for cid, rec in children.items():
                st_lbl = self._tui_child_status_label(rec.get("status", "done"), self.lang)
                files_n = len(rec.get("files_touched") or [])
                cost = float(rec.get("cost_usd") or 0.0)
                model = rec.get("model") or rec.get("profile") or "-"
                brief = safety.redact(str(rec.get("brief") or ""))[:80]
                lines.append(
                    f"  {cid:<14} [{st_lbl}] {rec.get('role', 'explore'):<8} "
                    f"model={model} files={files_n} ${cost:.4f} — {brief}"
                )
            self._append("\n".join(lines), "system")
            return

        if sub == "inspect":
            cid = parts[1].strip() if len(parts) > 1 else ""
            if not cid:
                self._append("Uso: /agents inspect <id>" if es else "Usage: /agents inspect <id>", "error")
                return
            err = self._tui_check_child_project(cid)
            if err:
                self._append(err, "error")
                return
            rec = children.get(cid)
            if rec is None:
                self._append(
                    f"No se encontro el subagente '{cid}' en este proyecto."
                    if es else
                    f"Unknown child subagent '{cid}' in this project.",
                    "error",
                )
                return
            st_lbl = self._tui_child_status_label(rec.get("status", "done"), self.lang)
            files = rec.get("files_touched") or []
            checks = rec.get("checks") or []
            lines = [
                f"{'Subagente' if es else 'Child'} {cid} [{st_lbl}]",
                f"  {'Rol' if es else 'Role'}: {rec.get('role', 'explore')} | "
                f"{'Perfil' if es else 'Profile'}: {rec.get('profile') or '-'} | "
                f"{'Modelo' if es else 'Model'}: {rec.get('model') or '-'}",
                f"  {'Encargo' if es else 'Brief'}: {safety.redact(str(rec.get('brief') or '-'))}",
                f"  {'Coste' if es else 'Cost'}: ${float(rec.get('cost_usd') or 0.0):.4f} | "
                f"{'Duracion' if es else 'Duration'}: {float(rec.get('duration_s') or 0.0):.2f}s",
            ]
            if rec.get("worktree_branch"):
                lines.append(f"  worktree: {rec['worktree_branch']}")
            if rec.get("role") == "verifier":
                indep = bool(rec.get("independent_verification"))
                lines.append(
                    f"  {'Verificacion independiente' if es else 'Independent verification'}: {indep}"
                )
            if files:
                lines.append(f"  {'Archivos' if es else 'Files touched'}: {', '.join(files)}")
            if checks:
                chk_txt = "; ".join(
                    f"{'OK' if c.get('ok') else 'FAIL'}: {c.get('command', '')}"
                    for c in checks if isinstance(c, dict)
                )
                lines.append(f"  {'Pruebas' if es else 'Checks'}: {chk_txt}")
            if rec.get("swap"):
                sw = rec["swap"]
                lines.append(
                    f"  swap: {sw.get('from_state', '?')} -> {sw.get('to_state', '?')} "
                    f"({sw.get('unloaded_model', '')} -> {sw.get('loaded_model', '')})"
                )
            if rec.get("conflict"):
                from .common import tui_localized as _tl_conflict
                cf = rec["conflict"]
                # WP-91104: the structured conflict/diff preview before a
                # merge -- what clashed, on which branch, where the
                # recoverable patch lives and how it resolves.
                lines.append(
                    "  " + _tl_conflict(
                        "conflict.preview_title",
                        "Conflict preview (needs your decision before merge)",
                        lang=self.lang))
                lines.append(
                    f"  {'Tipo' if es else 'Kind'}: {cf.get('conflict_kind', '')}"
                    + (f" | {'rama' if es else 'branch'}: "
                       f"{cf['worktree_branch']}"
                       if cf.get("worktree_branch") else ""))
                cf_paths = cf.get("paths") or []
                if isinstance(cf_paths, (list, tuple)) and cf_paths:
                    lines.append(
                        f"  {'Archivos' if es else 'Files'}: "
                        + ", ".join(str(p) for p in cf_paths))
                hint = str(cf.get("resolution_hint") or "").strip()
                patch = str(cf.get("recoverable_patch_path") or "").strip()
                n_files = len(cf_paths) if isinstance(cf_paths, (list, tuple)) \
                    else 0
                # The shared locale contract formats `conflict.preview_body`
                # with the conflicting file count; the resolution hint and the
                # recoverable patch path stay on their own lines.
                body = _tl_conflict(
                    "conflict.preview_body",
                    "{files} files conflict; review the recoverable patch "
                    "before applying it",
                    lang=self.lang, files=str(n_files))
                lines.append(f"  {body}")
                if hint:
                    lines.append(
                        f"  {'Pista' if es else 'Hint'}: {hint}")
                if patch:
                    lines.append(
                        f"  {'Parche' if es else 'Patch'}: {patch}")
            if rec.get("error"):
                lines.append(f"  {'Error' if es else 'Error'}: {rec['error']}")
            if rec.get("digest_preview"):
                lines.append(f"  {'Resultado' if es else 'Result'}: {rec['digest_preview']}")
            for st in (rec.get("steps") or [])[-5:]:
                lines.append(f"    #{st.get('step_index', '?')} {st.get('action', '')}: {st.get('summary', '')}")
            for t in (rec.get("turns") or [])[-4:]:
                lines.append(f"    [{t.get('role', 'user')}] {t.get('content', '')[:160]}")
            self._append("\n".join(lines), "system")
            return

        if sub == "cancel":
            target = parts[1].strip() if len(parts) > 1 else ""
            if not target:
                self._append(
                    "Uso: /agents cancel <id|all>" if es else "Usage: /agents cancel <id|all>",
                    "error",
                )
                return
            active_states = {"queued", "loading", "running", "waiting"}
            if target.lower() == "all":
                cancelled_ids: list[str] = []
                preserved_ids: list[str] = []
                for cid, rec in children.items():
                    if str(rec.get("status") or "").lower() in active_states:
                        ev = self._tui_child_cancel_events().get(cid)
                        if ev is not None:
                            ev.set()
                        mem = dict(rec, status="cancelled", error="cancelled by user")
                        self._tui_child_store()[cid] = mem
                        cancelled_ids.append(cid)
                        if self.elog is not None:
                            try:
                                self.elog.emit(
                                    "subagent_finished",
                                    child_id=cid,
                                    role=rec.get("role") or "explore",
                                    ok=False,
                                    status="cancelled",
                                    error="cancelled by user",
                                )
                            except Exception:
                                pass
                    else:
                        preserved_ids.append(cid)
                try:
                    from .. import subagent as _subagent_mod
                    _subagent_mod.cancel_all_active_children(root=self.root)
                except Exception:
                    pass
                self._append(
                    (
                        f"Cancelados {len(cancelled_ids)} hijo(s) activos; "
                        f"preservados {len(preserved_ids)} hermano(s)."
                    ) if es else (
                        f"Cancelled {len(cancelled_ids)} active child(ren); "
                        f"preserved {len(preserved_ids)} sibling(s)."
                    ),
                    "system",
                )
                return

            err = self._tui_check_child_project(target)
            if err:
                self._append(err, "error")
                return
            rec = children.get(target)
            if rec is None:
                self._append(
                    f"No se encontro el subagente '{target}'." if es else f"Unknown child '{target}'.",
                    "error",
                )
                return
            cur_st = str(rec.get("status") or "").lower()
            if cur_st not in active_states:
                self._append(
                    (
                        f"El hijo '{target}' ya esta en estado terminal ({cur_st})."
                    ) if es else (
                        f"Child '{target}' is already terminal ({cur_st})."
                    ),
                    "system",
                )
                return
            ev = self._tui_child_cancel_events().get(target)
            if ev is not None:
                ev.set()
            try:
                from .. import subagent as _subagent_mod
                fn_one = getattr(_subagent_mod, "cancel_active_child", None)
                if callable(fn_one):
                    fn_one(target)
            except Exception:
                pass
            self._tui_child_store()[target] = dict(rec, status="cancelled", error="cancelled by user")
            if self.elog is not None:
                try:
                    self.elog.emit(
                        "subagent_finished",
                        child_id=target,
                        role=rec.get("role") or "explore",
                        ok=False,
                        status="cancelled",
                        error="cancelled by user",
                    )
                except Exception:
                    pass
            self._append(
                f"Hijo '{target}' cancelado (hermanos preservados)."
                if es else
                f"Cancelled child '{target}' (siblings preserved).",
                "system",
            )
            return

        if sub == "retry":
            cid = parts[1].strip() if len(parts) > 1 else ""
            if not cid:
                self._append("Uso: /agents retry <id>" if es else "Usage: /agents retry <id>", "error")
                return
            err = self._tui_check_child_project(cid)
            if err:
                self._append(err, "error")
                return
            rec = children.get(cid)
            if rec is None:
                self._append(
                    f"No se encontro el subagente '{cid}'." if es else f"Unknown child '{cid}'.",
                    "error",
                )
                return
            cur_st = str(rec.get("status") or "").lower()
            if cur_st not in ("failed", "cancelled"):
                self._append(
                    (
                        f"Solo se pueden reintentar hijos fallidos o cancelados (estado actual: {cur_st})."
                    ) if es else (
                        f"Only failed or cancelled children can be retried (current status: {cur_st})."
                    ),
                    "error",
                )
                return
            brief = str(rec.get("brief") or "").strip()
            if not brief:
                self._append(
                    "El hijo no tiene encargo para reintentar." if es else "Child has no brief to retry.",
                    "error",
                )
                return
            self._run_tui_child_async(
                cid=cid,
                rec=rec,
                brief=brief,
                is_followup=False,
            )
            return

        if sub == "followup":
            if len(parts) < 3 or not parts[1].strip() or not parts[2].strip():
                self._append(
                    "Uso: /agents followup <id> <mensaje>" if es else "Usage: /agents followup <id> <msg>",
                    "error",
                )
                return
            cid = parts[1].strip()
            msg = parts[2].strip()
            err = self._tui_check_child_project(cid)
            if err:
                self._append(err, "error")
                return
            rec = children.get(cid)
            if rec is None:
                self._append(
                    f"No se encontro el subagente '{cid}'." if es else f"Unknown child '{cid}'.",
                    "error",
                )
                return
            cur_st = str(rec.get("status") or "").lower()
            if cur_st in {"queued", "loading", "running", "waiting"}:
                self._append(
                    (
                        f"El hijo '{cid}' sigue activo ({cur_st}); espera o cancelalo antes."
                    ) if es else (
                        f"Child '{cid}' is currently {cur_st}; wait or cancel before follow-up."
                    ),
                    "error",
                )
                return
            self._run_tui_child_async(
                cid=cid,
                rec=rec,
                brief=msg,
                is_followup=True,
            )
            return

        self._append(
            "Uso: /agents [list|inspect ID|cancel ID|all|retry ID|followup ID MSG]"
            if es else
            "Usage: /agents [list|inspect ID|cancel ID|all|retry ID|followup ID MSG]",
            "error",
        )

    def _run_tui_child_async(self, *, cid: str, rec: dict, brief: str, is_followup: bool) -> None:
        from .. import session_ctx
        from ..tools import execution as exec_mod

        es = i18n.normalize_lang(self.lang) == "es"
        role = str(rec.get("role") or "explore")
        profile = str(rec.get("profile") or "")
        scope = list(rec.get("evidence_scope") or [])
        run_cfg = session_ctx.clone_config(self.cfg)
        cancel_ev = threading.Event()
        self._tui_child_cancel_events()[cid] = cancel_ev
        try:
            run_cfg._cancel_event = cancel_ev
        except Exception:
            pass
        self._tui_child_store()[cid] = dict(rec, status="running", brief=brief, error="")
        if self.elog is not None:
            try:
                self.elog.emit(
                    "subagent_start",
                    child_id=cid,
                    role=role,
                    brief=brief[:200],
                    profile=profile,
                    model=str(getattr(run_cfg, "model", "") or rec.get("model") or ""),
                    evidence_scope=scope,
                    status="running",
                )
            except Exception:
                pass
        self._append(
            (
                f"{'Continuando' if is_followup else 'Reintentando'} hijo {cid} ({role})..."
                if es else
                f"{'Follow-up on' if is_followup else 'Retrying'} child {cid} ({role})..."
            ),
            "system",
        )

        def work():
            client, _agent, idx = self._ensure_backend()
            args = {
                "role": role,
                "content": brief,
                "evidence_scope": scope,
            }
            if profile:
                args["profile"] = profile
            if is_followup:
                args["session_id"] = cid
            return exec_mod.tool_task_dispatch(idx, run_cfg, client, args)

        def on_done(holder):
            self._tui_child_cancel_events().pop(cid, None)
            err = holder.get("error")
            res_text = str(holder.get("result") or "")
            if cancel_ev.is_set() or isinstance(err, KeyboardInterrupt):
                self._tui_child_store()[cid] = dict(rec, status="cancelled", error="cancelled")
                self._append(f"[{cid}] {'cancelado' if es else 'cancelled'}", "system")
            elif err is not None or res_text.startswith("ERROR:"):
                msg = str(err) if err is not None else res_text
                self._tui_child_store()[cid] = dict(rec, status="failed", error=msg)
                self._append(f"[{cid}] {msg}", "error")
            else:
                self._tui_child_store()[cid] = dict(
                    rec, status="done", digest_preview=res_text[:240], error=""
                )
                self._append(f"[{cid}] {res_text}", "assistant")
            self._redraw(force=True)

        self._dispatch_task(work, on_done)

    # --- git, checkpoints and runs -----------------------------------------
    def _diff(self) -> None:
        if self.idx is None:
            try:
                self.idx = index_mod.Index.load(self.root)
            except Exception:
                self.idx = None
        if self.idx is not None:
            try:
                text = gitinfo.tool_git_diff(self.idx, self.cfg)
                self._append(text, "diff")
                return
            except Exception as exc:
                self._append(f"git diff unavailable: {exc}", "diff")
                return
        st = self._git_state()
        if st.get("branch") or st.get("dirty") or st.get("untracked"):
            self._append(f"branch {st.get('branch') or '?'}", "diff")
            for rel in (st.get("dirty") or []) + (st.get("untracked") or []):
                self._append(f"  {rel}", "diff")
            return
        backups = workspace.list_backups(self.root)
        if backups:
            self._append(f"no git diff; newest snapshot {backups[0].name}",
                         "system")
            for path in sorted(backups[0].rglob("*")):
                if path.is_file():
                    self._append("  " + path.relative_to(
                        backups[0]).as_posix(), "diff")
            return
        self._append("No git changes or backup snapshots to show.", "system")

    def _diff_command(self, arg: str = "") -> None:
        """`/diff` (text), `/diff pane|live` (live pane), `/diff off`."""
        mode = str(arg or "").strip().lower()
        if mode in ("pane", "live"):
            self.diff_pane_open = True
            self.refresh_diff_pane()
            self._append("diff pane on: live working-tree diff on the right "
                         "(needs width >= 100); /diff off closes it", "system")
            return
        if mode == "off":
            self.diff_pane_open = False
            self.diff_pane_scroll = 0
            self._append("diff pane off", "system")
            self._dirty = True
            return
        self._diff()
        self.refresh_diff_pane()

    def _git_diff_text(self) -> str | None:
        """`git diff HEAD` (falling back to the index before the first commit),
        argv-only with no shell and a short timeout. None outside a git repo."""
        exe = shutil.which("git")
        if not exe:
            return None
        env = safety.child_env(self.cfg)
        base = [exe, "-c", "core.quotepath=off", "diff", "--no-color",
                "--no-ext-diff"]
        for argv in (base + ["HEAD", "--"], base + ["--"]):
            try:
                done = subprocess.run(
                    argv, cwd=str(self.root), capture_output=True, timeout=3,
                    env=env, shell=False, stdin=subprocess.DEVNULL, check=False)
            except (OSError, subprocess.SubprocessError):
                return None
            if done.returncode == 0:
                return done.stdout.decode("utf-8", "replace")
        return None

    def _snapshot_diff_lines(self) -> list[str]:
        """Outside git: a unified diff of the working tree against the newest
        Pedacito snapshot."""
        try:
            backups = workspace.list_backups(self.root)
        except OSError:
            backups = []
        if not backups:
            return ["No git repository or snapshot to diff against."]
        base = backups[0]
        out = [f"no git repository; diff against snapshot {base.name}"]
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(base).as_posix()
            old = _diff_file_lines(path)
            current = self.root / rel
            new = _diff_file_lines(current) if current.is_file() else []
            if old != new:
                out.extend(difflib.unified_diff(
                    old, new, f"a/{rel}", f"b/{rel}", lineterm=""))
            if len(out) >= DIFF_PANE_MAX_LINES:
                break
        if len(out) == 1:
            out.append("(no differences from the snapshot)")
        return out[:DIFF_PANE_MAX_LINES]

    def refresh_diff_pane(self) -> None:
        """Re-read the diff for the live pane. A no-op while the pane is closed,
        so ordinary turns never pay for it."""
        if not self.diff_pane_open:
            return
        try:
            text = self._git_diff_text()
            if text is None:
                lines = self._snapshot_diff_lines()
            else:
                lines = text.splitlines() or ["(no uncommitted changes)"]
        except Exception as exc:
            lines = [f"diff pane unavailable: {exc}"]
        self.diff_pane_lines = lines[:DIFF_PANE_MAX_LINES]
        self.diff_pane_stamp = time.monotonic()
        self._dirty = True

    def _how_command(self, arg: str = "") -> None:
        """`/how QUESTION` asks; `/how` toggles the last answer; `/how clear`.

        The overlay is a side channel: nothing is appended to the coding
        transcript, SessionStore or the active prompt prefix.
        """
        text = str(arg or "").strip()
        if text.lower() == "clear":
            self._how_seq += 1
            self.how_open = False
            self.how_busy = False
            self.how_question = ""
            self.how_answer = ""
            self.how_scroll = 0
            self._dirty = True
            return
        if not text:
            if not (self.how_question or self.how_busy):
                self._append("Usage: /how QUESTION  (ephemeral: not saved to "
                             "the transcript); /how reopens; /how clear",
                             "system")
                return
            self.how_open = not self.how_open
            self._dirty = True
            return
        self._start_how(text)

    def _start_how(self, question: str) -> None:
        self._how_seq += 1
        seq = self._how_seq
        self.how_question = question
        self.how_answer = ""
        self.how_busy = True
        self.how_open = True
        self.how_scroll = 0
        self._dirty = True
        if self.headless:
            self._run_how(seq, question)
            return
        threading.Thread(target=self._run_how, args=(seq, question),
                         name="pedacito-tui-how", daemon=True).start()

    def _run_how(self, seq: int, question: str) -> None:
        try:
            result = how_mod.ask_how_ephemeral(question, cfg=self.cfg)
            text = str(result.get("answer") or "")
        except Exception as exc:
            text = f"error: {safety.redact(str(exc))}"
        with self._write_lock:
            if seq != self._how_seq:
                return
            self.how_answer = text
            self.how_busy = False
            self._dirty = True

    def _btw_command(self, arg: str = "") -> None:
        """`/btw QUESTION` asks; `/btw` toggles the last answer; `/btw clear`."""
        text = str(arg or "").strip()
        if text.lower() == "clear":
            self._btw_seq += 1
            self.btw_open = False
            self.btw_unread = False
            self.btw_busy = False
            self.btw_question = ""
            self.btw_answer = ""
            self.btw_scroll = 0
            self._dirty = True
            return
        if not text:
            if not (self.btw_question or self.btw_busy):
                self._append("Usage: /btw QUESTION  (ephemeral: not saved to "
                             "the transcript); /btw reopens; /btw clear",
                             "system")
                return
            self.btw_open = not self.btw_open
            if self.btw_open:
                self.btw_unread = False
            self._dirty = True
            return
        self._start_btw(text)

    def _start_btw(self, question: str) -> None:
        self._btw_seq += 1
        seq = self._btw_seq
        self.btw_question = question
        self.btw_answer = ""
        self.btw_busy = True
        self.btw_open = True
        self.btw_unread = False
        self.btw_scroll = 0
        self._dirty = True
        snapshot = self._btw_snapshot()
        if self.headless:
            self._run_btw(seq, question, snapshot)
            return
        threading.Thread(target=self._run_btw,
                         args=(seq, question, snapshot),
                         name="pedacito-tui-btw", daemon=True).start()

    def _run_btw(self, seq: int, question: str, snapshot: list[dict]) -> None:
        try:
            answer = btw_mod.ask_btw(self.root, self.cfg, question,
                                     transcript_snapshot=snapshot,
                                     client=self.client)
            text = answer.answer if answer.ok else f"error: {answer.error}"
        except Exception as exc:
            text = f"error: {safety.redact(str(exc))}"
        with self._write_lock:
            if seq != self._btw_seq:
                return
            self.btw_answer = text
            self.btw_busy = False
            if not self.btw_open:
                self.btw_unread = True
            self._dirty = True
        if self.headless or self.screen_reader:
            self._emit_btw_block(question, text)

    def _emit_btw_block(self, question: str, answer: str) -> None:
        """A scripted or screen-reader session reads the side answer as its own
        `[BTW]` stdout block. It is never written to the coding transcript."""
        encoding = self._output_encoding()
        rows = sr_rows("BTW", i18n.t("tui.btw.question", lang=self.lang,
                                     text=question), encoding)
        rows += sr_rows("BTW", i18n.t("tui.btw.answer", lang=self.lang,
                                      text=answer), encoding)
        self._write("\n".join(rows) + "\n")

    def _btw_snapshot(self, limit: int = 200) -> list[dict]:
        """A read-only copy of recent transcript turns for a side question."""
        with self._write_lock:
            rows = list(self.transcript[-limit:])
        out: list[dict] = []
        for kind, text in rows:
            body = str(text or "")
            if kind == "user":
                if body.startswith("\u00bb /"):
                    continue
                if body.startswith("\u00bb "):
                    body = body[2:]
                out.append({"role": "user", "content": body})
            elif kind in ("assistant", "answer"):
                out.append({"role": "assistant", "content": body})
        return out

    def _git(self, arg: str = "") -> None:
        """`/git [status|stage PATH|unstage PATH|commit [MSG]|branch NAME]`."""
        text = str(arg or "").strip()
        sub, _, rest = text.partition(" ")
        sub = sub.lower() or "status"
        rest = rest.strip()
        try:
            if sub == "status":
                st = gitops.status_hunks(self.root)
                if not st["dirty"]:
                    self._append(f"git: branch {st['branch'] or '?'} is clean "
                                 "(nothing to commit)", "system")
                else:
                    self._append(f"git: branch {st['branch'] or '?'}", "system")
                    for label in ("staged", "unstaged", "untracked",
                                  "conflicts"):
                        for path in st[label]:
                            self._append(f"  {label:<9} {path}", "diff")
                # WP-9906B: read-only Git depth status (submodules / LFS);
                # shown only when the backend payload carries the fields.
                self._show_git_depth_status(st)
                return
            if sub in ("stage", "add", "unstage", "reset"):
                if not rest:
                    self._append(f"Usage: /git {sub} PATH", "error")
                    return
                if sub in ("stage", "add"):
                    result = gitops.stage_files(self.root, [rest])
                    self._append("git: staged " + ", ".join(result["staged"]),
                                 "system")
                else:
                    result = gitops.unstage_files(self.root, [rest])
                    self._append("git: unstaged "
                                 + ", ".join(result["unstaged"]), "system")
                return
            if sub == "commit":
                findings = gitops.scan_staged_secrets(self.root)
                if findings:
                    self._append("git: refusing to commit; the staged diff "
                                 "contains possible secrets. Run /security to "
                                 "review them.", "error")
                    for finding in findings[:5]:
                        self._append(
                            f"  {finding.kind} {finding.file}:{finding.line} "
                            f"{finding.masked_preview}", "error")
                    return
                # WP-9906B: DCO sign-off and commit-signing flags
                # (--signoff, --sign gpg|ssh) forwarded to gitops.create_commit
                # when the backend supports them.
                words = rest.split()
                flags: list[str] = []
                msg_words: list[str] = []
                for word in words:
                    low = word.lower()
                    if low in ("--signoff", "--sign-off", "-s"):
                        flags.append("signoff")
                    elif low in ("--sign-gpg", "--gpg-sign"):
                        flags.append("gpg")
                    elif low in ("--sign-ssh", "--ssh-sign"):
                        flags.append("ssh")
                    elif low.startswith("--sign="):
                        val = low.split("=", 1)[1]
                        if val in ("gpg", "ssh"):
                            flags.append(val)
                        elif val in ("none", "off"):
                            pass
                    else:
                        msg_words.append(word)
                message = " ".join(msg_words) \
                    or gitops.draft_commit_message(self.root)
                extra: dict = {}
                try:
                    params = inspect.signature(
                        gitops.create_commit).parameters
                except (TypeError, ValueError):
                    params = {}
                if params:
                    if "signoff" in params and "signoff" in flags:
                        extra["signoff"] = True
                    signing = "gpg" if "gpg" in flags else (
                        "ssh" if "ssh" in flags else "")
                    if signing:
                        if "signing" in params:
                            extra["signing"] = signing
                        if "gpg_sign" in params and signing == "gpg":
                            extra["gpg_sign"] = True
                result = gitops.create_commit(self.root, message, **extra)
                sha = str(result.get("commit") or "")[:12]
                self._append(f"git: committed {sha} {result['message']}",
                             "system")
                if "signoff" in flags:
                    self._append("git: Signed-off-by (DCO) trailer added",
                                 "system")
                if ("gpg" in flags or "ssh" in flags) and not result.get(
                        "signed"):
                    self._append("git: note — commit signing was requested; "
                                 "verify the backend applied it (git log "
                                 "--show-signature).", "system")
                self._append("Nothing was pushed; push when ready.",
                             "system")
                return
            if sub == "branch":
                if not rest:
                    self._append("Usage: /git branch NAME", "error")
                    return
                result = gitops.create_branch(self.root, rest)
                self._append("git: created and switched to branch "
                             + result["branch"], "system")
                return
            self._append("Usage: /git [status|stage PATH|unstage PATH|"
                         "commit [MSG] [--signoff] [--sign gpg|ssh]|"
                         "branch NAME]", "error")
        except (gitops.GitOpsError, OSError) as exc:
            self._append(f"git: {exc}", "error")

    def _show_git_depth_status(self, st: dict) -> None:
        """WP-9906B: read-only Git depth status — submodule and Git LFS
        summary lines. Strictly defensive: rows are printed only when the
        backend `status_hunks` payload carries the fields, so a backend
        without the git-depth work simply prints nothing."""
        if not isinstance(st, dict):
            return
        submodules = st.get("submodules")
        if isinstance(submodules, (list, tuple)) and submodules:
            names: list[str] = []
            for entry in list(submodules)[:5]:
                if isinstance(entry, str):
                    names.append(entry)
                elif isinstance(entry, dict):
                    name = str(entry.get("path") or entry.get("name") or "")
                    if name:
                        names.append(name)
            if names:
                self._append(f"  {'submodules':<9} "
                             f"{len(submodules)}: {', '.join(names)}", "system")
        lfs = st.get("lfs")
        if isinstance(lfs, dict):
            installed = lfs.get("available")
            count = lfs.get("files", lfs.get("pointer_count"))
            text = "  lfs       "
            if installed is False:
                text += "not installed"
            else:
                text += "detected"
                if isinstance(count, int) and count:
                    text += f" ({count} pointer(s))"
            self._append(text, "system")
        elif lfs is True:
            self._append("  lfs       detected", "system")

    def _checkpoints(self, arg: str = "") -> None:
        """`/checkpoints` shows the last 10 entries; `/checkpoints N` shows the
        last N; `/checkpoints --all` shows the whole tree."""
        words = str(arg or "").split()
        show_all = any(w.lower() in ("--all", "-a", "all") for w in words)
        limit = _CHECKPOINTS_PAGE
        for word in words:
            if word.lower() in ("--all", "-a", "all"):
                continue
            try:
                limit = max(1, int(word))
            except ValueError:
                pass
        if show_all:
            limit = 0
        try:
            entries = list(checkpoints_mod.list_checkpoints(self.root))
            total = len(entries)
            body = checkpoints_mod.render_list(self.root, limit=limit)
        except OSError as exc:
            self._append(f"checkpoints: {exc}", "error")
            return
        is_real_listing = body.lstrip().startswith(
            ("Checkpoints for", "No checkpoints yet"))
        if is_real_listing and entries:
            window = entries[-limit:] if limit and limit > 0 else entries
            body = self._format_checkpoints_tui(window)
        if total:
            shown = min(total, limit) if limit else total
            if shown < total:
                header = i18n.t("tui.checkpoints.summary", lang=self.lang,
                                shown=shown, total=total)
            else:
                header = i18n.t("tui.checkpoints.summary_all", lang=self.lang,
                                total=total)
            body = header + "\n" + body
        self._append(body, "system")

    def _format_checkpoints_tui(self, entries: list[dict]) -> str:
        """One compact block per checkpoint so IDs, modes, parents and labels
        stay readable at 80 columns instead of a wide tree table."""
        head = ""
        try:
            head = str(checkpoints_mod.head_id(self.root) or "")
        except Exception:
            head = ""
        dot_on = _safe_glyph("\u25cf", "*")
        dot_off = _safe_glyph("\u25cb", "o")
        lines: list[str] = []
        for cp in entries:
            cid = str(cp.get("id") or "?")
            mode = str(cp.get("mode") or "task")
            nfiles = len(cp.get("files_changed") or [])
            depth = max(0, min(int(cp.get("depth") or 0 or 0), 3))
            indent = "  " * depth
            mark = dot_on if cid == head else dot_off
            head_tag = "  <- head" if cid == head else ""
            lines.append(
                f"{indent}{mark} {cid}  [{mode}]  {nfiles} file(s){head_tag}")
            meta: list[str] = []
            try:
                ts = checkpoints_mod._render_timestamp(cp.get("timestamp"))
            except Exception:
                ts = str(cp.get("timestamp") or "")
            if ts:
                meta.append(ts)
            parent = str(cp.get("parent_id") or "")
            if parent:
                meta.append(f"parent {parent}")
            if meta:
                lines.append(f"{indent}  " + " \u00b7 ".join(meta))
            label = str(cp.get("label") or "").strip()
            if label:
                lines.append(f"{indent}  {label}")
        return "\n".join(lines)

    def _export(self, arg: str = "") -> None:
        from .. import export as export_mod, sessions as sessions_mod
        parts = str(arg or "").split()
        fmt = "md"
        if parts and parts[0].lower() in export_mod.FORMATS:
            fmt = parts.pop(0).lower()
        try:
            log = sessions_mod.resolve_ref(self.root, "last")
            if log is None:
                raise export_mod.ExportError("no session log to export yet")
            target = Path(parts[0]) if parts else Path(f"session-{log.stem}.{fmt}")
            _, meta = export_mod.export_session(self.root, "last", fmt=fmt,
                                                out_path=target)
        except (export_mod.ExportError, OSError) as exc:
            self._append(f"export: {exc}", "error")
            return
        red = meta["redactions"]
        self._append(f"exported {meta['session']} -> {meta['path']} "
                     f"({red['redacted']} redacted, {red['masked']} masked)",
                     "system")

    def _checkout(self, arg: str) -> None:
        checkpoint_id = str(arg or "").strip()
        if not checkpoint_id:
            self._append("Usage: /checkout <id> (see /checkpoints); "
                         "/checkout baseline restores the pristine baseline",
                         "error")
            return
        if checkpoint_id.lower() in ("baseline", "pristine", "all"):
            # R13-010: one word for the pristine workspace baseline, so a user
            # does not have to hunt for the baseline checkpoint id.
            try:
                checkpoint_id = checkpoints_mod.baseline_id(self.root) \
                    or checkpoint_id
            except checkpoints_mod.CheckpointError as exc:
                self._append(f"checkout: {exc}", "error")
                return
        try:
            resolved = checkpoints_mod.resolve_id(self.root, checkpoint_id)
            result = checkpoints_mod.restore_checkpoint(self.root, resolved)
        except (checkpoints_mod.CheckpointError, OSError) as exc:
            self._append(f"checkout: {exc}", "error")
            return
        self._append(f"checkout: restored {result['files']} file(s) from "
                     f"{resolved}; head is now {resolved}", "system")
        for rel in result["restored"]:
            self._append(f"  restored {rel}", "system")
        for rel in result["deleted"]:
            self._append(f"  deleted  {rel}", "system")
        if result.get("skipped"):
            self._append(f"  skipped {len(result['skipped'])} unsafe path(s)",
                         "system")
        if result.get("safety_id"):
            self._append(f"  safety snapshot: {result['safety_id']}", "system")
        # F-02: the restored tree must be what the next turn indexes.
        self._refresh_index_after_rewind()

    # --- WP-9903: /visual on-demand visual debugging ------------------------
    @staticmethod
    def _visual_flags(tokens):
        """Split /visual tokens into (positional, flags). Accepts both
        `--flag value` and `--flag=value`."""
        positional, flags = [], {}
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok.startswith("--"):
                key, eq, val = tok[2:].partition("=")
                if not eq and i + 1 < len(tokens) \
                        and not tokens[i + 1].startswith("--"):
                    val = tokens[i + 1]
                    i += 1
                flags.setdefault(key, val)
            else:
                positional.append(tok)
            i += 1
        return positional, flags

    @staticmethod
    def _visual_str(value):
        """Compact, single-line rendering for a JSON-ish field value."""
        if value is None:
            return "-"
        if isinstance(value, (dict, list)):
            try:
                return json.dumps(value)
            except (TypeError, ValueError):
                return str(value)
        return str(value)

    def _visual_command(self, arg: str) -> None:
        """/visual — on-demand visual debugging (WP-9903): element capture
        with a real viewport, redacted outbound preview, explicit-consent
        dispatch and before/after replay. Runs under the existing
        PolicyEngine/browser permissions; without `--consent` nothing is
        ever dispatched."""
        lang = self.lang

        def tr(key, **kw):
            text = i18n.t("tui.visual." + key, lang=lang, **kw)
            if text == "tui.visual." + key:
                text = _TUI_VISUAL_FALLBACKS.get(key, text)
                if kw:
                    try:
                        text = text.format(**kw)
                    except (KeyError, ValueError, IndexError):
                        pass
            return text

        try:
            tokens = shlex.split(str(arg or ""))
        except ValueError:
            tokens = str(arg or "").split()
        sub = tokens[0].lower() if tokens else "help"
        if sub in ("help", "?"):
            self._append(tr("help") + "\n" + tr("usage"), "system")
            return
        if sub == "capture":
            self._visual_capture_command(tokens[1:], tr)
            return
        if sub == "replay":
            self._visual_replay_command(tokens[1:], tr)
            return
        if sub == "preview":
            self._visual_preview_command(tokens[1:], tr)
            return
        if sub == "send":
            self._visual_send_command(tokens[1:], tr)
            return
        self._append(tr("usage"), "error")

    def _visual_capture_command(self, tokens, tr) -> None:
        """/visual capture URL [--selector S] [--viewport WxH] ..."""
        positional, flags = self._visual_flags(tokens)
        url = positional[0] if positional else ""
        selector = flags.get("selector") or None
        viewport_raw = flags.get("viewport") or None
        actions = flags.get("actions") or None
        out_png = flags.get("out") or None
        if not url:
            self._append(tr("usage"), "error")
            return

        def work():
            # Imported lazily: the backend module may land after this slice.
            from .. import visual_debug
            viewport = viewport_raw
            if viewport_raw:
                try:
                    viewport = visual_debug.parse_viewport(viewport_raw)
                except Exception:
                    viewport = viewport_raw
            return visual_debug.capture_visual(
                url, selector=selector, viewport=viewport,
                actions=actions, out_png=out_png)

        def on_done(holder):
            err = holder.get("error")
            if err is not None:
                self._append(tr("capture_failed", err=err), "error")
                self._redraw(force=True)
                return
            res = holder.get("result")
            res, cap = self._visual_capture_of(res)
            if not cap:
                self._append(tr("capture_failed", err=res), "error")
                self._redraw(force=True)
                return
            self._last_visual_capture = res
            el = cap.get("element") or {}
            lines = [tr("captured",
                        url=self._visual_str(cap.get("final_url") or cap.get("url") or url),
                        viewport=self._visual_str(cap.get("viewport") or viewport_raw),
                        selector=self._visual_str(el.get("selector") or selector))]
            box = el.get("bounding_box")
            if box:
                lines.append("  element: " + self._visual_str(box))
            if cap.get("overflow") is not None:
                lines.append("  overflow: " + self._visual_str(cap.get("overflow")))
            console = cap.get("console_errors") or []
            network = cap.get("network_errors") or []
            lines.append(f"  console errors: {len(console)}; "
                         f"network errors: {len(network)}")
            shot = cap.get("screenshot") or {}
            if shot.get("path") or shot.get("sha256"):
                lines.append(f"  screenshot: {shot.get('path') or '-'} "
                             f"sha256={shot.get('sha256') or '-'}")
            notice = cap.get("redaction_notice") or res.get("redaction_notice")
            if notice:
                lines.append("  " + self._visual_str(notice))
            self._append("\n".join(_untrusted_text(ln) for ln in lines),
                         "system")
            self._redraw(force=True)

        self._dispatch_task(work, on_done)

    @staticmethod
    def _visual_capture_of(res):
        """Normalize a capture_visual result: (result, capture_dict)."""
        if not isinstance(res, dict):
            return {}, {}
        cap = res.get("capture")
        if isinstance(cap, dict):
            return res, cap
        if res.get("element") or res.get("screenshot"):
            return res, res
        return res, {}

    def _visual_replay_command(self, tokens, tr) -> None:
        """/visual replay [CAPTURE_JSON] [--viewport WxH] [--selector S] ..."""
        positional, flags = self._visual_flags(tokens)
        src = positional[0] if positional else ""
        viewport_raw = flags.get("viewport") or None
        selector = flags.get("selector") or None
        out_png = flags.get("out") or None
        base = getattr(self, "_last_visual_capture", None)

        def work():
            from .. import visual_debug
            if src:
                with open(src, "r", encoding="utf-8") as fh:
                    payload = json.load(fh)
            else:
                payload = base
            if payload is None:
                return {"_usage": True}
            viewport = viewport_raw
            if viewport_raw:
                try:
                    viewport = visual_debug.parse_viewport(viewport_raw)
                except Exception:
                    viewport = viewport_raw
            return visual_debug.replay_visual_capture(
                payload, viewport=viewport, selector=selector, out_png=out_png)

        def on_done(holder):
            err = holder.get("error")
            if err is not None:
                self._append(tr("replay_failed", err=err), "error")
                self._redraw(force=True)
                return
            res = holder.get("result")
            if not isinstance(res, dict) or res.get("_usage"):
                self._append(tr("usage"), "error")
                self._redraw(force=True)
                return
            self._last_visual_replay = res
            comp = res.get("comparison") if isinstance(res.get("comparison"), dict) else {}
            before = res.get("before") if isinstance(res.get("before"), dict) else {}
            after = res.get("after") if isinstance(res.get("after"), dict) else {}
            vp_after = after.get("viewport") or comp.get("geometry") or viewport_raw
            lines = [tr("replayed", viewport=self._visual_str(
                (vp_after.get("width"), vp_after.get("height"))
                if isinstance(vp_after, dict) and vp_after.get("width") else vp_after))]
            resolved = comp.get("overflow_resolved")
            if resolved is not None:
                lines.append("  overflow_resolved: "
                             + ("yes" if resolved else "no"))
            for name, box in (("before", before), ("after", after)):
                if box.get("overflow") is not None:
                    lines.append(f"  overflow[{name}]: "
                                 + self._visual_str(box.get("overflow")))
            for key in ("geometry", "console", "network"):
                delta = comp.get(key)
                if delta:
                    lines.append(f"  {key} delta: " + self._visual_str(delta))
            for name, box in (("before", before), ("after", after)):
                shot = box.get("screenshot") if isinstance(box, dict) else None
                if isinstance(shot, dict) and (shot.get("path") or shot.get("sha256")):
                    lines.append(f"  screenshot[{name}]: "
                                 f"{shot.get('path') or '-'} "
                                 f"sha256={shot.get('sha256') or '-'}")
            self._append("\n".join(_untrusted_text(ln) for ln in lines),
                         "system")
            self._redraw(force=True)

        self._dispatch_task(work, on_done)

    def _visual_preview_command(self, tokens, tr) -> None:
        """/visual preview [CAPTURE_JSON] [--preview-out path.json]: print the
        redacted outbound payload and one-use token (nothing is sent)."""
        positional, flags = self._visual_flags(tokens)
        src = positional[0] if positional else ""
        out_path = flags.get("preview-out") or flags.get("preview_out") or None
        base = getattr(self, "_last_visual_capture", None)

        def work():
            from .. import visual_debug
            if src:
                with open(src, "r", encoding="utf-8") as fh:
                    payload = json.load(fh)
            else:
                payload = base
            if payload is None:
                return {"_usage": True}
            return visual_debug.preview_visual_outbound(payload, root=self.root)

        def on_done(holder):
            err = holder.get("error")
            if err is not None:
                self._append(tr("replay_failed", err=err), "error")
                self._redraw(force=True)
                return
            res = holder.get("result")
            if not isinstance(res, dict) or res.get("_usage"):
                self._append(tr("usage"), "error")
                self._redraw(force=True)
                return
            prev = res.get("preview") if isinstance(res.get("preview"), dict) else res
            self._last_visual_preview = {
                "token": prev.get("token"),
                "payload_sha256": prev.get("payload_sha256"),
            }
            lines = [tr("preview")]
            body = prev.get("payload")
            if out_path:
                try:
                    with open(out_path, "w", encoding="utf-8") as fh:
                        fh.write(self._visual_str(body)
                                 if not isinstance(body, (dict, list))
                                 else json.dumps(body, indent=2))
                    lines.append(f"  redacted payload -> {out_path}")
                except OSError as exc:
                    lines.append(f"  could not write preview: {exc}")
            elif body is not None:
                text = (json.dumps(body, indent=2)
                        if isinstance(body, (dict, list))
                        else self._visual_str(body))
                if len(text) > 2400:
                    text = text[:2400] + " …"
                lines.append(text)
            lines.append(f"  token: {prev.get('token') or '-'}")
            lines.append(f"  payload_sha256: {prev.get('payload_sha256') or '-'}")
            if prev.get("bytes") is not None:
                lines.append(f"  bytes: {prev.get('bytes')}")
            if prev.get("expires_at"):
                lines.append(f"  expires_at: {prev.get('expires_at')}")
            self._append("\n".join(_untrusted_text(ln) for ln in lines),
                         "system")
            self._redraw(force=True)

        self._dispatch_task(work, on_done)

    def _visual_send_command(self, tokens, tr) -> None:
        """/visual send [TOKEN] --consent: dispatch the previewed payload.
        Without --consent this refuses and sends nothing (zero calls)."""
        positional, flags = self._visual_flags(tokens)
        token = positional[0] if positional else ""
        stored = getattr(self, "_last_visual_preview", None) or {}
        if not token:
            token = stored.get("token") or ""
        consent = ("consent" in flags
                   or str(flags.get("consent", "")).lower()
                   in ("1", "true", "yes", "on"))
        payload_sha = (flags.get("sha") or flags.get("payload-sha256")
                       or stored.get("payload_sha256") or "")
        if not token:
            self._append(tr("usage"), "error")
            return
        if not consent:
            # Explicit decline: zero outbound calls, full stop.
            self._append(tr("declined"), "system")
            self._append(tr("consent_required"), "error")
            return

        def work():
            from .. import visual_debug
            return visual_debug.dispatch_visual_outbound(
                token, consent=True,
                payload_sha256=payload_sha or None)

        def on_done(holder):
            err = holder.get("error")
            if err is not None:
                self._append(tr("capture_failed", err=err), "error")
                self._redraw(force=True)
                return
            self._append(tr("sent", token=token), "receipt")
            self._redraw(force=True)

        self._dispatch_task(work, on_done)

    def _tools_command(self, arg: str) -> None:
        """/tools [TASK]: the same availability view as `pedacito tools`,
        read-only (nothing is run)."""
        from .. import tools as tools_mod
        try:
            rows = tools_mod.inspect_tools(self.cfg, self.idx, arg or "")
        except Exception as exc:
            self._append(f"tools: {exc}", "error")
            return
        lines = [i18n.t("tui.tools.header", lang=self.lang)]
        for row in rows:
            state = (i18n.t("tui.tools.on", lang=self.lang) if row.active
                     else i18n.t("tui.tools.off", lang=self.lang))
            lines.append(f"  {state:<4} {row.name:<16} {row.reason:<19} "
                         f"{row.permission}")
        self._append("\n".join(lines), "system")

    def _undo(self, force: bool = False, selective: bool = False) -> None:
        # Ask can run alongside unrelated editor changes. Its checkpoint
        # proves which writes were accepted; don't restore the entire tree.
        if not selective:
            selective = any(
                cp.get("head") and (cp.get("metadata") or {}).get("route") == "ask"
                for cp in checkpoints_mod.list_checkpoints(self.root))
        if selective:
            result = checkpoints_mod.undo_last_run(self.root, force=force,
                                                   selective=True)
        else:
            result = checkpoints_mod.undo_last_run(self.root, force=force)
        if result.get("ok"):
            self._last_checkpoint = result["undone_to"]
            self._append(f"undo: back to {result['undone_to']} "
                         f"({result['files']} file(s) restored)", "system")
            for rel in result["restored"]:
                self._append(f"  restored {rel}", "system")
            for rel in result["deleted"]:
                self._append(f"  deleted  {rel}", "system")
            for rel in result.get("preserved_external") or ():
                self._append(f"  preserved external {rel}", "system")
            for rel in result.get("external_restored") or ():
                self._append(f"  reverted external {rel}", "system")
            if result.get("external_note"):
                self._append(f"  {result['external_note']}", "system")
            if result.get("safety_id"):
                self._append(f"  safety snapshot: {result['safety_id']}",
                             "system")
            # F-02: the restored tree must be what the next turn indexes.
            self._refresh_index_after_rewind()
            return
        # BUG-019: a git-HEAD move or a workspace clobber refused the workspace
        # undo. Show the reason and hint clearly instead of silently falling
        # through to a legacy restore that would skip the external backup too.
        if result.get("clobber") or result.get("code"):
            self._append(f"undo: {result.get('detail') or 'refused'}", "error")
            hint = result.get("hint")
            if hint:
                self._append(f"  {hint}", "system")
            for rel in result.get("external_restored") or ():
                self._append(f"  reverted external {rel}", "system")
            if result.get("external_note"):
                self._append(f"  {result['external_note']}", "system")
            return
        # Projects that predate the checkpoint tree still have backup
        # snapshots; keep the original one-step undo working there. A pending
        # external backup is reverted in the same step (BUG-019).
        try:
            snapshots = workspace.list_backups(self.root)
        except OSError as exc:
            self._append(f"could not list backups: {exc}", "error")
            return
        if not snapshots:
            # No workspace snapshots either: still revert any pending external
            # backup before giving up.
            ext = checkpoints_mod._undo_pending_external_backup(self.root)
            if ext.get("ok"):
                for rel in ext.get("external_restored") or ():
                    self._append(f"  reverted external {rel}", "system")
                self._append("undo: reverted external file(s); no workspace "
                             "backups to restore.", "system")
                return
            self._append("No checkpoints or backups to restore.", "system")
            return
        snapshot = snapshots[0]
        try:
            files = workspace.restore(self.root, snapshot)
        except OSError as exc:
            self._append(f"undo failed: {exc}", "error")
            return
        self._append(f"undo: restored {len(files)} file(s) from "
                     f"{snapshot.name}", "system")
        for rel in files:
            self._append(f"  restored {rel}", "system")
        # BUG-019: a legacy (checkpoint-less) restore still reverts a pending
        # external backup in the same step.
        ext = checkpoints_mod._undo_pending_external_backup(self.root)
        if ext.get("ok"):
            for rel in ext.get("external_restored") or ():
                self._append(f"  reverted external {rel}", "system")

    # -- SessionStore branching (/tree, /fork, /clone, /rewind) ----------------
    def _tree(self, arg: str = "") -> None:
        """The branching SessionStore tree, synchronized with the markdown
        session records under `.pedacito/sessions/` (listed beneath it)."""
        from .. import session_store, sessions as sessions_mod
        sid = str(arg or "").strip()
        markdown = [p.stem for p in sessions_mod.paths(self.root)]
        lines: list[str] = []
        try:
            with session_store.SessionStore(self.root) as store:
                if sid:
                    record = store.get_session(sid)
                    if record is None:
                        md_path = (sessions_mod.resolve_ref(self.root, sid)
                                   if sid else None)
                        if md_path is None:
                            self._append(f"tree: no session matches {sid!r}",
                                         "error")
                            return
                        lines.append(i18n.t("tui.tree.markdown_only",
                                            lang=self.lang, name=md_path.stem))
                    else:
                        lines.append(store.render_tree(record.session_id,
                                                       ascii_only=True))
                else:
                    latest = self._active_store_session(store)
                    if latest is not None:
                        lines.append(store.render_tree(latest.session_id,
                                                       ascii_only=True))
        except Exception as exc:
            self._append(f"tree: {exc}", "error")
            return
        if markdown:
            lines.append(i18n.t("tui.tree.markdown_header", lang=self.lang,
                                count=len(markdown)))
            lines += [f"  {name}" for name in markdown[:_TREE_MARKDOWN_LIMIT]]
            if len(markdown) > _TREE_MARKDOWN_LIMIT:
                lines.append(i18n.t("tui.tree.markdown_more", lang=self.lang,
                                    count=len(markdown) - _TREE_MARKDOWN_LIMIT))
        if not lines:
            self._append("tree: no sessions recorded yet.", "system")
            return
        self._append("\n".join(lines), "system")

    def _fork(self, arg: str, *, checkpoint_id: str = "") -> bool:
        from .. import session_store
        parts = str(arg or "").split()
        if not parts:
            self._append("Usage: /fork <branch> [turn_id]", "error")
            return False
        branch = parts[0]
        turn_id = parts[1] if len(parts) > 1 else ""
        create_wt = bool(getattr(self.cfg, "session_worktree_per_branch", False))
        try:
            with session_store.SessionStore(self.root) as store:
                latest = self._active_store_session(store)
                if latest is None:
                    self._append("fork: no sessions recorded yet.", "system")
                    return False
                rec = store.fork_branch(
                    latest.session_id, branch, from_turn_id=turn_id or None,
                    create_worktree=create_wt, checkpoint_id=checkpoint_id)
                # DF-013: a fork without an explicit switch left the next turn
                # on the old branch, so the forked lineage was unreachable.
                store.switch_branch(latest.session_id, rec.branch_name)
                forked_sid = latest.session_id
                forked_title = latest.title or ""
        except Exception as exc:
            self._append(f"fork: {exc}", "error")
            return False
        self._active_session_id = forked_sid
        self._store_sid = forked_sid
        self._store_title = forked_title
        self._store_branch = rec.branch_name
        entry = self._session_ui_state.setdefault(forked_sid, {})
        entry["title"] = forked_title or forked_sid
        entry["store_sid"] = forked_sid
        entry["store_title"] = forked_title
        entry["store_branch"] = rec.branch_name
        if turn_id or checkpoint_id:
            self._load_session_into_transcript(forked_sid, branch_name=rec.branch_name)
        else:
            ctx = self._attach_conversation_context(
                session_id=forked_sid,
                branch_name=rec.branch_name,
            )
            prompt_block = str(getattr(ctx, "prompt_block", "") or "").strip()
            if prompt_block:
                self.resume_context = prompt_block
                self._resume_ctx_from_store = True
        self._append(f"forked and switched to branch {rec.branch_name} "
                     f"(head {rec.head_turn_id or 'none'})", "system")
        return True

    def _branch(self, arg: str) -> None:
        """`/branch [NAME]` (alias `/switch NAME`): list or switch branches."""
        from .. import session_store
        name = str(arg or "").strip()
        switched_sid = ""
        switched_title = ""
        rec = None
        try:
            with session_store.SessionStore(self.root) as store:
                latest = self._active_store_session(store)
                if latest is None:
                    self._append("branch: no sessions recorded yet.", "system")
                    return
                if not name:
                    branches = store.list_branches(latest.session_id)
                    if not branches:
                        self._append("branch: no branches recorded yet.",
                                     "system")
                        return
                    lines = [f"Branches for session {latest.session_id}:"]
                    for item in branches:
                        marker = "*" if item.branch_name == latest.active_branch \
                            else " "
                        parent = (f" (forked from {item.fork_turn_id})"
                                  if item.fork_turn_id else "")
                        lines.append(
                            f" {marker} {item.branch_name}{parent} "
                            f"(head {item.head_turn_id or 'none'})")
                    self._append("\n".join(lines), "system")
                    return
                rec = store.switch_branch(latest.session_id, name)
                switched_sid = latest.session_id
                switched_title = latest.title or ""
        except Exception as exc:
            self._append(f"branch: {exc}", "error")
            return
        if switched_sid and rec is not None:
            self._active_session_id = switched_sid
            self._store_sid = switched_sid
            self._store_title = switched_title
            self._store_branch = rec.branch_name
            entry = self._session_ui_state.setdefault(switched_sid, {})
            entry["title"] = switched_title or switched_sid
            entry["store_sid"] = switched_sid
            entry["store_title"] = switched_title
            entry["store_branch"] = rec.branch_name
            self._load_session_into_transcript(switched_sid, branch_name=rec.branch_name)
            self._append(f"switched to branch {rec.branch_name} "
                         f"(head {rec.head_turn_id or 'none'})", "system")

    def _clone(self, arg: str) -> None:
        from .. import session_store
        turn_id = str(arg or "").strip()
        try:
            with session_store.SessionStore(self.root) as store:
                latest = self._active_store_session(store)
                if latest is None:
                    self._append("clone: no sessions recorded yet.", "system")
                    return
                rec = store.clone_session(latest.session_id,
                                          from_turn_id=turn_id or None)
                self._append(f"cloned to {rec.session_id} ({rec.title})", "system")
        except Exception as exc:
            self._append(f"clone: {exc}", "error")

    def _resume(self, arg: str) -> None:
        """`/resume [ID]`: load a stored session's turns into the live
        transcript and continue with bounded LH1 context (F-02 / WP-9107)."""
        from .. import session_store
        sid = str(arg or "").strip()
        try:
            with session_store.SessionStore(self.root, read_only=True) as store:
                if sid:
                    sess = store.get_session(sid)
                else:
                    sess = self._active_store_session(store)
                if sess is None:
                    self._append("resume: no sessions recorded yet.", "system")
                    return
                sid = sess.session_id
        except Exception as exc:
            self._append(f"resume: {exc}", "error")
            return
        self._save_session_ui()
        self._active_session_id = sid
        self._store_sid = sid
        self._store_title = sess.title or ""
        self._store_branch = sess.active_branch or ""
        entry = self._session_ui_state.setdefault(sid, {})
        entry["title"] = sess.title or sid
        entry["store_sid"] = sid
        entry["store_title"] = sess.title or ""
        entry["store_branch"] = self._store_branch
        self._load_session_into_transcript(sid, branch_name=self._store_branch)
        self._append(f"resumed session {sid} ({sess.title or 'untitled'})",
                     "system")
        self._dirty = True

    def _rewind(self, arg: str) -> None:
        from .. import session_store
        turn_id = str(arg or "").strip()
        if not turn_id:
            self._append("Usage: /rewind <turn_id>", "error")
            return
        rewound_sid = ""
        rewound_title = ""
        try:
            with session_store.SessionStore(self.root) as store:
                latest = self._active_store_session(store)
                if latest is None:
                    self._append("rewind: no sessions recorded yet.", "system")
                    return
                result = store.rewind(latest.session_id, turn_id)
                if not result.ok:
                    self._append(f"rewind: {result.detail}", "error")
                    return
                rewound_sid = latest.session_id
                rewound_title = latest.title or ""
        except Exception as exc:
            self._append(f"rewind: {exc}", "error")
            return
        if rewound_sid:
            self._active_session_id = rewound_sid
            self._store_sid = rewound_sid
            self._store_title = rewound_title
            self._store_branch = str(getattr(result, "branch_name", "") or "")
            # F-02: refresh the transcript and index from the store.
            self._load_session_into_transcript(
                rewound_sid, branch_name=self._store_branch)
            self._refresh_index_after_rewind()
        self._append(
            f"rewound to {result.target_turn_id}: "
            f"{result.files_restored} file(s) restored, "
            f"{result.files_unchanged} unchanged", "system")
        for rel in getattr(result, "restored_files", ()) or ():
            self._append(f"  restored {rel}", "system")
        if getattr(result, "safety_checkpoint_id", ""):
            self._append(
                f"  safety snapshot: {result.safety_checkpoint_id}", "system")

    def _worktree(self, arg: str) -> None:
        """`/worktree [list|diff NAME|merge NAME|cherry-pick NAME|delete NAME|
        prune]` -- inspect and integrate `.pedacito/worktrees` safely.

        Every mutating action delegates to `worktree.py`, so the containment
        checks and the secret pre-flight scan stay in force. `--allow-secrets`
        is accepted only when the user types it explicitly."""
        from .. import worktree

        words = str(arg or "").split()
        action = words[0].lower() if words else "list"
        tokens = words[1:]
        try:
            if action in ("list", "ls", ""):
                entries = worktree.list_paths(self.root)
                if not entries:
                    self._append("No git worktrees.", "system")
                    return
                root_path = Path(self.root).resolve()
                base = root_path / ".pedacito" / "worktrees"
                self._append(f"Worktrees ({len(entries)}):", "system")
                for raw_path, raw_branch in entries:
                    path = Path(raw_path)
                    try:
                        resolved = path.resolve()
                    except OSError:
                        resolved = path
                    if resolved == root_path:
                        label = "(main)"
                    else:
                        try:
                            label = resolved.relative_to(base).as_posix()
                        except ValueError:
                            label = path.name
                    branch = str(raw_branch or "")
                    if branch.startswith("refs/heads/"):
                        branch = branch[len("refs/heads/"):]
                    self._append(f"  {label:<28} {branch or '(detached)'}",
                                 "system")
                return

            if action == "diff":
                if not tokens or tokens[0].startswith("-"):
                    self._append("Usage: /worktree diff <name>", "error")
                    return
                name = tokens[0]
                res = worktree.diff_worktree(self.root, name)
                if not res.get("ok"):
                    self._append(
                        f"worktree diff {name}: "
                        f"{res.get('detail') or 'failed'}", "error")
                    return
                files = list(res.get("files_changed") or [])
                commits = list(res.get("commits") or [])
                lines = [
                    f"worktree {res.get('name')} "
                    f"[{res.get('branch') or 'detached'}] vs "
                    f"{res.get('base_branch') or 'HEAD'}: {len(files)} "
                    f"file(s), {len(commits)} commit(s)"
                    + (" (dirty)" if res.get("dirty") else "")
                ]
                lines.extend(f"  {rel}" for rel in files[:200])
                if len(files) > 200:
                    lines.append(f"  ... (+{len(files) - 200} more file(s))")
                if res.get("truncated"):
                    lines.append("  (diff truncated)")
                self._append("\n".join(lines), "system")
                if res.get("diff"):
                    self._append(str(res["diff"]), "system")
                return

            names = [tok for tok in tokens if not tok.startswith("-")]
            flags = {tok.lower() for tok in tokens if tok.startswith("-")}

            if action in ("merge", "cherry-pick"):
                flags_ok = {"--delete-after", "--allow-secrets"}
                if (len(names) != 1 or flags - flags_ok):
                    self._append(
                        f"Usage: /worktree {action} <name> [--delete-after] "
                        "[--allow-secrets]", "error")
                    return
                res = worktree.merge_worktree(
                    self.root, names[0], strategy=action,
                    delete_after="--delete-after" in flags,
                    allow_secrets="--allow-secrets" in flags)
                if res.ok:
                    message = (
                        f"{res.strategy} {res.worktree_name}: applied "
                        f"{res.commits_applied} commit(s) into "
                        f"{res.target_branch}")
                    if res.deleted_worktree:
                        message += ("\nworktree and branch deleted "
                                    "(--delete-after)")
                    self._append(message, "receipt")
                else:
                    message = (f"worktree {res.strategy} "
                               f"{res.worktree_name}: {res.detail}")
                    if res.conflict_files:
                        message += ("\nconflicts: "
                                    + ", ".join(res.conflict_files))
                    self._append(message, "error")
                return

            if action == "delete":
                if len(names) != 1 or flags - {"--force"}:
                    self._append("Usage: /worktree delete <name> [--force]",
                                 "error")
                    return
                ok, detail = worktree.delete_worktree_safe(
                    self.root, names[0], force="--force" in flags)
                self._append(detail, "receipt" if ok else "error")
                return

            if action == "prune":
                if names or flags - {"--dry-run", "--force"}:
                    self._append(
                        "Usage: /worktree prune [--dry-run] [--force]",
                        "error")
                    return
                res = worktree.prune_orphaned_worktrees(
                    self.root, dry_run="--dry-run" in flags,
                    force="--force" in flags)
                prefix = ("prune-worktrees (dry run)" if res.dry_run
                          else "prune-worktrees")
                lines = [
                    f"{prefix}: removed {len(res.removed)} worktree(s), "
                    f"skipped {len(res.skipped_active)} active, "
                    f"{len(res.skipped_dirty)} dirty, "
                    f"{len(res.skipped_unsafe)} unsafe"
                ]
                if res.removed:
                    verb = "would remove" if res.dry_run else "removed"
                    lines.append(f"  {verb}: " + ", ".join(res.removed))
                if res.skipped_active:
                    lines.append("  active: " + ", ".join(res.skipped_active))
                if res.skipped_dirty:
                    lines.append("  dirty: " + ", ".join(res.skipped_dirty))
                if res.skipped_unsafe:
                    lines.append("  unsafe: " + ", ".join(res.skipped_unsafe))
                self._append("\n".join(lines), "receipt")
                return

            self._append(
                "Usage: /worktree [list|diff NAME|merge NAME [--delete-after]|"
                "cherry-pick NAME [--delete-after]|delete NAME [--force]|"
                "prune [--dry-run] [--force]]", "error")
        except Exception as exc:
            self._append(f"worktree: {exc}", "error")

    def _run_command(self, arg: str) -> None:
        cmd = str(arg or "").strip() or None
        if cmd is None:
            targets = runner_mod.detect_runnable_targets(self.root)
            if not targets["commands"]:
                self._append("No runnable entrypoint detected. Use "
                             "/run <command> to run one explicitly.", "system")
                return
            cmd = targets["commands"][0]
        shown = (cmd if isinstance(cmd, str)
                 else str((cmd or {}).get("command") or ""))
        self._append(f"\u00bb /run {shown}".rstrip(), "user")

        def work():
            return runner_mod.run_project_command(self.root, cmd)

        def on_done(holder):
            error = holder.get("error")
            if error is not None:
                text = f"{type(error).__name__}: {error}"
                self.last_traceback = text
                self.last_run_failure = {
                    "ok": False, "command": shown, "exit_code": None,
                    "stdout": "", "stderr": text, "traceback_summary": "",
                }
                self._append(f"run failed: {text}", "error")
                return
            result = holder.get("result") or {}
            # WP-9906 5s async: the runner auto-promoted this foreground
            # command to a managed background task. Surface the job handle
            # and the live-tail controls instead of a final exit report.
            job = _backgrounded_job(result)
            if job is not None:
                self._backgrounded_run_notice(shown, job)
                return
            for line in str(result.get("stdout") or "").splitlines():
                self._append(line, "system")
            for line in str(result.get("stderr") or "").splitlines():
                self._append(line, "error")
            tb = str(result.get("traceback_summary") or "").strip()
            if tb and tb not in str(result.get("stderr") or ""):
                for line in tb.splitlines():
                    self._append(line, "error")
            if result.get("ok"):
                self.last_run_failure = None
                self.last_traceback = ""
                self._append(
                    f"run: ok (exit 0, {result.get('duration_ms', 0)} ms)"
                    f" \u00b7 {result.get('command', '')}", "system")
                return
            self.last_run_failure = dict(result)
            self.last_traceback = (
                str(result.get("traceback_summary") or "").strip()
                or str(result.get("stderr") or "").strip())
            self._append(
                f"run: FAILED exit {result.get('exit_code')} "
                f"\u00b7 {result.get('command', '')} \u2014 type /fix to send the "
                "failure into a repair task", "error")

        self._dispatch_task(work, on_done)

    def _backgrounded_run_notice(self, command: str, job: dict) -> None:
        """Transcript notice for a command the runner auto-backgrounded
        (WP-9906 5s async). Points at the existing `/procs` live-tail and
        cancel controls so the user keeps steering without blocking."""
        name = str(job.get("name") or job.get("job_id") or "")
        threshold = float(job.get("threshold_ms") or 0.0)
        after = (f" after {threshold / 1000:.1f}s" if threshold > 0 else "")
        self._append(
            f"run: auto-backgrounded{after} (job {name or 'unnamed'})"
            f" \u00b7 {command}", "system")
        self._append(
            "live tail: /procs follow " + name
            + " (or /procs logs " + name + ") \u00b7 cancel: /procs stop "
            + name, "receipt")
        tail = str(job.get("tail") or "").strip()
        if tail:
            for line in tail.splitlines()[-20:]:
                self._append(line, "system")
        self._dirty = True
        self._redraw(force=True)

    def _fix_last_crash(self) -> None:
        failure = self.last_run_failure
        if not failure:
            self._append("No failed /run to fix. Run something first.",
                         "system")
            return
        prompt = runner_mod.crash_prompt(failure)
        self._append("Sending the last crash into a repair task\u2026",
                     "system")
        self.run_task(prompt)

    # --- update and reset --------------------------------------------------
    def _copy_command(self, arg: str = "") -> None:
        """`/copy [code]`: copy the last assistant reply (or its last fenced
        code block) to the clipboard via OS clipboard commands (wl-copy /
        xclip / xsel / pbcopy / clip), falling back to OSC 52 on a real
        interactive TTY (F-07 / WP-9107)."""
        text = ""
        for kind, body in reversed(self.transcript):
            if kind in ("assistant", "answer"):
                text = body
                break
        if not text:
            self._append("copy: no assistant reply to copy yet.", "system")
            return
        if arg.strip().lower() in ("code", "block", "--code"):
            block = _last_fenced_code_block(text)
            text = block if block is not None else text.strip()
        try:
            ok, where = self._copy_to_clipboard(text)
        except Exception as exc:
            self._append(f"copy: {exc}", "error")
            return
        if ok:
            self._append(f"copied {len(text)} chars to the clipboard ({where}).",
                         "receipt")
        else:
            self._append("copy: no clipboard mechanism available on this "
                         "terminal (tried OS clipboard commands and OSC 52).",
                         "error")

    def _copy_to_clipboard(self, text: str) -> tuple[bool, str]:
        """Try native OS clipboard commands first, falling back to OSC 52 only
        on a real interactive TTY. Returns ``(ok, mechanism)``. Never raises."""
        if os.name == "nt":
            ok, where = self._run_clipboard(["clip"], text, "clip")
            if ok:
                return True, where
        elif sys.platform == "darwin":
            ok, where = self._run_clipboard(["pbcopy"], text, "pbcopy")
            if ok:
                return True, where
        else:
            for argv in (
                ["wl-copy"],
                ["xclip", "-selection", "clipboard"],
                ["xclip"],
                ["xsel", "--clipboard", "--input"],
            ):
                ok, where = self._run_clipboard(argv, text, argv[0])
                if ok:
                    return True, where
        if (self.interactive
                and _tui_common._isatty(getattr(self, "stdout", None))):
            import base64
            payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
            try:
                self._write(f"\x1b]52;c;{payload}\x1b\\")
                return True, "OSC 52"
            except Exception:
                pass
        return False, ""

    @staticmethod
    def _run_clipboard(argv: list, text: str, name: str) -> tuple[bool, str]:
        import subprocess
        try:
            proc = subprocess.run(argv, input=text.encode("utf-8"),
                                  capture_output=True, timeout=3.0)
            return proc.returncode == 0, name
        except (OSError, subprocess.SubprocessError):
            return False, name

    def _auth_command(self, arg: str = "") -> None:
        """`/auth [list|delete ID]`: manage named credential slots through the
        OS keyring, never printing a secret (F-04 / WP-9012)."""
        from .. import secrets_store
        parts = str(arg or "").split()
        action = parts[0].lower() if parts else "list"
        credentials = dict(getattr(self.cfg, "credentials", None) or {})
        try:
            rows = secrets_store.list_named_credentials(credentials)
        except Exception as exc:
            self._append(f"auth: {exc}", "error")
            return
        if action in ("list", "ls", ""):
            if not rows:
                self._append("auth: no named credential slots configured.",
                             "system")
                return
            lines = ["Named credentials (secrets never shown):"]
            for row in rows:
                kind = row.get("kind", "missing")
                marker = {"keyring": "keyring", "env": "env",
                          "missing_env": "env-unset", "missing": "unset"}.get(
                              kind, kind)
                provider = row.get("provider") or ""
                label = row.get("label") or ""
                env = row.get("env") or ""
                detail = f" [{env}]" if env else ""
                lines.append(f"  {row['id']:<16} {marker:<10}"
                             f" {provider:<12} {label}{detail}".rstrip())
            self._append("\n".join(lines), "system")
            return
        if action in ("delete", "remove", "rm"):
            if len(parts) < 2:
                self._append("Usage: /auth delete ID", "error")
                return
            cred_id = parts[1]
            if cred_id not in credentials:
                self._append(f"auth: no credential named '{cred_id}'.", "error")
                return
            try:
                secrets_store.delete_named_credential(cred_id)
            except Exception as exc:
                self._append(f"auth: {exc}", "error")
                return
            self._append(f"auth: deleted credential slot '{cred_id}'.", "system")
            return
        self._append("Usage: /auth [list|delete ID]", "error")

    def _ignore_command(self, arg: str = "") -> None:
        """`/ignore [list|add PATTERN|remove PATTERN|include PATH]`: manage
        `.pedacitoignore` (via `select.update_pedacitoignore`), then reindex
        (`index_scope_tree`) (F-10 / WP-9013)."""
        parts = str(arg or "").split()
        action = parts[0].lower() if parts else "list"
        rest = parts[1:]
        try:
            if action in ("list", "ls", ""):
                tree = select_mod.index_scope_tree(self.root, max_depth=3)
                self._append("\n".join(self._scope_report_lines(tree)), "system")
                return
            if action in ("add", "remove", "rm", "include"):
                if not rest:
                    self._append(f"Usage: /ignore {action} <pattern>", "error")
                    return
                target = " ".join(rest).strip()
                if action == "add":
                    result = select_mod.update_pedacitoignore(
                        self.root, add_ignores=(target,))
                elif action in ("remove", "rm"):
                    result = select_mod.update_pedacitoignore(
                        self.root, remove_ignores=(target,))
                else:
                    result = select_mod.update_pedacitoignore(
                        self.root, include_paths=(target,))
                changed = result.get("changed")
                self._append(
                    f"ignore {action}: {target} "
                    + ("(no change)" if not changed else "updated") + ".",
                    "system")
                # Reindex so the change takes effect immediately.
                try:
                    self.idx = index_mod.build(
                        [str(self.root)], self.cfg, client=None,
                        root=self.root, summarise=False, verbose=False)
                    if self.agent is not None:
                        self.agent.index = self.idx
                except Exception:
                    pass
                return
        except (OSError, ValueError) as exc:
            self._append(f"ignore: {exc}", "error")
            return
        self._append("Usage: /ignore [list|add PATTERN|remove PATTERN|"
                     "include PATH]", "error")

    def _scope_report_lines(self, data: dict) -> list[str]:
        """`/ignore list` output mirroring `pdc index scope list` (B-39).

        Reports the current `.pedacitoignore` rules, the accurate
        included/total file counts and token estimate, then the bounded folder
        tree. Never passes a Python list through to `_append` (the old bug
        printed `['  (root) (0 file(s))']`).
        """
        if not isinstance(data, dict):
            return ["Index scope: (unavailable)"]
        root = str(data.get("root") or self.root)
        totals = data.get("totals") or {}
        rules = ((data.get("rules") or {}).get(".pedacitoignore") or [])
        rule_lines = [str(ln).strip() for ln in rules
                      if str(ln).strip() and not str(ln).strip().startswith("#")]
        lines = [f"Index scope for {root}"]
        if rule_lines:
            lines.append(".pedacitoignore rules:")
            lines.extend(f"  {rule}" for rule in rule_lines)
        else:
            lines.append("(no .pedacitoignore rules -- built-in defaults "
                         "apply: .git, .github, .gitlab, .venv, venv, "
                         "node_modules, __pycache__, dist, build, .pedacito, ...)")
        tree = data.get("tree")
        depth = data.get("max_depth", 3)
        try:
            included = int(totals.get("included_files") or 0)
            files = int(totals.get("files") or 0)
            tokens = int(totals.get("tokens") or 0)
        except (TypeError, ValueError):
            included = files = tokens = 0
        if not isinstance(tree, dict):
            lines.append(f"Folder tree (depth {depth}; {included}/{files} "
                         f"file(s) indexable, ~{tokens:,} tokens):")
            return lines
        lines.append(f"Folder tree (depth {depth}; {included}/{files} "
                     f"file(s) indexable, ~{tokens:,} tokens):")
        lines.extend(self._scope_tree_lines(tree, totals=totals))
        lines.append("Legend: [ ] included, [x] ignored. "
                     "Manage with `/ignore add|remove|include PATTERN`.")
        return lines

    def _scope_tree_lines(self, node: dict, depth: int = 0, *,
                          totals: dict | None = None) -> list[str]:
        lines = []
        if not isinstance(node, dict):
            return lines
        name = str(node.get("path") or ".") or "."
        ignored = bool(node.get("ignored"))
        mark = "x" if ignored else " "
        try:
            files = int(node.get("files") or 0)
            included = int(node.get("included_files") or 0)
            tokens = int(node.get("tokens") or 0)
        except (TypeError, ValueError):
            files = included = tokens = 0
        if depth == 0 and isinstance(totals, dict):
            # The root node's counts are authoritative; fall back to totals
            # only when a tree node was trimmed.
            included = int(totals.get("included_files") or included)
            files = int(totals.get("files") or files)
            tokens = int(totals.get("tokens") or tokens)
        reason = str(node.get("reason") or "included")
        reason_flag = "" if reason == "included" else f"  [{reason}]"
        lines.append(f"  {'  ' * depth}[{mark}] {name}/  "
                     f"({included}/{files} files, ~{tokens:,} tok){reason_flag}")
        for child in (node.get("children") or [])[:40]:
            lines.extend(self._scope_tree_lines(child, depth + 1))
        if node.get("truncated"):
            lines.append(f"  {'  ' * depth}... "
                         "(deeper folders counted, not shown)")
        return lines

    def _bell_command(self, arg: str = "") -> None:
        """`/bell [on|off]`: toggle the terminal attention bell (F-12)."""
        raw = str(arg or "").strip().lower()
        cur = bool(getattr(self, "_bell", True))
        if raw in ("", "toggle"):
            nxt = not cur
        elif raw in ("on", "true", "yes", "1"):
            nxt = True
        elif raw in ("off", "false", "no", "0"):
            nxt = False
        else:
            self._append("Usage: /bell [on|off]", "error")
            return
        self._bell = nxt
        try:
            self.cfg.bell_enabled = nxt
        except Exception:
            pass
        self._append(f"Bell: {'ON' if nxt else 'OFF'}", "system")

    def _ring_bell(self) -> None:
        if bool(getattr(self, "_bell", True)) and self.interactive:
            try:
                self._write("\a")
            except Exception:
                pass

    def _update(self, arg: str) -> None:
        """`/update [run]`: installed vs latest PyPI release, the detected
        install method, and the matching upgrade. `run` skips the y/N
        confirmation; editable installs get git instructions, no command."""
        run_now = arg.strip().lower() in ("run", "--run", "-y")
        info = update_mod.check_for_update(self.cfg, manual=True)
        if info["detail"] == "disabled":
            self._append("Update checks are disabled (check_for_updates = "
                         "false). No network call was made.\n"
                         + info["instructions"], "system")
            return
        if not info["ok"]:
            self._append("Could not reach PyPI (offline?). Nothing was "
                         "changed.\nManual upgrade: " + info["instructions"],
                         "system")
            return
        lines = [f"Installed: {info['current']}    Latest: {info['latest']}",
                 f"Install method: {info['method']}"]
        if not info["update_available"]:
            self._append("\n".join(lines + ["You are up to date."]), "system")
            return
        lines.append(info["instructions"])
        self._append("\n".join(lines), "system")
        if info["command"] is None:
            return                      # editable/source: instructions only
        if not run_now and not self._confirm(
                f"Upgrade to {info['latest']} now? (y/N):"):
            self._append("upgrade cancelled", "system")
            return
        self._append("Running: " + " ".join(info["command"]), "system")

        def work():
            out: list[str] = []
            # WP-9107: run the upgrade on the cancellable worker thread with a
            # hard wall-clock timeout, so Esc/Ctrl+C stops it and a silent pip
            # can never freeze the UI.
            code = update_mod.run_upgrade(
                info["command"], on_line=out.append, timeout=1800.0,
                cancel=getattr(self, "_cancel_event", None))
            tail = "\n".join(out[-40:])
            prefix = tail + "\n" if tail else ""
            if code == 0:
                self._append(prefix + f"Upgrade finished (exit 0). Restart "
                             f"Pedacito to run {info['latest']}.", "system")
            else:
                self._append(prefix + f"Upgrade failed (exit {code}).\n"
                             f"Manual upgrade: {info['instructions']}", "error")
        self._run_heavy(work)

    def _note_update(self, info: dict) -> None:
        """The startup check's daemon-thread result: remember it, and drop
        one quiet line into the transcript when a newer release exists."""
        self.update_info = info
        if info.get("update_available"):
            self._append(f"Pedacito v{info['latest']} is available (you have "
                         f"{info['current']}). Run /update to upgrade.",
                         "system")

    def _confirm(self, question: str) -> bool:
        cue = personas_mod.persona_label(
            self.cfg, "permission_cue", "", lang=self.lang)
        if cue:
            if re.search(r"[\(\[]y/N[\)\]]", question):
                question = re.sub(
                    r"\s*[\(\[]y/N[\)\]]\s*:?\s*$",
                    f" {cue} [y/N]:",
                    question,
                )
            elif cue not in question:
                question = question.rstrip(" :") + f" \u2014 {cue} [y/N]:"
        self._set_banner(question)
        self._append(question, "activity")
        self._redraw(force=True)
        answer = self._read_answer_line()
        self.input_buf = ""
        self.cursor_pos = 0
        self._set_banner("")
        text = (answer or "").strip().lower()
        return text in ("y", "yes")

    def _reset(self) -> None:
        if not self._confirm("Reset .pedacito state (memory and config kept)? "
                             "(y/N):"):
            self._append("reset cancelled", "system")
            return
        try:
            result = workspace.reset(self.root, keep_memory=True,
                                     keep_config=True)
        except OSError as exc:
            self._append(f"reset failed: {exc}", "error")
            return
        self.transcript = []
        self.activity = []
        self.modified = []
        self.scroll_to_bottom()
        self.sidebar_scroll_offset = 0
        self._scroll_seen_total = 0
        self._scroll_seen_width = 0
        self.idx = None
        self.agent = None
        self._append(f"reset: removed {result['files']} file(s), kept "
                     f"{', '.join(result['kept']) or '(nothing)'}", "system")
        self._dirty = True
