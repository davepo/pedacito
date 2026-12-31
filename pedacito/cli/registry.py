"""Explicit command -> handler registration (WP-8203b).

Pure data, stdlib only: importing this module never pulls in a heavy
optional dependency. Each entry names the module that defines a command's
handler and the handler's function name; ``dispatch`` resolves the name at
call time through the synced runtime namespace (``_load_runtime`` /
``_sync_runtime_overrides``), so monkeypatch overrides applied to
``pedacito.cli`` keep working exactly as they did with the old inline
dispatch tables.

Commands whose implementation is the shared warm-engine block inside
``dispatch._main`` (they share the loaded config, client, index, agent and
the ``run``/``save_checkpoint`` closures) are registered with the ``INLINE``
sentinel instead of a function name. ``how``/``eval``/``gui`` name their
handler in the top-level ``pedacito`` module that dispatch imports lazily.
"""

from __future__ import annotations

__all__ = ["COMMAND_HANDLERS", "EARLY_COMMANDS", "GUARDED_EARLY_COMMANDS",
           "LIGHT_COMMANDS", "MODELS_ACTION_HANDLERS", "INLINE"]

#: Sentinel: the command is implemented by the shared engine block in
#: ``dispatch._main`` rather than a standalone handler function.
INLINE = None

# command -> (defining module, handler function name or INLINE)
COMMAND_HANDLERS = {
    # --- early dispatch: no config, model or index needed -----------------
    # WP-9619: read-only usage reports are dispatched by the dedicated early
    # branch in dispatch._dispatch_main (never loads config, model or index).
    "usage": ("cmd_state", "_cmd_usage"),
    "recover": ("cmd_state", "_cmd_recover"),
    "import": ("cmd_import", "_cmd_import"),
    "daemon": ("cmd_ops", "_cmd_daemon"),
    "instance": ("cmd_ops", "_cmd_instance"),
    "agents": ("cmd_ops", "_cmd_agents"),
    "sessions": ("cmd_ops", "_cmd_sessions"),
    "worktree": ("cmd_ops", "_cmd_worktree"),
    "inbox": ("cmd_inbox", "_cmd_inbox"),
    "supervision": ("cmd_inbox", "_cmd_supervision"),
    "compare": ("cmd_inbox", "_cmd_compare"),
    "attempt-compare": ("cmd_inbox", "_cmd_compare"),
    "update": ("cmd_tools", "_cmd_update"),
    "deps": ("cmd_tools", "_cmd_deps"),
    "dataset": ("cmd_models", "_cmd_dataset"),
    "train": ("cmd_models", "_cmd_train"),
    "distill": ("cmd_models", "_cmd_distill"),
    "bundle": ("cmd_tools", "_cmd_bundle"),
    "setup": ("cmd_tools", "_cmd_setup"),
    "project": ("cmd_ops", "_cmd_project"),
    "security": ("cmd_ops", "_cmd_security"),
    "init": ("cmd_tools", "_cmd_init"),
    "profile": ("cmd_models", "_cmd_profile"),
    "trajectories": ("cmd_state", "_cmd_trajectories"),
    # early, but a ConfigError must surface as exit 2 (R2-05)
    "workflow": ("cmd_ops", "_cmd_workflow"),
    "workspace": ("cmd_ops", "_cmd_workspace"),
    "diagnose": ("cmd_tools", "_cmd_diagnose"),
    "diag": ("cmd_tools", "_cmd_diagnose"),  # argparse alias of diagnose
    "profiles": ("cmd_models", "_cmd_profiles"),  # called with _light_config
    # `models` sub-dispatches on args.action; show is the default.
    "models": ("cmd_models", "_cmd_models_show"),
    # `doctor` is remapped onto the config surface before dispatch.
    "doctor": ("cmd_tools", "_cmd_config"),
    # `package` is normalized to `pkg` before argparse sees it.
    "package": ("cmd_tools", "_cmd_pkg"),
    # --- light commands: handler(args), ConfigError -> exit 2 -------------
    "prune": ("cmd_state", "_cmd_prune"),
    "reset": ("cmd_state", "_cmd_reset"),
    "memory": ("cmd_tools", "_cmd_memory"),
    "trust": ("cmd_tools", "_cmd_trust"),
    "pkg": ("cmd_tools", "_cmd_pkg"),
    "extensions": ("cmd_extensions", "_cmd_extensions"),
    "create-skill": ("cmd_tools", "_cmd_create_skill"),
    "tests": ("cmd_tools", "_cmd_tests"),
    "webcheck": ("cmd_tools", "_cmd_webcheck"),
    "domcheck": ("cmd_tools", "_cmd_domcheck"),
    "visual": ("cmd_tools", "_cmd_visual"),
    "skills": ("cmd_tools", "_cmd_skills"),
    "evidence": ("cmd_tools", "_cmd_evidence"),
    "recipes": ("cmd_rules", "_cmd_recipes"),
    "rules": ("cmd_rules", "_cmd_rules"),
    "plan": ("cmd_run", "_cmd_plan"),
    "autopsy": ("cmd_tools", "_cmd_autopsy"),
    "debug-report": ("cmd_tools", "_cmd_debug_report"),
    "tools": ("cmd_tools", "_cmd_tools"),
    "prompt": ("cmd_tools", "_cmd_prompt"),
    "codemod": ("cmd_tools", "_cmd_codemod"),
    "redteam": ("cmd_tools", "_cmd_redteam"),
    "evolve": ("cmd_tools", "_cmd_evolve"),
    "artifacts": ("cmd_tools", "_cmd_artifacts"),
    "rename": ("cmd_tools", "_cmd_rename"),
    "undo": ("cmd_state", "_cmd_undo"),
    "checkpoints": ("cmd_state", "_cmd_checkpoints"),
    "checkout": ("cmd_state", "_cmd_checkout"),
    "tree": ("cmd_state", "_cmd_tree"),
    "export": ("cmd_state", "_cmd_export"),
    "context": ("cmd_state", "_cmd_context"),
    "history": ("cmd_state", "_cmd_history"),
    # WP-9621 workstream B: owner-only session cutover chain controls.
    "cutover": ("cmd_state", "_cmd_cutover"),
    "parsers": ("cmd_tools", "_cmd_parsers"),
    "serve": ("cmd_ops", "_cmd_serve"),
    "procs": ("cmd_ops", "_cmd_procs"),
    "lsp": ("cmd_tools", "_cmd_lsp"),
    "connect": ("cmd_ops", "_cmd_connect"),
    "remote": ("cmd_ops", "_cmd_remote"),
    "mcp": ("cmd_tools", "_cmd_mcp"),
    "ide": ("cmd_tools", "_cmd_ide"),
    "image": ("cmd_models", "_cmd_image"),
    "commit": ("cmd_ops", "_cmd_commit"),
    "schedule": ("cmd_ops", "_cmd_schedule"),
    "campaign": ("cmd_campaign", "_cmd_campaign"),
    "watch": ("cmd_ops", "_cmd_watch"),
    "pr": ("cmd_ops", "_cmd_pr"),
    "issue": ("cmd_issue", "_cmd_issue"),
    "review": ("cmd_ops", "_cmd_review"),
    "fix-ci": ("cmd_ops", "_cmd_fix_ci"),
    "tune": ("cmd_models", "_cmd_tune"),
    "scorecard": ("cmd_models", "_cmd_scorecard"),
    "audit": ("cmd_ops", "_cmd_audit"),
    # --- engine commands with a named handler -----------------------------
    "config": ("cmd_tools", "_cmd_config"),
    "calibrate": ("cmd_models", "_cmd_calibrate"),
    "explain": ("cmd_run", "_cmd_explain"),
    "bench": ("cmd_tools", "_cmd_bench"),
    "recipe": ("cmd_run", "_cmd_recipe"),
    "rpc": ("cmd_tools", "_cmd_rpc"),
    "acp": ("cmd_tools", "cmd_acp"),
    "auto": ("cmd_run", "_cmd_auto"),
    "goal": ("cmd_run", "_cmd_goal"),
    # lazily imported top-level modules (dispatch keeps the local import)
    "how": ("how", "run_cli"),
    "eval": ("evalrun", "run_cli"),
    "gui": ("gui", "run"),
    # --- shared warm-engine inline implementations -------------------------
    "ask": ("dispatch", INLINE),
    "chat": ("dispatch", INLINE),
    "tui": ("dispatch", INLINE),
    "map": ("dispatch", INLINE),
    "files": ("dispatch", INLINE),
    "cost": ("dispatch", INLINE),
    "restore": ("dispatch", INLINE),
    "new": ("dispatch", INLINE),
    "index": ("dispatch", INLINE),
}

# Early plain dispatch order (before any config load). The command sets are
# disjoint, so this only documents the historical sequence.
EARLY_COMMANDS = (
    "recover", "import", "daemon", "instance", "sessions", "agents", "worktree",
    "update", "deps", "dataset", "train", "distill", "bundle", "setup",
    "project", "security", "init", "profile", "trajectories",
)

# Early dispatch wrapped in ConfigError -> exit 2.
GUARDED_EARLY_COMMANDS = ("workflow", "workspace", "diagnose", "diag")

# The historical `light` table: handler(args), ConfigError -> exit 2.
# `workflow` also appears here but is caught by the guarded early branch.
LIGHT_COMMANDS = frozenset({
    "prune", "reset", "memory", "trust", "pkg", "extensions", "create-skill", "tests",
    "webcheck", "domcheck", "visual", "skills", "evidence", "recipes", "rules",
    "plan", "autopsy", "debug-report",
    "tools", "prompt", "codemod", "workflow", "redteam", "artifacts",
    "rename", "undo", "checkpoints", "checkout", "tree", "export",
    "context", "history", "parsers", "serve", "procs", "lsp", "connect",
    "remote",
    "mcp", "ide", "image", "commit", "schedule", "watch", "pr", "issue", "review",
    "fix-ci", "tune", "scorecard", "audit", "campaign", "evolve",
    "inbox", "supervision", "compare", "attempt-compare",
})

# `models ACTION` sub-dispatch (list is normalized to show; unknown actions
# fall through to show, exactly as the old if-chain did).
MODELS_ACTION_HANDLERS = {
    "scan": "_cmd_models_scan",
    "refresh": "_cmd_models_refresh",
    "pull": "_cmd_models_pull",
    "serve": "_cmd_models_serve",
    "pack": "_cmd_models_pack",
    "show": "_cmd_models_show",
    "recommend": "_cmd_models_recommend",
    "update-catalog": "_cmd_models_update_catalog",
}
