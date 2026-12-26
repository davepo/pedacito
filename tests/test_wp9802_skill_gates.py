"""WP-9802 slice 3C: skill gates and resource/model-tiered skill availability.

Proves the full declarative gating contract across the whole library:

* Profile band comparison (local-4b-8k / local-9b-16k -> Tier 1,
  mid-35b-64k -> Tier 2, frontier-128k -> Tier 3) with gating on vs off:
  Tier 2/3 skills evaluate state="gated" with the exact deterministic
  reason and contribute ZERO prompt tokens to catalog() and
  select_skills(); Tier 1 setups auto-inject the compact variant of every
  Tier-1 skill that defines one; a bare Config() stays backwards
  compatible (everything active, full bodies).
* Declarative frontmatter (min_tier / min_context_tokens / min_vram_gb /
  min_tool_accuracy / min_edit_fidelity, compact_body and the in-body
  ``<!-- compact -->`` marker): required/observed/state/variant/reason/
  overridden fields, VRAM/tool-accuracy/edit-fidelity gating and compact
  extraction; a skill without threshold fields never gates.
* Override isolation: session-only overrides (dict and object session
  states, plus the in-memory ``cfg._session_skill_overrides`` mirror that
  catalog/select/load/render_selected/tool_skill honour) enable a gated
  skill for that session only, and persisted ``[profiles.<name>]
  skill_overrides = [...]`` edits touch strictly the target profile
  (siblings, comments and other keys survive; clearing removes the key),
  through the real argparse CLI (``skills list --json`` / ``skills
  override --enable|--clear``).  Row-level ``session_overridden`` /
  ``profile_overridden`` badges agree with the gate decision.
* The GUI ``GET /api/skills`` + ``POST /api/skills/override`` (session
  true and false, including the profile-scoped toggle) with per-profile
  isolation.
* The TUI ``/skills``, the ``/habilidades`` alias,
  ``/skills override NAME [clear]`` session-only behaviour and
  ``/skills show`` / ``/skill`` honouring the session mirror.
* 7-locale parity: identical key sets, the 34 WP-9802 ``gui.skills.*`` /
  ``tui.skills.*`` keys (22 gui + 12 tui, incl. the seven profile-toggle
  keys) present and non-empty in all seven catalogs, and dialogs.js
  referencing only existing keys with fallbacks.

Regression coverage for the two slice 3C cross-review defects (both
fixed; the tests below pin the fixed contract):

1. ``test_tui_skills_override_clear_restores_the_gated_default``
   (defect D1: TUI clear used to leave the session override stuck).
2. ``test_gui_profile_override_rejects_unknown_profile_without_state_cfg``
   (defect D2: GUI session=false override used to create a ghost profile
   table for an unknown profile).
"""
# `gui` below is test_gui's server fixture: pytest hands it to each test as a
# parameter, which ruff otherwise reads as a redefinition.
# ruff: noqa: F811
from __future__ import annotations

import io
import json
import re
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import cli, skills  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito.command_aliases import resolve_tui_command  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.prompt_inspect import estimate_tokens  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402
from pedacito.gui import core  # noqa: E402
from test_gui import gui  # noqa: F401  (the shared server fixture)

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
STATIC = ROOT / "pedacito" / "gui" / "static"
UI_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

# Bundled skills and the exact WP-9802 bands they sit in (BUILTIN_SKILL_META).
TIER1_COMPACT_SKILLS = ("add-a-test", "fix-a-failing-test",
                        "surgical-symbol-edit", "find-dead-code",
                        "safe-git-commit")
TIER2_SKILLS = ("refactor-safely", "review-my-diff",
                "safe-multi-file-rename", "fastapi-rest-endpoint",
                "sqlite-sql-migrations", "i18n-localization-catalog")
TIER3_SKILLS = ("async-concurrency-safety", "security-ssrf-xss-hardening")
TIER2_REASON = "requires >=32K ctx / Tier 2"
TIER3_REASON = "requires >=64K ctx / Tier 3"
ASYNC_CUSTOM_REASON = ("requires Tier 3: cross-subsystem concurrency "
                       "reasoning across tasks, locks and subprocesses")
SECURITY_CUSTOM_REASON = ("requires Tier 3: deep cross-subsystem security "
                          "audit over untrusted input boundaries")

# Two sibling local profiles, one comment and one global key that an
# override write must preserve untouched.
PROFILES_TOML = """# WP-9802 parity fixture: two sibling local profiles.
language = "en"

[profiles.local-4b-8k]
# small local model
model = "local-4b"
context_tokens = 8192

[profiles.mid-35b-64k]
model = "mid-35b"
context_tokens = 65536
"""


# ------------------------------------------------------------------ helpers

def cfg_for(profile: str, **overrides) -> Config:
    """A Config whose active profile name carries the WP-9802 tier hints."""
    cfg = Config()
    cfg.active_profile = profile
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def rows_by_name(rows) -> dict:
    return {r["name"]: r for r in rows}


def transcript_text(session) -> str:
    return "\n".join(line for _kind, line in session.transcript)


def _catalog(code: str) -> dict:
    data = json.loads((LOCALES / f"{code}.json").read_bytes().decode("utf-8"))
    assert isinstance(data, dict), code
    return data


def _run(argv, capsys):
    code = cli.main(argv)
    cap = capsys.readouterr()
    return code, cap.out, cap.err


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolated user config AND state dirs (same contract as the other
    skills CLI tests): nothing here ever reads the real ~/.config."""
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "home" / "config.toml")
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


@pytest.fixture
def profiles_home(home):
    """The isolated user config pre-filled with the two sibling profiles."""
    cfg_path = home / "config.toml"
    cfg_path.write_text(PROFILES_TOML, encoding="utf-8")
    return cfg_path


@pytest.fixture
def proj(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    return root


# ============================================ 1. profile bands and gating ==

def test_profile_bands_resolve_the_documented_tiers():
    """The four public profile names resolve to the roadmap bands, and the
    observed snapshot is deterministic and JSON-safe."""
    expected = {
        "local-4b-8k": ("tier1", 1, 8192, 4.0),
        "local-9b-16k": ("tier1", 1, 16384, 9.0),
        "mid-35b-64k": ("tier2", 2, 65536, 35.0),
        "frontier-128k": ("tier3", 3, 131072, 0),
    }
    for profile, (tier, level, ctx, params) in expected.items():
        obs = skills._observed_gate_resources(cfg_for(profile))
        assert obs["tier"] == tier, profile
        assert obs["tier_level"] == level, profile
        assert obs["context_tokens"] == ctx, profile
        assert obs["params_b"] == params, profile
        assert obs["hosted"] is False, profile
        assert obs["profile"] == profile, profile
        json.dumps(obs)                       # JSON-safe for CLI/GUI


def test_tier1_gates_tier2_and_tier3_with_zero_prompt_tokens(proj):
    """Tier 1 (4B/8K and 9B/16K): Tier 2/3 skills are gated with the exact
    reason and contribute ZERO tokens to catalog() and select_skills()."""
    for profile in ("local-4b-8k", "local-9b-16k"):
        cfg = cfg_for(profile)
        rows = rows_by_name(skills.list_skills(proj, cfg))
        for name in TIER2_SKILLS:
            row = rows[name]
            assert row["state"] == "gated", (profile, name)
            assert row["variant"] is None, (profile, name)
            assert row["reason"] == TIER2_REASON, (profile, name)
            assert row["active"] is False, (profile, name)
            assert row["tokens"] == 0, (profile, name)
            assert row["overridden"] is False, (profile, name)
            assert row["required"] == {"min_tier": "tier2",
                                       "min_context_tokens": 32768}, name
        for name in TIER3_SKILLS:
            row = rows[name]
            assert row["state"] == "gated", (profile, name)
            assert row["tokens"] == 0, (profile, name)
            assert row["active"] is False, (profile, name)
        # The bundled custom gate_reason surfaces only when Tier is the sole
        # failing constraint; on Tier 1 the context threshold fails too, so
        # the generic deterministic reason wins here (the custom reason is
        # asserted on the Tier-2 profile below).
        assert rows["async-concurrency-safety"]["reason"] == TIER3_REASON

        # catalog(): gated names absent entirely, active Tier-1 names present.
        cat = skills.catalog(proj, cfg, limit=10000)
        for name in (*TIER2_SKILLS, *TIER3_SKILLS):
            assert f"- {name}:" not in cat, (profile, name)
        for name in TIER1_COMPACT_SKILLS:
            assert f"- {name}:" in cat, (profile, name)
        # Total rendered catalog chars exclude every gated row: the output is
        # exactly the header plus the five active one-line rows.
        lines = cat.splitlines()
        assert len(lines) == 1 + len(TIER1_COMPACT_SKILLS), profile
        assert len(cat) == sum(len(line) for line in lines) + len(lines) - 1

        # select_skills(): a task that only matches a gated skill returns
        # nothing; the rendered body budget never includes gated text.
        assert skills.select_skills(
            proj, "fix a race condition in the worker", cfg) == []
        assert skills.select_skills(
            proj, "harden the SSRF boundary and audit XSS", cfg) == []
        picked = skills.select_skills(
            proj, "add a test and commit the changes", cfg)
        assert picked, profile
        assert sum(len(r["body"]) for r in picked) <= skills.MAX_SELECTED_CHARS
        for row in picked:
            assert row["state"] != "gated", (profile, row["name"])
            assert row["name"] not in (*TIER2_SKILLS, *TIER3_SKILLS)
        # render_selected() goes through select_skills: no gated body leaks.
        block = skills.render_selected(proj, "fix a race condition", cfg)
        assert "async-concurrency-safety" not in block


def test_tier1_injects_the_compact_variant_automatically(proj):
    """Tier 1 constrained setups inject the compact body of every Tier-1
    skill that defines one; the full body is never injected."""
    cfg = cfg_for("local-4b-8k")
    rows = rows_by_name(skills.list_skills(proj, cfg))
    for name in TIER1_COMPACT_SKILLS:
        row = rows[name]
        assert row["state"] == "compact", name
        assert row["variant"] == "compact", name
        assert row["active"] is True and row["tokens"] > 0, name
        assert row["compact_available"] is True, name
        # The row's token count is exactly the compact rendering, and the
        # compact rendering is strictly smaller than the full one.
        compact = row["compact_body"]
        full = row["body"]
        assert compact and compact not in full or full not in compact
        expected_tokens = estimate_tokens(
            f"## {name}\n{row['description']}\n" + compact.strip())
        assert row["tokens"] == expected_tokens, name
        assert row["tokens"] < estimate_tokens(
            f"## {name}\n{row['description']}\n" + full.strip()), name

    # select_skills injects compact text and not the full text.
    picked = {r["name"]: r for r in skills.select_skills(
        proj, "add a test and commit the changes", cfg)}
    assert "add-a-test" in picked and "safe-git-commit" in picked
    add = picked["add-a-test"]
    assert add["state"] == "compact" and add["variant"] == "compact"
    assert "happy-path" in add["body"]              # compact-only phrase
    assert "callees" not in add["body"]             # full-only phrase
    assert "`context` the target function" not in add["body"]

    # load() returns the compact variant on Tier 1 ...
    text, info = skills.load(proj, cfg, "add-a-test")
    assert text.startswith("SKILL add-a-test (bundled):")
    assert "happy-path" in text and "callees" not in text
    assert info["state"] == "compact" and info["variant"] == "compact"

    # ... while an explicit session override forces the FULL variant.
    text, info = skills.load(proj, cfg, "add-a-test",
                             session_overrides={"add-a-test": True})
    assert "callees" in text and "happy-path" not in text
    assert info["state"] == "active" and info["variant"] == "full"
    assert info["overridden"] is True


def test_tier2_profile_activates_tier2_and_gates_tier3(proj):
    """mid-35b-64k (35B/64K): Tier 1+2 skills active, Tier 3 gated with the
    bundled custom gate_reason (64K satisfies the context threshold)."""
    cfg = cfg_for("mid-35b-64k")
    rows = rows_by_name(skills.list_skills(proj, cfg))
    for name in (*TIER1_COMPACT_SKILLS, *TIER2_SKILLS):
        assert rows[name]["state"] == "active", name
        assert rows[name]["variant"] == "full", name
        assert rows[name]["tokens"] > 0, name
    for name in TIER3_SKILLS:
        row = rows[name]
        assert row["state"] == "gated", name
        assert row["tokens"] == 0 and row["active"] is False, name
    assert rows["async-concurrency-safety"]["reason"] == ASYNC_CUSTOM_REASON
    assert rows["security-ssrf-xss-hardening"]["reason"] == \
        SECURITY_CUSTOM_REASON
    # Compact variants are a Tier-1 behaviour only: Tier 2 stays full.
    assert rows["add-a-test"]["state"] == "active"

    cat = skills.catalog(proj, cfg, limit=10000)
    for name in TIER3_SKILLS:
        assert f"- {name}:" not in cat, name
    for name in (*TIER1_COMPACT_SKILLS, *TIER2_SKILLS):
        assert f"- {name}:" in cat, name
    assert skills.select_skills(
        proj, "fix a race condition in the worker", cfg) == []
    picked = skills.select_skills(
        proj, "rename a function across files", cfg)
    assert [r["name"] for r in picked] == ["safe-multi-file-rename"]
    assert picked[0]["state"] == "active" and "callees" not in picked[0]["body"]


def test_frontier_profile_activates_every_tier(proj):
    """frontier-128k (Tier 3): every bundled skill is active with full
    bodies; nothing is compacted or gated."""
    cfg = cfg_for("frontier-128k")
    rows = rows_by_name(skills.list_skills(proj, cfg))
    for name, row in rows.items():
        assert row["state"] == "active", name
        assert row["variant"] == "full", name
        assert row["tokens"] > 0, name
    cat = skills.catalog(proj, cfg, limit=10000)
    for name in skills.BUNDLED:
        assert f"- {name}:" in cat, name
    picked = skills.select_skills(
        proj, "fix a race condition in the worker", cfg)
    assert [r["name"] for r in picked] == ["async-concurrency-safety"]
    assert picked[0]["state"] == "active"


def test_bare_config_stays_backwards_compatible_unconstrained(proj):
    """A bare Config() (no profile, no hardware, placeholder model) keeps the
    historical behaviour: everything active, full bodies, no compaction."""
    cfg = Config()
    obs = skills._observed_gate_resources(cfg)
    assert obs["tier"] == "tier3" and obs["tier_level"] == 3
    assert obs["context_tokens"] >= 131072
    rows = rows_by_name(skills.list_skills(proj, cfg))
    assert len(rows) == len(skills.BUNDLED) == 19
    for name, row in rows.items():
        assert row["state"] == "active", name
        assert row["variant"] == "full", name
        # Declared gates (if any) are all satisfied by the unconstrained
        # snapshot, so nothing is gated and every body still renders.
        assert row["active"] is True and row["tokens"] > 0, name
    cat = skills.catalog(proj, cfg, limit=10000)
    for name in skills.BUNDLED:
        assert f"- {name}:" in cat, name
    picked = {r["name"]: r for r in skills.select_skills(
        proj, "add a test and commit the changes", cfg)}
    assert picked["add-a-test"]["variant"] == "full"
    assert "callees" in picked["add-a-test"]["body"]   # full body, not compact
    assert skills.select_skills(
        proj, "fix a race condition in the worker", cfg)[0]["name"] == \
        "async-concurrency-safety"
    # load() still injects the full body for every skill.
    text, _info = skills.load(proj, cfg, "async-concurrency-safety")
    assert text.startswith("SKILL async-concurrency-safety (bundled):")


def test_resources_lever_turns_gating_on_for_otherwise_bare_cfg(proj):
    """The `resources` override is the explicit gating-on lever: a bare
    Config plus a Tier-1 resource snapshot gates exactly like local-4b-8k,
    and `compact` flips the variant independently of the tier."""
    bare = Config()
    res = {"params_b": 4, "context_tokens": 8192}
    st = skills.evaluate_skill_gate("refactor-safely", bare, resources=res)
    assert st.state == "gated" and st.reason == TIER2_REASON
    assert st.observed["tier"] == "tier1"
    cat = skills.catalog(proj, bare, limit=10000, resources=res)
    assert "- refactor-safely:" not in cat
    assert "- add-a-test:" in cat
    assert skills.select_skills(
        proj, "rename a function across files", bare, resources=res) == []
    rows = rows_by_name(skills.list_skills(proj, bare, resources=res))
    assert rows["refactor-safely"]["tokens"] == 0
    assert rows["add-a-test"]["state"] == "compact"

    # compact=False disables compaction even on Tier 1; compact=True forces
    # it on any tier.
    st = skills.evaluate_skill_gate("add-a-test", bare,
                                    resources={"compact": False})
    assert st.state == "active" and st.variant == "full"
    st = skills.evaluate_skill_gate("add-a-test", bare,
                                    resources={"compact": True})
    assert st.state == "compact" and st.variant == "compact"
    st = skills.evaluate_skill_gate("async-concurrency-safety", bare,
                                    resources={"tier": "tier1"})
    assert st.state == "gated" and st.reason == TIER3_REASON


# ============================== 2. declarative frontmatter parsing =========

def _write_skill(root: Path, name: str, front: str, body: str) -> Path:
    folder = root / ".pedacito" / "skills"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.md"
    path.write_text(f"---\n{front}---\n\n{body}", encoding="utf-8")
    return path


def test_custom_skill_frontmatter_fields_and_gate_reason(proj):
    """Every declarative threshold round-trips through the scanner into the
    gate row, and evaluate_skill_gate reports required/observed/state/
    variant/reason/overridden exactly."""
    _write_skill(proj, "deep-audit",
                 "name: deep-audit\n"
                 "description: Deep cross-subsystem audit\n"
                 "triggers: audit, hardening\n"
                 "min_tier: tier3\n"
                 "min_context_tokens: 65536\n"
                 "min_vram_gb: 24\n"
                 "min_tool_accuracy: 0.9\n"
                 "min_edit_fidelity: 85%\n"
                 "gate_reason: needs a frontier-class audit pass\n"
                 "compact_body: 1. outline\n2. grep\n3. report\n",
                 "Full audit body step one.\nFull audit body step two.\n")
    rows = rows_by_name(skills.list_skills(proj, Config()))
    row = rows["deep-audit"]
    assert row["min_tier"] == "tier3"
    assert row["min_context_tokens"] == 65536
    assert row["min_vram_gb"] == 24
    assert row["min_tool_accuracy"] == 0.9
    assert row["min_edit_fidelity"] == 0.85       # "85%" normalises to 0.85
    assert row["gate_reason"] == "needs a frontier-class audit pass"
    assert row["compact_available"] is True
    assert row["required"] == {"min_tier": "tier3",
                               "min_context_tokens": 65536,
                               "min_vram_gb": 24,
                               "min_tool_accuracy": 0.9,
                               "min_edit_fidelity": 0.85}
    # Unmeasured VRAM/tool/edit capability gates the skill even when the
    # tier band alone would pass (bare cfg is Tier 3 / 128K).
    assert row["state"] == "gated" and row["tokens"] == 0
    assert row["reason"] == ("requires >=24GB VRAM / tool accuracy >=0.90 /"
                             " edit fidelity >=0.85")
    assert row["observed"]["vram_gb"] == 0
    assert row["observed"]["tool_accuracy"] == 0.0

    # A Tier-1 profile with enough VRAM/tool/edit observed clears the gates.
    cfg = cfg_for("local-4b-8k")
    st = skills.evaluate_skill_gate(
        {"name": "deep-audit", **skills._scan(proj, cfg)["deep-audit"]}, cfg,
        resources={"vram_gb": 32, "tool_accuracy": 0.95,
                   "edit_fidelity": 0.9})
    assert st.state == "gated"          # min_tier tier3 still fails on tier1
    assert "Tier 3" in st.reason
    st = skills.evaluate_skill_gate(
        {"name": "deep-audit", **skills._scan(proj, cfg)["deep-audit"]}, cfg,
        resources={"tier": "tier3", "context_tokens": 131072,
                   "vram_gb": 32, "tool_accuracy": 0.95,
                   "edit_fidelity": 0.9})
    assert st.state == "active" and st.variant == "full"
    assert st.overridden is False and st.reason == ""

    # vram-only gate: satisfied by observed VRAM, missing otherwise.
    _write_skill(proj, "vram-hungry",
                 "name: vram-hungry\ndescription: Needs a big GPU\n"
                 "triggers: vram\nmin_tier: tier1\nmin_context_tokens: 4096\n"
                 "min_vram_gb: 12\n",
                 "1. allocate\n2. run\n")
    cfg_t1 = cfg_for("local-4b-8k")
    st = skills.evaluate_skill_gate(
        {"name": "vram-hungry",
         **skills._scan(proj, cfg_t1)["vram-hungry"]}, cfg_t1)
    assert st.state == "gated" and st.reason == "requires >=12GB VRAM"
    st = skills.evaluate_skill_gate(
        {"name": "vram-hungry",
         **skills._scan(proj, cfg_t1)["vram-hungry"]}, cfg_t1,
        resources={"vram_gb": 12})
    assert st.state == "active"         # tier1+4096 ctx already satisfied


def test_save_skill_writes_gate_kwargs_and_multiline_compact(proj):
    """save_skill persists the WP-9802 kwargs (parsing "32K"/"80%" forms)
    and appends a multi-line compact_body as a <!-- compact --> block."""
    path = skills.save_skill(
        proj, name="saved-gated", description="Saved with gates",
        triggers=["saved"], body="1. full step",
        min_tier="tier2", min_context_tokens="32K", min_vram_gb=12,
        min_tool_accuracy=0.8, min_edit_fidelity="80%",
        compact_body="1. compact one\n2. compact two",
        gate_reason="needs tier 2")
    text = path.read_text(encoding="utf-8")
    assert "min_tier: tier2" in text
    assert "min_context_tokens: 32768" in text     # "32K" parsed
    assert "min_vram_gb: 12" in text
    assert "min_tool_accuracy: 0.8" in text
    assert "min_edit_fidelity: 0.8" in text        # "80%" parsed
    assert "<!-- compact -->" in text              # multi-line -> marker form
    assert "1. compact one" in text

    cfg = cfg_for("local-4b-8k")
    row = rows_by_name(skills.list_skills(proj, cfg))["saved-gated"]
    assert row["min_context_tokens"] == 32768
    assert row["min_edit_fidelity"] == 0.8
    assert row["compact_body"] == "1. compact one\n2. compact two"
    assert row["body"] == "1. full step"           # marker block stripped
    assert row["state"] == "gated"                 # tier2 fails on tier1
    assert row["tokens"] == 0
    # The Tier-2 profile satisfies tier+context; the declared VRAM/tool/edit
    # floors still gate until those capabilities are observed.
    cfg_t2 = cfg_for("mid-35b-64k")
    st = skills.evaluate_skill_gate(
        {"name": "saved-gated",
         **skills._scan(proj, cfg_t2)["saved-gated"]}, cfg_t2)
    assert st.state == "gated"
    assert st.reason == ("requires >=12GB VRAM / tool accuracy >=0.80 /"
                         " edit fidelity >=0.80")
    st = skills.evaluate_skill_gate(
        {"name": "saved-gated",
         **skills._scan(proj, cfg_t2)["saved-gated"]}, cfg_t2,
        resources={"vram_gb": 16, "tool_accuracy": 0.85,
                   "edit_fidelity": 0.85})
    assert st.state == "active"                    # tier2 profile passes
    with pytest.raises(ValueError):
        skills.save_skill(proj, name="bad-gate", description="d",
                          triggers=[], body="1. x", min_tier="tier9")


def test_compact_marker_extraction_forms(proj):
    """Both compact forms extract: a paired <!-- compact --> block (removed
    from the full body) and an open-ended marker (everything after it)."""
    paired = ("FULL ONE\n\n<!-- compact -->\nCOMPACT A\nCOMPACT B\n"
              "<!-- /compact -->\n\nFULL TWO\n")
    full, compact = skills._extract_compact_variant({}, paired)
    assert full == "FULL ONE\n\nFULL TWO"
    assert compact == "COMPACT A\nCOMPACT B"
    open_only = "LEAD\n<!-- compact -->\nTAIL ONLY\n"
    full, compact = skills._extract_compact_variant({}, open_only)
    assert full == "LEAD" and compact == "TAIL ONLY"
    # A frontmatter compact_body wins over a marker without clobbering it.
    full, compact = skills._extract_compact_variant(
        {"compact_body": "FM COMPACT"}, paired)
    assert compact == "FM COMPACT" and full == "FULL ONE\n\nFULL TWO"

    # The scanner applies the extraction to on-disk skills.
    _write_skill(proj, "marker-skill",
                 "name: marker-skill\n"
                 "description: Inline compact marker\n"
                 "triggers: marker\n",
                 "FULL PART BEFORE MARKER\n\n<!-- compact -->\n"
                 "COMPACT ONE\nCOMPACT TWO\n")
    info = skills._scan(proj, Config())["marker-skill"]
    assert info["body"] == "FULL PART BEFORE MARKER"
    assert info["compact_body"] == "COMPACT ONE\nCOMPACT TWO"
    # Tier 1 injects the compact half; Tier 3 the full half.
    text, _info = skills.load(proj, cfg_for("local-4b-8k"), "marker-skill")
    assert "COMPACT ONE" in text
    assert "FULL PART BEFORE MARKER" not in text
    text, _info = skills.load(proj, cfg_for("frontier-128k"), "marker-skill")
    assert "FULL PART BEFORE MARKER" in text
    assert "COMPACT ONE" not in text


def test_missing_threshold_fields_never_gate(proj):
    """A skill without any WP-9802 threshold is active everywhere, even on
    Tier 1; only genuinely missing data (not zero) leaves required empty."""
    _write_skill(proj, "plain-skill",
                 "name: plain-skill\ndescription: plain\n"
                 "triggers: plain\n", "body\n")
    for profile in ("local-4b-8k", "mid-35b-64k", "frontier-128k"):
        row = rows_by_name(skills.list_skills(proj, cfg_for(profile)))[
            "plain-skill"]
        assert row["state"] == "active", profile
        assert row["required"] == {}, profile
        assert row["tokens"] > 0, profile
    # Legacy-only metadata (tiers/description) never invents a gate.
    _write_skill(proj, "legacy-skill",
                 "name: legacy-skill\ndescription: legacy\n"
                 "triggers: legacy\ntiers: small\n", "body\n")
    row = rows_by_name(skills.list_skills(
        proj, cfg_for("local-4b-8k")))["legacy-skill"]
    assert row["state"] == "active" and row["required"] == {}


# ======================================= 3. override isolation =============

def test_apply_session_override_container_forms():
    """apply_session_override mutates dict/set/list containers in place and
    returns a fresh dict for None."""
    d: dict = {}
    assert skills.apply_session_override(d, "My-Skill", True) is d
    assert d == {"my-skill": True}
    skills.apply_session_override(d, "my-skill", False)
    assert d == {}
    s = {"keep-me"}
    skills.apply_session_override(s, "other", True)
    assert s == {"keep-me", "other"}
    skills.apply_session_override(s, "OTHER", False)
    assert s == {"keep-me"}
    lst = ["Alpha"]
    skills.apply_session_override(lst, "beta", True)
    assert lst == ["Alpha", "beta"]
    skills.apply_session_override(lst, "ALPHA", False)
    assert lst == ["beta"]
    out = skills.apply_session_override(None, "solo", True)
    assert out == {"solo": True}
    assert skills.apply_session_override(None, "solo", False) == {}
    assert skills.apply_session_override({}, "", True) == {}


def test_get_session_skill_overrides_accepts_every_shape():
    """get_session_skill_overrides reads dict/list/set/str containers,
    nested session-state dicts and object states, and never raises."""
    assert skills.get_session_skill_overrides(None) == {}
    assert skills.get_session_skill_overrides({"a-skill": True}) == \
        {"a-skill": True}
    assert skills.get_session_skill_overrides(["a-skill", "b"]) == \
        {"a-skill": True, "b": True}
    assert skills.get_session_skill_overrides("a-skill, b") == \
        {"a-skill": True, "b": True}
    assert skills.get_session_skill_overrides(
        {"skill_overrides": {"nested": True}}) == {"nested": True}
    assert skills.get_session_skill_overrides(
        {"_skill_tier_overrides": ["obj"]}) == {"obj": True}
    sess = SimpleNamespace(skill_overrides={"x": True})
    assert skills.get_session_skill_overrides(sess) == {"x": True}
    sess2 = SimpleNamespace(_skill_tier_overrides={"y": True})
    assert skills.get_session_skill_overrides(sess2) == {"y": True}
    assert skills.get_session_skill_overrides(SimpleNamespace()) == {}


def test_set_session_skill_override_dict_and_object_states(proj, home):
    """set_session_skill_override works on plain dicts, nested session dicts
    and object states; it NEVER writes config.toml or touches profiles."""
    # Plain dict session state.
    state = {}
    skills.set_session_skill_override(state, "async-concurrency-safety", True)
    assert state == {"async-concurrency-safety": True}
    # Nested containers are honoured.
    nested = {"skill_overrides": {"other": True}}
    skills.set_session_skill_override(nested, "refactor-safely", True)
    assert nested["skill_overrides"] == {"other": True,
                                         "refactor-safely": True}
    # Object state without any container gets one created.
    sess = SimpleNamespace()
    out = skills.set_session_skill_override(sess, "add-a-test", True)
    assert out == {"add-a-test": True}
    assert sess.skill_overrides == {"add-a-test": True}
    # Object state with a list container.
    sess2 = SimpleNamespace(_skill_tier_overrides=["keep"])
    skills.set_session_skill_override(sess2, "find-dead-code", True)
    assert sess2._skill_tier_overrides == ["keep", "find-dead-code"]
    # Clearing removes the name from the container.
    skills.set_session_skill_override(sess, "add-a-test", False)
    assert sess.skill_overrides == {}

    # Isolation: two session states, one overridden -- the other stays gated
    # and the user config was never created or modified.
    cfg = cfg_for("local-4b-8k")
    other = SimpleNamespace(skill_overrides={})
    skills.set_session_skill_override(other, "async-concurrency-safety", True)
    st = skills.evaluate_skill_gate(
        "async-concurrency-safety", cfg,
        session_overrides=skills.get_session_skill_overrides(other))
    assert st.state == "active" and st.overridden is True
    st = skills.evaluate_skill_gate(
        "async-concurrency-safety", cfg,
        session_overrides=skills.get_session_skill_overrides(sess))
    assert st.state == "gated"
    st = skills.evaluate_skill_gate("safe-git-commit", cfg,
                                    session_overrides={"safe-git-commit": True})
    assert st.state == "active" and st.overridden is True
    assert st.variant == "full"           # override forces the full variant
    # The session helpers never persisted anything.
    assert not (home / "config.toml").exists()


def test_list_skills_rows_split_session_and_profile_overrides(proj, home):
    """The row-level `session_overridden` / `profile_overridden` badges agree
    exactly with the gate decision: a cfg-attached session override badges
    session-only, a persisted profile override badges profile-only, an
    explicit empty container suppresses the cfg attachment (isolation rule)
    and a sibling cfg with none stays gated with both flags false."""
    cfg = cfg_for("local-4b-8k")
    # 1. cfg-attached in-memory session override: session-only badge.
    cfg._session_skill_overrides = {"async-concurrency-safety": True}
    row = rows_by_name(skills.list_skills(proj, cfg))[
        "async-concurrency-safety"]
    assert row["state"] == "active" and row["overridden"] is True
    assert row["session_overridden"] is True
    assert row["profile_overridden"] is False
    assert row["tokens"] > 0

    # 2. An explicit EMPTY session_overrides container means "this caller's
    #    session has none": it suppresses the stale cfg attachment.
    row = rows_by_name(skills.list_skills(
        proj, cfg, session_overrides={}))["async-concurrency-safety"]
    assert row["state"] == "gated" and row["overridden"] is False
    assert row["session_overridden"] is False
    assert row["profile_overridden"] is False
    assert row["tokens"] == 0

    # 3. A non-empty explicit container merges alongside the cfg attachment.
    rows = rows_by_name(skills.list_skills(
        proj, cfg, session_overrides={"refactor-safely": True}))
    assert rows["async-concurrency-safety"]["session_overridden"] is True
    assert rows["refactor-safely"]["state"] == "active"
    assert rows["refactor-safely"]["session_overridden"] is True

    # 4. A sibling cfg WITHOUT the attachment stays gated, both flags false.
    sibling = cfg_for("local-4b-8k")
    row = rows_by_name(skills.list_skills(proj, sibling))[
        "async-concurrency-safety"]
    assert row["state"] == "gated" and row["overridden"] is False
    assert row["session_overridden"] is False
    assert row["profile_overridden"] is False

    # 5. A persisted profile override badges profile-only (never session).
    cfg_path = home / "config.toml"
    cfg_path.write_text(PROFILES_TOML, encoding="utf-8")
    skills.set_profile_skill_override(
        cfg_path, "local-4b-8k", "async-concurrency-safety", True)
    cfg_a = config_mod.load(root=proj, profile="local-4b-8k",
                            require_hardware=False, warn_budgets=False,
                            upgrade_user_config=False)
    row = rows_by_name(skills.list_skills(proj, cfg_a))[
        "async-concurrency-safety"]
    assert row["state"] == "active" and row["overridden"] is True
    assert row["profile_overridden"] is True
    assert row["session_overridden"] is False
    # Clearing removes the badge and re-gates the skill.
    skills.set_profile_skill_override(
        cfg_path, "local-4b-8k", "async-concurrency-safety", False)
    cfg_a2 = config_mod.load(root=proj, profile="local-4b-8k",
                             require_hardware=False, warn_budgets=False,
                             upgrade_user_config=False)
    row = rows_by_name(skills.list_skills(proj, cfg_a2))[
        "async-concurrency-safety"]
    assert row["state"] == "gated" and row["overridden"] is False
    assert row["session_overridden"] is False
    assert row["profile_overridden"] is False


def test_cfg_attached_session_overrides_reach_prompt_paths_without_leaking(
        proj, home):
    """The in-memory `cfg._session_skill_overrides` mirror makes
    catalog()/select_skills()/load()/render_selected()/tool_skill() honour a
    session override -- and a sibling cfg without the mirror stays fully
    gated on every path (zero-token invariant)."""
    cfg = cfg_for("local-4b-8k")
    cfg._session_skill_overrides = {"async-concurrency-safety": True}
    sibling = cfg_for("local-4b-8k")          # same tier, no mirror
    task = "fix a race condition in the worker"

    # The overridden session sees the gated Tier-3 skill everywhere ...
    assert "- async-concurrency-safety:" in skills.catalog(
        proj, cfg, limit=10000)
    picked = skills.select_skills(proj, task, cfg)
    assert [r["name"] for r in picked] == ["async-concurrency-safety"]
    assert picked[0]["state"] == "active" and picked[0]["overridden"] is True
    text, info = skills.load(proj, cfg, "async-concurrency-safety")
    assert text.startswith("SKILL async-concurrency-safety (bundled):")
    assert info["state"] == "active" and info["overridden"] is True
    block = skills.render_selected(proj, task, cfg)
    assert "## async-concurrency-safety" in block
    idx = SimpleNamespace(root=proj)
    out = skills.tool_skill(idx, cfg, "async-concurrency-safety")
    assert out.startswith("SKILL async-concurrency-safety (bundled):")

    # ... while the sibling cfg leaks nothing on any path.
    assert "- async-concurrency-safety:" not in skills.catalog(
        proj, sibling, limit=10000)
    assert skills.select_skills(proj, task, sibling) == []
    text, info = skills.load(proj, sibling, "async-concurrency-safety")
    assert text.startswith("ERROR: skill 'async-concurrency-safety' is gated")
    assert info["state"] == "gated" and info["overridden"] is False
    assert "async-concurrency-safety" not in skills.render_selected(
        proj, task, sibling)
    out = skills.tool_skill(idx, sibling, "async-concurrency-safety")
    assert out.startswith("ERROR: skill 'async-concurrency-safety' is gated")

    # An explicit empty container suppresses the mirror for that call only;
    # a non-empty explicit set merges with it.
    assert skills.select_skills(proj, task, cfg, session_overrides={}) == []
    both_task = "refactor the worker and fix a race condition"
    only_mirror = [r["name"] for r in
                   skills.select_skills(proj, both_task, cfg)]
    assert only_mirror == ["async-concurrency-safety"]   # race phrase 2.0
    merged = [r["name"] for r in skills.select_skills(
        proj, both_task, cfg, session_overrides={"refactor-safely": True})]
    assert merged == ["async-concurrency-safety", "refactor-safely"]
    # The mirror never persisted: no user config was created.
    assert not (home / "config.toml").exists()


def test_profile_override_persists_only_the_target_profile(tmp_path):
    """set_profile_skill_override writes `[profiles.<A>] skill_overrides`
    into the target profile only: siblings, comments and other keys survive;
    clearing the last override removes the key entirely."""
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(PROFILES_TOML, encoding="utf-8")

    saved = skills.set_profile_skill_override(
        cfg_path, "local-4b-8k", "async-concurrency-safety", True)
    assert saved == cfg_path and cfg_path.is_file()
    text = cfg_path.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    assert data["language"] == "en"                      # global key kept
    assert data["profiles"]["local-4b-8k"]["skill_overrides"] == \
        ["async-concurrency-safety"]
    assert data["profiles"]["local-4b-8k"]["model"] == "local-4b"
    assert "skill_overrides" not in data["profiles"]["mid-35b-64k"]
    assert "# WP-9802 parity fixture" in text            # comments kept
    assert "# small local model" in text

    # Enabling again is idempotent (no duplicate entries).
    skills.set_profile_skill_override(
        cfg_path, "local-4b-8k", "async-concurrency-safety", True)
    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["profiles"]["local-4b-8k"]["skill_overrides"] == \
        ["async-concurrency-safety"]

    # A second override joins the list; clearing one keeps the other.
    skills.set_profile_skill_override(
        cfg_path, "local-4b-8k", "security-ssrf-xss-hardening", True)
    skills.set_profile_skill_override(
        cfg_path, "local-4b-8k", "async-concurrency-safety", False)
    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["profiles"]["local-4b-8k"]["skill_overrides"] == \
        ["security-ssrf-xss-hardening"]
    # Clearing the last one removes the key entirely.
    skills.set_profile_skill_override(
        cfg_path, "local-4b-8k", "security-ssrf-xss-hardening", False)
    text = cfg_path.read_text(encoding="utf-8")
    assert "skill_overrides" not in text
    data = tomllib.loads(text)
    assert data["profiles"]["local-4b-8k"] == {"model": "local-4b",
                                               "context_tokens": 8192}

    # Validation: a profile name and a safe slug are required.
    with pytest.raises(ValueError):
        skills.set_profile_skill_override(cfg_path, "", "x", True)
    with pytest.raises(ValueError):
        skills.set_profile_skill_override(cfg_path, "local-4b-8k",
                                          "Bad Name", True)


def test_profile_overrides_isolate_loaded_profiles(tmp_path, home):
    """Loading profile A activates its overridden skill; loading sibling
    profile B leaves it gated; catalog()/select_skills() isolate with it."""
    cfg_path = home / "config.toml"
    cfg_path.write_text(PROFILES_TOML, encoding="utf-8")
    skills.set_profile_skill_override(
        cfg_path, "local-4b-8k", "async-concurrency-safety", True)

    def load(profile):
        return config_mod.load(root=tmp_path, profile=profile,
                               require_hardware=False, warn_budgets=False,
                               upgrade_user_config=False)

    cfg_a = load("local-4b-8k")
    cfg_b = load("mid-35b-64k")
    assert cfg_a.active_profile == "local-4b-8k"
    assert cfg_a.profiles["local-4b-8k"]["skill_overrides"] == \
        ["async-concurrency-safety"]
    assert "skill_overrides" not in cfg_b.profiles["mid-35b-64k"]

    st_a = skills.evaluate_skill_gate("async-concurrency-safety", cfg_a)
    assert st_a.state == "active" and st_a.overridden is True
    assert st_a.reason == TIER3_REASON       # original gate reason preserved
    st_b = skills.evaluate_skill_gate("async-concurrency-safety", cfg_b)
    assert st_b.state == "gated" and st_b.overridden is False
    assert st_b.reason == ASYNC_CUSTOM_REASON

    # A tier-2 skill override on B does not leak into A: refactor-safely is
    # gated on A (tier1, no override there) and active only for B.
    skills.set_profile_skill_override(
        cfg_path, "mid-35b-64k", "refactor-safely", True)
    cfg_b2 = load("mid-35b-64k")
    rows_b = rows_by_name(skills.list_skills(tmp_path, cfg_b2))
    assert rows_b["refactor-safely"]["overridden"] is True
    rows_a = rows_by_name(skills.list_skills(tmp_path, cfg_a))
    assert rows_a["refactor-safely"]["overridden"] is False
    assert rows_a["refactor-safely"]["state"] == "gated"

    # catalog/select honour the persisted overrides per profile.
    cat_a = skills.catalog(tmp_path, cfg_a, limit=10000)
    assert "- async-concurrency-safety:" in cat_a
    assert "- refactor-safely:" not in cat_a
    cat_b = skills.catalog(tmp_path, cfg_b2, limit=10000)
    assert "- async-concurrency-safety:" not in cat_b
    assert "- refactor-safely:" in cat_b
    picked = skills.select_skills(
        tmp_path, "fix a race condition in the worker", cfg_a)
    assert [r["name"] for r in picked] == ["async-concurrency-safety"]
    assert picked[0]["overridden"] is True and picked[0]["state"] == "active"
    assert skills.select_skills(
        tmp_path, "fix a race condition in the worker", cfg_b) == []


def test_skill_overrides_for_profile_read_paths(home, monkeypatch):
    """skill_overrides_for_profile reads the loaded cfg.profiles first, then
    a direct cfg attribute, then falls back to the raw TOML file."""
    cfg_path = home / "config.toml"
    cfg_path.write_text(PROFILES_TOML, encoding="utf-8")
    skills.set_profile_skill_override(
        cfg_path, "local-4b-8k", "async-concurrency-safety", True)

    # 1. Loaded profile bodies.
    cfg = SimpleNamespace(active_profile="local-4b-8k",
                          profiles={"local-4b-8k": {
                              "skill_overrides": ["x-skill", "a-skill"]}})
    assert skills.skill_overrides_for_profile(cfg, "local-4b-8k") == \
        ["a-skill", "x-skill"]                       # sorted + de-duped
    assert skills.skill_overrides_for_profile(cfg, "mid-35b-64k") == []

    # 2. A direct cfg attribute applies to the active profile ...
    cfg2 = SimpleNamespace(active_profile="local-9b-16k",
                           skill_overrides=["solo-skill"], profiles={})
    assert skills.skill_overrides_for_profile(cfg2) == ["solo-skill"]
    assert skills.skill_overrides_for_profile(cfg2,
                                              "local-9b-16k") == ["solo-skill"]
    # ... but never for a different profile the config file knows nothing
    # about (the raw-file fallback stays empty for it).
    cfg3 = SimpleNamespace(active_profile="mid-35b-64k",
                           skill_overrides=["solo-skill"], profiles={})
    assert skills.skill_overrides_for_profile(cfg3, "frontier-128k") == []

    # 3. Raw TOML fallback (cfg without profile bodies, e.g. hand-rolled).
    cfg4 = SimpleNamespace(active_profile="local-4b-8k", profiles={})
    assert skills.skill_overrides_for_profile(cfg4, "local-4b-8k") == \
        ["async-concurrency-safety"]
    assert skills.skill_overrides_for_profile(cfg4, "mid-35b-64k") == []
    # A path cfg reads the file directly.
    assert skills.skill_overrides_for_profile(cfg_path,
                                              "local-4b-8k") == \
        ["async-concurrency-safety"]
    assert skills.skill_overrides_for_profile(cfg_path, "mid-35b-64k") == []


# ------------------------------------------------------------- CLI surfaces

def test_cli_skills_list_json_and_human_status(proj, profiles_home, capsys):
    """`skills list --json --profile` emits the full gate row; the human
    listing shows Active / Compact variant / Gated (reason)."""
    code, out, err = _run(["skills", "list", str(proj), "--json",
                           "--profile", "local-4b-8k"], capsys)
    assert code == 0, err
    rows = rows_by_name(json.loads(out))
    assert len(rows) == 19
    gated = rows["refactor-safely"]
    assert gated["state"] == "gated" and gated["variant"] is None
    assert gated["reason"] == TIER2_REASON
    assert gated["active"] is False and gated["tokens"] == 0
    assert gated["overridden"] is False
    assert gated["required"] == {"min_tier": "tier2",
                                 "min_context_tokens": 32768}
    assert gated["observed"]["tier"] == "tier1"
    compact = rows["add-a-test"]
    assert compact["state"] == "compact" and compact["variant"] == "compact"
    assert compact["tokens"] > 0
    tier3 = rows["async-concurrency-safety"]
    assert tier3["state"] == "gated" and tier3["tokens"] == 0

    # Human listing: exact status labels, nothing plain-Active on Tier 1.
    code, out, err = _run(["skills", "list", str(proj),
                           "--profile", "local-4b-8k"], capsys)
    assert code == 0
    lines = out.splitlines()
    assert len(lines) == 19
    assert sum("Compact variant" in line for line in lines) == 5
    assert sum("Gated (" in line for line in lines) == 14
    assert f"Gated ({TIER2_REASON})" in out
    assert f"Gated ({TIER3_REASON})" in out
    for name in ("add-a-test", "refactor-safely",
                 "async-concurrency-safety"):
        assert name in out


def test_cli_skills_override_enable_clear_and_isolation(proj, profiles_home,
                                                        capsys):
    """`skills override --enable/--clear --profile` persists inside the
    target profile only; JSON/human listings reflect it; errors exit 2."""
    code, out, err = _run(["skills", "override", "async-concurrency-safety",
                           str(proj), "--enable", "--profile",
                           "local-4b-8k"], capsys)
    assert code == 0, err
    assert "Enabled skill 'async-concurrency-safety' override for profile " \
        "'local-4b-8k'" in out
    data = tomllib.loads(profiles_home.read_text(encoding="utf-8"))
    assert data["profiles"]["local-4b-8k"]["skill_overrides"] == \
        ["async-concurrency-safety"]
    assert "skill_overrides" not in data["profiles"]["mid-35b-64k"]
    assert data["language"] == "en"

    # The overridden skill is active (tokens > 0) for profile A ...
    code, out, err = _run(["skills", "list", str(proj), "--json",
                           "--profile", "local-4b-8k"], capsys)
    rows = rows_by_name(json.loads(out))
    row = rows["async-concurrency-safety"]
    assert row["state"] == "active" and row["overridden"] is True
    assert row["tokens"] > 0 and row["active"] is True
    # The persisted override badges profile-only, never session.
    assert row["profile_overridden"] is True
    assert row["session_overridden"] is False
    # ... and stays gated for sibling profile B.
    code, out, err = _run(["skills", "list", str(proj), "--json",
                           "--profile", "mid-35b-64k"], capsys)
    rows = rows_by_name(json.loads(out))
    assert rows["async-concurrency-safety"]["state"] == "gated"
    assert rows["async-concurrency-safety"]["overridden"] is False
    assert rows["async-concurrency-safety"]["profile_overridden"] is False
    assert rows["async-concurrency-safety"]["session_overridden"] is False

    # Human listing shows the override badge.
    code, out, err = _run(["skills", "list", str(proj),
                           "--profile", "local-4b-8k"], capsys)
    assert "Active (override)" in out

    # Clearing removes the key again.
    code, out, err = _run(["skills", "override", "async-concurrency-safety",
                           str(proj), "--clear", "--profile",
                           "local-4b-8k"], capsys)
    assert code == 0, err
    assert "Cleared skill 'async-concurrency-safety'" in out
    assert "skill_overrides" not in \
        profiles_home.read_text(encoding="utf-8")
    code, out, err = _run(["skills", "list", str(proj), "--json",
                           "--profile", "local-4b-8k"], capsys)
    rows = rows_by_name(json.loads(out))
    assert rows["async-concurrency-safety"]["state"] == "gated"
    assert rows["async-concurrency-safety"]["overridden"] is False
    assert rows["async-concurrency-safety"]["profile_overridden"] is False
    assert rows["async-concurrency-safety"]["session_overridden"] is False

    # Error contract: exactly one flag, a known profile, a known skill.
    code, _out, err = _run(["skills", "override", "async-concurrency-safety",
                            str(proj)], capsys)
    assert code == 2 and "exactly one of --enable or --clear" in err
    code, _out, err = _run(["skills", "override", "async-concurrency-safety",
                            str(proj), "--enable", "--clear", "--profile",
                            "local-4b-8k"], capsys)
    assert code == 2 and "exactly one" in err
    code, _out, err = _run(["skills", "override", "nope-skill", str(proj),
                            "--enable", "--profile", "local-4b-8k"], capsys)
    assert code == 2 and "unknown skill 'nope-skill'" in err
    code, _out, err = _run(["skills", "override", "async-concurrency-safety",
                            str(proj), "--enable", "--profile",
                            "ghost-profile"], capsys)
    assert code == 2 and "No profile named 'ghost-profile'" in err
    code, _out, err = _run(["skills", "override", "async-concurrency-safety",
                            str(proj), "--enable"], capsys)
    assert code == 2 and "no active profile" in err


def test_cli_skills_override_targets_the_explicit_config(proj, home,
                                                         capsys):
    """--config FILE makes the override write strictly into that file."""
    explicit = home / "explicit.toml"
    explicit.write_text('[profiles.local-4b-8k]\nmodel = "local-4b"\n',
                        encoding="utf-8")
    user = home / "config.toml"
    user.write_text(PROFILES_TOML, encoding="utf-8")
    code, out, err = _run(["skills", "override", "refactor-safely", str(proj),
                           "--enable", "--profile", "local-4b-8k",
                           "--config", str(explicit)], capsys)
    assert code == 0, err
    data = tomllib.loads(explicit.read_text(encoding="utf-8"))
    assert data["profiles"]["local-4b-8k"]["skill_overrides"] == \
        ["refactor-safely"]
    # The user config was not touched.
    assert "skill_overrides" not in user.read_text(encoding="utf-8")


# ================================================================ 4. GUI ====

def _set_state_cfg(cfg):
    with core.STATE.lock:
        core.STATE.cfg = cfg


def test_gui_skills_rows_carry_gate_fields(gui):
    """GET /api/skills returns the full gate row and excludes gated skills
    from the task-match preview on a Tier-1 view."""
    _set_state_cfg(cfg_for("local-4b-8k"))
    status, j = gui.get("/api/skills")
    assert status == 200 and j["ok"] is True
    rows = rows_by_name(j["skills"])
    assert len(rows) == 19
    required_fields = {"name", "state", "variant", "reason", "overridden",
                       "active", "tokens", "required", "observed",
                       "compact_body", "compact_available", "min_tier",
                       "min_context_tokens", "min_vram_gb",
                       "min_tool_accuracy", "min_edit_fidelity",
                       "gate_reason", "scope", "source", "body",
                       "description", "triggers", "tiers"}
    for row in rows.values():
        assert required_fields <= set(row), row["name"]
    assert rows["add-a-test"]["state"] == "compact"
    assert rows["add-a-test"]["active"] is True
    gated = rows["refactor-safely"]
    assert gated["state"] == "gated" and gated["variant"] is None
    assert gated["reason"] == TIER2_REASON
    assert gated["active"] is False and gated["tokens"] == 0
    assert gated["overridden"] is False
    assert rows["async-concurrency-safety"]["tokens"] == 0

    # The match preview skips gated skills and reports state/variant.
    status, j = gui.get("/api/skills?task=fix%20a%20race%20condition%20in%20"
                        "the%20worker")
    assert status == 200 and j["matches"] == []
    status, j = gui.get("/api/skills?task=add%20a%20test%20and%20commit")
    assert status == 200 and j["matches"]
    assert j["matches"][0]["name"] == "add-a-test"
    assert j["matches"][0]["state"] == "compact"
    assert j["matches"][0]["variant"] == "compact"
    # A Tier-2 profile view activates Tier 2 and keeps Tier 3 gated.
    status, j = gui.get("/api/skills?profile=mid-35b-64k")
    assert status == 200
    rows = rows_by_name(j["skills"])
    assert rows["refactor-safely"]["state"] == "active"
    assert rows["async-concurrency-safety"]["state"] == "gated"
    assert rows["async-concurrency-safety"]["reason"] == ASYNC_CUSTOM_REASON


def test_gui_session_override_isolates_per_profile(gui):
    """POST /api/skills/override (session true) enables a gated skill for
    one profile view only; nothing is persisted; clearing restores gating."""
    _set_state_cfg(cfg_for("local-4b-8k"))
    status, j = gui.post("/api/skills/override",
                         {"name": "async-concurrency-safety",
                          "enable": True})
    assert status == 200 and j["ok"] is True
    assert j["session"] is True and j["overridden"] is True
    assert j["profile"] == "local-4b-8k"
    rows = rows_by_name(j["skills"])
    row = rows["async-concurrency-safety"]
    assert row["state"] == "active" and row["overridden"] is True
    assert row["active"] is True and row["tokens"] > 0
    with core.STATE.lock:
        assert core.STATE.skill_overrides_by_profile == \
            {"local-4b-8k": {"async-concurrency-safety": True}}

    # The same view sees the override; other profile views do not.
    status, j = gui.get("/api/skills?profile=local-4b-8k")
    assert rows_by_name(j["skills"])["async-concurrency-safety"][
        "overridden"] is True
    status, j = gui.get("/api/skills?profile=mid-35b-64k")
    assert rows_by_name(j["skills"])["async-concurrency-safety"][
        "state"] == "gated"
    status, j = gui.get("/api/skills?profile=frontier-128k")
    assert rows_by_name(j["skills"])["async-concurrency-safety"][
        "state"] == "active"          # Tier 3 natively, no override needed
    status, j = gui.get("/api/skills")
    assert rows_by_name(j["skills"])["async-concurrency-safety"][
        "overridden"] is True

    # A string "true" also parses as session-only.
    status, j = gui.post("/api/skills/override",
                         {"name": "refactor-safely", "enable": True,
                          "session": "true", "profile": "local-4b-8k"})
    assert status == 200 and j["session"] is True
    with core.STATE.lock:
        assert core.STATE.skill_overrides_by_profile["local-4b-8k"] == \
            {"async-concurrency-safety": True, "refactor-safely": True}

    # Clearing restores the gated default and empties the bucket.
    status, j = gui.post("/api/skills/override",
                         {"name": "async-concurrency-safety",
                          "enable": False, "session": True})
    assert status == 200
    rows = rows_by_name(j["skills"])
    assert rows["async-concurrency-safety"]["state"] == "gated"
    assert rows["async-concurrency-safety"]["overridden"] is False
    with core.STATE.lock:
        assert core.STATE.skill_overrides_by_profile == \
            {"local-4b-8k": {"refactor-safely": True}}
    # Session overrides never touch the config file.
    assert not gui.cfg_path.exists()


def test_gui_profile_override_persists_isolated(gui):
    """POST /api/skills/override (session false) persists skill_overrides
    strictly inside the target [profiles.<name>] and reloads the view."""
    gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
    gui.cfg_path.write_text(PROFILES_TOML, encoding="utf-8")
    # Project-less GUI: no STATE.cfg; the profiles come from the user config.
    _set_state_cfg(None)
    status, j = gui.post("/api/skills/override",
                         {"name": "async-concurrency-safety",
                          "enable": True, "session": "false",
                          "profile": "local-4b-8k"})
    assert status == 200 and j["ok"] is True
    assert j["session"] is False and j["profile"] == "local-4b-8k"
    assert j["overridden"] is True
    rows = rows_by_name(j["skills"])
    assert rows["async-concurrency-safety"]["state"] == "active"
    assert rows["async-concurrency-safety"]["overridden"] is True

    data = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
    assert data["profiles"]["local-4b-8k"]["skill_overrides"] == \
        ["async-concurrency-safety"]
    assert "skill_overrides" not in data["profiles"]["mid-35b-64k"]
    assert data["language"] == "en"
    # The sibling profile view stays gated; the overridden view stays active.
    status, j = gui.get("/api/skills?profile=mid-35b-64k")
    assert rows_by_name(j["skills"])["async-concurrency-safety"][
        "state"] == "gated"
    status, j = gui.get("/api/skills?profile=local-4b-8k")
    assert rows_by_name(j["skills"])["async-concurrency-safety"][
        "overridden"] is True
    # Clearing through the GUI removes the persisted key again.
    status, j = gui.post("/api/skills/override",
                         {"name": "async-concurrency-safety",
                          "enable": False, "session": False,
                          "profile": "local-4b-8k"})
    assert status == 200
    assert "skill_overrides" not in \
        gui.cfg_path.read_text(encoding="utf-8")
    status, j = gui.get("/api/skills?profile=local-4b-8k")
    assert rows_by_name(j["skills"])["async-concurrency-safety"][
        "state"] == "gated"


def test_gui_skills_override_validation(gui):
    """Missing name, unknown skill and profile-less persistence all 400."""
    _set_state_cfg(cfg_for("local-4b-8k"))
    status, j = gui.post("/api/skills/override", {"enable": True})
    assert status == 400 and "A skill name is required." in j["detail"]
    status, j = gui.post("/api/skills/override",
                         {"name": "ghost-skill", "enable": True})
    assert status == 400 and "unknown skill 'ghost-skill'" in j["detail"]
    _set_state_cfg(None)
    status, j = gui.post("/api/skills/override",
                         {"name": "add-a-test", "enable": True,
                          "session": False})
    assert status == 400 and "A profile is required" in j["detail"]


def test_gui_profile_override_rejects_unknown_profile_without_state_cfg(gui):
    """Regression test for defect D2 (WP-9802 slice 3C cross-review, FIXED).

    Contract: a session=false override for a profile that exists nowhere
    must be refused with 400 and must NOT create a `[profiles.<ghost>]`
    table in config.toml -- even with STATE.cfg None (project-less GUI) or
    an empty STATE.cfg.profiles, where the old guard was skipped.

    The fix validates `profile_name` against cfg.profiles AND the target
    file's `[profiles.*]` tables
    (pedacito/gui/routes/projects.py::_skills_known_profiles_in_file).
    """
    gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
    gui.cfg_path.write_text(PROFILES_TOML, encoding="utf-8")
    _set_state_cfg(None)
    status, j = gui.post("/api/skills/override",
                         {"name": "async-concurrency-safety",
                          "enable": True, "session": False,
                          "profile": "ghost-profile"})
    assert status == 400, (
        f"ghost profile accepted with HTTP {status}: "
        f"detail={j.get('detail')!r} profile={j.get('profile')!r}")
    assert "unknown profile" in str(j.get("detail"))
    written = gui.cfg_path.read_text(encoding="utf-8")
    assert "ghost-profile" not in written, written


def test_gui_rows_split_session_and_profile_override_flags(gui):
    """GET /api/skills rows carry `session_overridden` / `profile_overridden`
    badges that agree with the gate decision: a session override badges
    session-only on its own profile view (and attaches the in-memory
    `cfg._session_skill_overrides` mirror for the agent prompt path), a
    persisted profile override badges profile-only on the target profile,
    and sibling views stay gated with both flags false. Clearing removes
    the badges again."""
    gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
    gui.cfg_path.write_text(PROFILES_TOML, encoding="utf-8")
    cfg = cfg_for("local-4b-8k")
    _set_state_cfg(cfg)

    # Session override: badges session-only, mirror attached to STATE.cfg.
    status, j = gui.post("/api/skills/override",
                         {"name": "async-concurrency-safety",
                          "enable": True})
    assert status == 200
    row = rows_by_name(j["skills"])["async-concurrency-safety"]
    assert row["state"] == "active" and row["overridden"] is True
    assert row["session_overridden"] is True
    assert row["profile_overridden"] is False
    assert getattr(cfg, "_session_skill_overrides", None) == \
        {"async-concurrency-safety": True}

    # The default view and the A profile view both show the session badge;
    # the sibling Tier-2 view stays gated with both flags false.
    status, j = gui.get("/api/skills")
    row = rows_by_name(j["skills"])["async-concurrency-safety"]
    assert row["session_overridden"] is True
    assert row["profile_overridden"] is False
    status, j = gui.get("/api/skills?profile=local-4b-8k")
    row = rows_by_name(j["skills"])["async-concurrency-safety"]
    assert row["session_overridden"] is True and row["profile_overridden"] \
        is False
    status, j = gui.get("/api/skills?profile=mid-35b-64k")
    row = rows_by_name(j["skills"])["async-concurrency-safety"]
    assert row["state"] == "gated" and row["overridden"] is False
    assert row["session_overridden"] is False
    assert row["profile_overridden"] is False

    # Clearing the session override removes the badge AND the cfg mirror.
    status, j = gui.post("/api/skills/override",
                         {"name": "async-concurrency-safety",
                          "enable": False})
    assert status == 200
    row = rows_by_name(j["skills"])["async-concurrency-safety"]
    assert row["state"] == "gated" and row["overridden"] is False
    assert row["session_overridden"] is False
    assert not hasattr(cfg, "_session_skill_overrides")

    # Persisted profile override (session false): badges profile-only on the
    # target profile; the sibling view stays gated and unbadged.
    status, j = gui.post("/api/skills/override",
                         {"name": "async-concurrency-safety",
                          "enable": True, "session": False,
                          "profile": "local-4b-8k"})
    assert status == 200 and j["session"] is False
    row = rows_by_name(j["skills"])["async-concurrency-safety"]
    assert row["state"] == "active" and row["overridden"] is True
    assert row["profile_overridden"] is True
    assert row["session_overridden"] is False
    status, j = gui.get("/api/skills?profile=mid-35b-64k")
    row = rows_by_name(j["skills"])["async-concurrency-safety"]
    assert row["state"] == "gated" and row["overridden"] is False
    assert row["profile_overridden"] is False
    assert row["session_overridden"] is False

    # Clearing the profile override removes the badge everywhere.
    status, j = gui.post("/api/skills/override",
                         {"name": "async-concurrency-safety",
                          "enable": False, "session": False,
                          "profile": "local-4b-8k"})
    assert status == 200
    row = rows_by_name(j["skills"])["async-concurrency-safety"]
    assert row["state"] == "gated" and row["overridden"] is False
    assert row["profile_overridden"] is False
    assert row["session_overridden"] is False
    status, j = gui.get("/api/skills?profile=local-4b-8k")
    row = rows_by_name(j["skills"])["async-concurrency-safety"]
    assert row["state"] == "gated" and row["profile_overridden"] is False


# ================================================================= 5. TUI ==

def _tui_session(tmp_path, cfg):
    return TuiSession(tmp_path, cfg, headless=True, stdout=io.StringIO())


def test_tui_skills_list_shows_status_and_reason(tmp_path):
    """`/skills` on a Tier-1 profile: header count, Compact variant rows,
    Gated rows and the exact gate reason with the override hint."""
    session = _tui_session(tmp_path, cfg_for("local-4b-8k"))
    try:
        session.handle_line("/skills")
        text = transcript_text(session)
        assert "Skills (19):" in text
        assert "Compact variant" in text
        assert "Gated" in text
        # Gated rows carry an indented reason line with the override hint.
        assert TIER2_REASON in text
        assert TIER3_REASON in text
        assert "/skills override refactor-safely" in text
        assert "/skills override async-concurrency-safety" in text
        # Active Tier-1 rows are not marked.
        assert "Active (override)" not in text
    finally:
        session.close()


def test_tui_habilidades_alias_lists_skills(tmp_path):
    """`/habilidades` is a first-class alias of `/skills` (popup list +
    dispatch) and produces the same tiered listing."""
    from pedacito.tui import common as tui_common
    assert "/skills" in tui_common._SLASH_COMMANDS
    assert "/habilidades" in tui_common._SLASH_COMMANDS
    assert resolve_tui_command("/habilidades") == "/habilidades"
    session = _tui_session(tmp_path, cfg_for("local-4b-8k"))
    try:
        session.handle_line("/habilidades")
        text = transcript_text(session)
        assert "Skills (19):" in text
        assert "Compact variant" in text
        assert TIER2_REASON in text
    finally:
        session.close()


def test_tui_skills_override_is_session_only(tmp_path, home):
    """`/skills override NAME` flips a gated skill active for this session
    only; the listing, the session state and the untouched config agree."""
    cfg = cfg_for("local-4b-8k")
    session = _tui_session(tmp_path, cfg)
    try:
        session.handle_line("/skills override async-concurrency-safety")
        text = transcript_text(session)
        assert ("Skill 'async-concurrency-safety' is now active for this "
                "session (tier override; nothing was saved to your "
                "config).") in text
        assert "Active (override)" in text
        assert "session overrides: 1" in text
        assert session.skill_overrides == {"async-concurrency-safety": True}
        assert session._skill_tier_overrides == \
            {"async-concurrency-safety": True}
        # The override lives on the session object only.
        assert skills.get_session_skill_overrides(session) == \
            {"async-concurrency-safety": True}
        # A sibling session state is unaffected and stays gated.
        other = SimpleNamespace(skill_overrides={})
        st = skills.evaluate_skill_gate("async-concurrency-safety", cfg,
                                        session_overrides=skills.
                                        get_session_skill_overrides(other))
        assert st.state == "gated"
        # Nothing was persisted.
        assert not (home / "config.toml").exists()

        # Usage and unknown-name errors.
        session.transcript.clear()
        session.handle_line("/skills override")
        assert "Usage: /skills override <name> [clear]" in \
            transcript_text(session)
        session.transcript.clear()
        session.handle_line("/skills override ghost-skill")
        assert "No skill named 'ghost-skill'." in transcript_text(session)
    finally:
        session.close()


def test_tui_skills_show_and_skill_honor_session_override(tmp_path):
    """`/skills show NAME` and `/skill NAME` honour the session override for
    a gated skill: the full body loads through the session overrides and the
    `cfg._session_skill_overrides` mirror; clearing re-gates both paths."""
    cfg = cfg_for("local-4b-8k")
    session = _tui_session(tmp_path, cfg)
    try:
        # Baseline: the gated skill refuses to load.
        session.handle_line("/skills show async-concurrency-safety")
        text = transcript_text(session)
        assert TIER3_REASON in text
        assert "gated" in text.lower()

        session.handle_line("/skills override async-concurrency-safety")
        # The cfg mirror carries the override for every backend path.
        assert cfg._session_skill_overrides == \
            {"async-concurrency-safety": True}

        # /skills show now prints the full checklist, not the gate error.
        session.transcript.clear()
        session.handle_line("/skills show async-concurrency-safety")
        text = transcript_text(session)
        assert "gated" not in text.lower()
        assert "grep` shared mutable state" in text

        # /skill pins the real body for the next task.
        session.transcript.clear()
        session.handle_line("/skill async-concurrency-safety")
        text = transcript_text(session)
        assert "pinned for the next task" in text
        assert "async-concurrency-safety" in text
        assert "gated" not in text.lower()
        assert "skill:async-concurrency-safety" in session.pins

        # Clearing removes the mirror and re-gates the show path (the
        # /skill refusal contract is pinned by the D3 regression test).
        session.transcript.clear()
        session.handle_line(
            "/skills override async-concurrency-safety clear")
        assert not getattr(cfg, "_session_skill_overrides", None)
        session.transcript.clear()
        session.handle_line("/skills show async-concurrency-safety")
        text = transcript_text(session)
        assert TIER3_REASON in text and "gated" in text.lower()
    finally:
        session.close()


def test_tui_skill_refuses_gated_skill_without_override(tmp_path):
    """Regression test for defect D3 (WP-9802 slice 3C follow-up review).

    Contract: `/skill NAME` on a skill that is GATED without an override
    must refuse the pin and surface the gate error -- the ERROR line must
    never be pinned as the skill body (it would ride into the next task's
    pinned context as a fake checklist).

    Current defect: `skills.load()` returns `(ERROR_text, enriched_info)`
    for gated skills, and `pedacito/tui/commands.py::_skill` only guards
    `if info is None` (unknown skill), so a gated skill pins the ERROR text
    and prints a success receipt ("pinned ... 125 chars"). The same
    non-None-info pattern exists in `pedacito/loop/gather.py:1986-1996`
    (pinned `skill:NAME` refs inject the ERROR text) and the GUI pin button
    (dialogs.js `pinSkill`) does not guard gated rows.
    """
    session = _tui_session(tmp_path, cfg_for("local-4b-8k"))
    try:
        session.handle_line("/skill async-concurrency-safety")
        text = transcript_text(session)
        assert "gated" in text.lower(), text
        assert "skill:async-concurrency-safety" not in session.pins
        assert "pinned for the next task" not in text
    finally:
        session.close()


def test_tui_skills_override_clear_restores_the_gated_default(tmp_path):
    """Regression test for defect D1 (WP-9802 slice 3C cross-review, FIXED).

    Contract: `/skills override NAME clear` removes the session override so
    the skill is GATED again in every subsequent listing and
    `get_session_skill_overrides(session)` is empty.

    The old defect: the TUI keeps TWO containers on the session object
    (`skill_overrides`, written by `set_session_skill_override`'s object
    fallback, and `_skill_tier_overrides`, written locally by
    `_skills_override`).  Clearing mutated only the FIRST container while
    `get_session_skill_overrides` MERGES all of them, so a stale
    `skill_overrides` attribute kept the override alive forever.

    The fix applies set/clear to EVERY existing container
    (pedacito/skills.py::set_session_skill_override and
    pedacito/tui/commands.py::_sweep_skill_override_containers) and drops
    the cfg mirror on clear.
    """
    session = _tui_session(tmp_path, cfg_for("local-4b-8k"))
    try:
        session.handle_line("/skills override async-concurrency-safety")
        session.handle_line("/skills override async-concurrency-safety clear")
        text = transcript_text(session)
        assert ("Session override cleared for 'async-concurrency-safety' "
                "\u2014 back to the tiered default.") in text
        # The override must be gone from the session state ...
        assert skills.get_session_skill_overrides(session) == {}
        # ... and from every subsequent listing.
        session.transcript.clear()
        session.handle_line("/skills")
        text = transcript_text(session)
        assert "Active (override)" not in text
        assert "session overrides:" not in text
        assert TIER3_REASON in text        # gated again, with its reason
    finally:
        session.close()


def test_tui_skills_spanish_statuses_and_override(tmp_path):
    """The Spanish UI renders the tier statuses and override messages."""
    cfg = cfg_for("local-4b-8k", language="es")
    session = _tui_session(tmp_path, cfg)
    try:
        assert session.lang == "es"
        session.handle_line("/skills")
        text = transcript_text(session)
        assert "Habilidades (19):" in text
        assert "Variante compacta" in text
        assert "Bloqueada" in text
        session.handle_line("/skills override refactor-safely")
        text = transcript_text(session)
        assert "La habilidad 'refactor-safely' ya está activa en esta " \
            "sesión" in text
        assert "Activa (anulación)" in text
        session.handle_line("/skills override refactor-safely clear")
        text = transcript_text(session)
        assert "Anulación de sesión retirada para 'refactor-safely'" in text
    finally:
        session.close()


def test_tui_help_documents_override_and_alias(tmp_path):
    """Both help languages document the override sub-command and the
    /habilidades alias."""
    session = _tui_session(tmp_path, cfg_for("local-4b-8k"))
    try:
        session.handle_line("/help")
        text = transcript_text(session)
        assert "Pedacito TUI commands" in text
        assert "/skills override NAME [clear]" in text
        assert "/habilidades" in text
    finally:
        session.close()
    session = _tui_session(tmp_path, cfg_for("local-4b-8k", language="es"))
    try:
        session.handle_line("/help")
        text = transcript_text(session)
        assert "Comandos de Pedacito TUI" in text
        assert "/skills override NOMBRE" in text
        assert "/habilidades" in text
    finally:
        session.close()


# ================================================== 6. 7-locale parity =====

def test_all_seven_locales_are_valid_json_with_identical_key_sets():
    catalogs = {code: _catalog(code) for code in UI_CODES}
    en_keys = set(catalogs["en"])
    for code in UI_CODES:
        assert set(catalogs[code]) == en_keys, {
            "missing": sorted(en_keys - set(catalogs[code])),
            "extra": sorted(set(catalogs[code]) - en_keys),
        }
    assert len(en_keys) > 2400            # the WP-9802 keys ride on top


def test_wp9802_keys_present_non_empty_in_all_seven_locales():
    en = _catalog("en")
    new_keys = sorted(k for k in en if k.startswith(("gui.skills.",
                                                     "tui.skills.")))
    assert len(new_keys) == 34            # 22 gui + 12 tui
    gui_keys = {k for k in new_keys if k.startswith("gui.skills.")}
    tui_keys = {k for k in new_keys if k.startswith("tui.skills.")}
    assert len(gui_keys) == 22 and len(tui_keys) == 12
    placeholder = re.compile(r"\{([^{}]+)\}")
    for code in UI_CODES:
        catalog = _catalog(code)
        for key in new_keys:
            value = catalog.get(key)
            assert isinstance(value, str) and value.strip(), (code, key)
            assert sorted(set(placeholder.findall(value))) == \
                sorted(set(placeholder.findall(en[key]))), (code, key)


def _pdc_t_calls(js: str) -> list[list[str]]:
    """The top-level arguments of every PDC.t(...) call (string-aware)."""
    calls: list[list[str]] = []
    i = 0
    n = len(js)
    while True:
        i = js.find("PDC.t(", i)
        if i < 0:
            return calls
        k = i + len("PDC.t(")
        depth, quote, start = 1, "", k
        args, cur = [], ""
        while k < n and depth:
            ch = js[k]
            if quote:
                cur += ch
                if ch == quote and (k == start or js[k - 1] != "\\"):
                    quote = ""
            elif ch in "'\"`":
                quote = ch
                cur += ch
            elif ch == "(":
                depth += 1
                cur += ch
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
                cur += ch
            elif ch == "," and depth == 1:
                args.append(cur)
                cur = ""
            else:
                cur += ch
            k += 1
        args.append(cur)
        calls.append(args)
        i = k + 1


def test_dialogs_js_references_only_existing_skill_keys_with_fallbacks():
    """Every gui.skills.* key the skills browser references exists in all
    seven catalogs, every PDC.t call carries a non-empty fallback, and the
    catalog has no orphan gui.skills.* key."""
    js = (STATIC / "views" / "dialogs.js").read_text(encoding="utf-8")
    referenced = set(re.findall(r"'(gui\.skills\.[a-z0-9_]+)'", js))
    assert referenced, "dialogs.js must reference the WP-9802 skill keys"
    en = _catalog("en")
    catalog_keys = {k for k in en if k.startswith("gui.skills.")}
    # JS -> catalog: no dangling key in any locale.
    for key in referenced:
        for code in UI_CODES:
            assert key in _catalog(code), (code, key)
    # catalog -> JS: no orphan key shipped without a reference.
    assert referenced == catalog_keys, {
        "unreferenced": sorted(catalog_keys - referenced),
        "dangling": sorted(referenced - catalog_keys),
    }
    # Every PDC.t call that touches a gui.skills.* key passes 3 arguments
    # with a non-empty fallback.
    skill_calls = [args for args in _pdc_t_calls(js)
                   if any("gui.skills." in a for a in args)]
    assert skill_calls, "no PDC.t skill calls found"
    for args in skill_calls:
        assert len(args) == 3, args
        assert args[2].strip(), args


def test_dialogs_js_profile_toggle_posts_session_false():
    """The profile-scoped toggle references the seven new profile keys in
    all 7 locales and POSTs /api/skills/override with session:false plus
    the chosen profile -- persisting strictly into [profiles.<prof>]; the
    session toggle keeps session:true."""
    js = (STATIC / "views" / "dialogs.js").read_text(encoding="utf-8")
    profile_keys = {
        "gui.skills.enable_profile",
        "gui.skills.clear_profile_override",
        "gui.skills.profile_tooltip",
        "gui.skills.profile_confirm",
        "gui.skills.profile_confirm_ok",
        "gui.skills.profile_toast_on",
        "gui.skills.profile_toast_off",
    }
    referenced = set(re.findall(r"'(gui\.skills\.[a-z0-9_]+)'", js))
    assert profile_keys <= referenced, sorted(profile_keys - referenced)
    # All seven locales ship every profile key with a non-empty value.
    for code in UI_CODES:
        catalog = _catalog(code)
        for key in profile_keys:
            assert catalog.get(key, "").strip(), (code, key)
    # The profile payload persists into the profile only ...
    assert "session: false, profile: prof" in js
    assert "/api/skills/override" in js
    # ... and the session toggle stays session-only.
    assert "session: true" in js
    # The toggle buttons are driven by the row badges: gated rows offer
    # "Enable for this profile", profile-overridden rows offer the clear.
    assert "r.profile_overridden" in js
    assert "setProfileOverride(r, true)" in js
    assert "setProfileOverride(r, false)" in js


def test_tui_commands_reference_every_tui_skill_key():
    """The 12 tui.skills.* keys are all used by the TUI command layer."""
    commands = (ROOT / "pedacito" / "tui" / "commands.py").read_text(
        encoding="utf-8")
    used = set(re.findall(r'"(tui\.skills\.[a-z0-9_]+)"', commands))
    catalog_keys = {k for k in _catalog("en") if k.startswith("tui.skills.")}
    assert used == catalog_keys, {
        "unused": sorted(catalog_keys - used),
        "dangling": sorted(used - catalog_keys),
    }
    assert len(catalog_keys) == 12
