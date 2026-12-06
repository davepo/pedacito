"""Prompt recipes: reusable, parameterised task prompts for `pdc recipe`.

A recipe is a small TOML document::

    name = "review-pr"
    description = "Review a pull request diff"
    mode = "ask"                 # ask | plan | apply
    params = ["base"]
    prompt = \"\"\"Review the changes against {base} ...\"\"\"

Bundled recipes ship with Pedacito. A project may add its own under
``<root>/.pedacito/recipes/*.toml`` and a user may keep personal recipes in
``<user config dir>/recipes/*.toml``. Precedence is project, then user, then
bundled, so a checkout can tighten a shipped prompt without editing the
package.

The module is local-first and stdlib only: no model call, subprocess or
network request runs while loading recipes. Project recipe files are resolved
with :func:`pedacito.security.resolve_safe_path`, so a symlinked recipe cannot
escape the project root.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import config as config_mod
from . import security

_RECIPE_DIR = Path(".pedacito") / "recipes"
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_VAR_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def __getattr__(name: str):
    """Expose the live user-config path without freezing it at import time."""
    if name == "USER_CONFIG":
        return config_mod.USER_CONFIG
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class RecipeError(Exception):
    """A recipe could not be loaded, rendered or found; safe to show."""


@dataclass(frozen=True)
class Recipe:
    """One prompt recipe.

    ``mode`` tells the CLI how to run the rendered prompt: ``ask`` is a
    read-only task, ``plan`` asks for a plan first, and ``apply`` permits file
    edits. ``params`` lists the ``{name}`` placeholders the prompt requires;
    ``source`` is ``bundled``, ``user`` or ``project``.
    """

    name: str
    description: str
    mode: str
    prompt_template: str
    params: tuple[str, ...]
    source: str


BUNDLED_RECIPES: tuple[Recipe, ...] = (
    Recipe(
        name="review-pr",
        description="Review the current changes against a base branch.",
        mode="ask",
        prompt_template=(
            "Review the changes in this repository against the base branch "
            "`{base}`.\n\n"
            "1. Inspect the diff and name the files that changed.\n"
            "2. Report correctness bugs, security issues and missing tests, "
            "most severe first.\n"
            "3. Quote the exact file and line for every finding.\n"
            "4. Do not modify files: return findings only."
        ),
        params=("base",),
        source="bundled",
    ),
    Recipe(
        name="add-tests",
        description="Add focused tests for an under-covered target.",
        mode="apply",
        prompt_template=(
            "Add tests for `{target}`.\n\n"
            "Read the implementation first, then add the smallest test file "
            "that covers its public behaviour, error paths and one boundary "
            "case. Match the project's existing test framework and naming. "
            "Run the new tests and report the command and result."
        ),
        params=("target",),
        source="bundled",
    ),
    Recipe(
        name="fix-lint",
        description="Fix the project's lint and formatting findings.",
        mode="apply",
        prompt_template=(
            "Run the project's configured linter and formatter, then fix the "
            "findings they report.\n\n"
            "Keep each change minimal and behaviour-preserving. Do not disable "
            "rules or add blanket ignores. Re-run the linter at the end and "
            "report the command and the remaining findings."
        ),
        params=(),
        source="bundled",
    ),
    Recipe(
        name="explain-arch",
        description="Explain a module or subsystem's architecture.",
        mode="ask",
        prompt_template=(
            "Explain the architecture of `{scope}` for a new contributor.\n\n"
            "Describe its entry points, the flow of data, the important "
            "boundaries and what talks to what. Name the files and symbols "
            "that prove each claim, and call out the parts that are easy to "
            "misread. Do not modify files."
        ),
        params=("scope",),
        source="bundled",
    ),
)

# Alias kept for callers that describe the catalog as a set of starters.
BUNDLED = BUNDLED_RECIPES


def _validate_name(name: object) -> str:
    text = str(name or "").strip()
    if not text or not _NAME_RE.fullmatch(text) or text in (".", ".."):
        raise RecipeError(
            f"invalid recipe name {name!r} (use letters, digits, '.', '_' or "
            "'-')")
    return text


def _params(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise RecipeError("'params' must be a list of placeholder names")
    out: list[str] = []
    for value in raw:
        name = str(value or "").strip()
        if not name or not _VAR_RE.fullmatch(name):
            raise RecipeError(
                f"invalid recipe param {value!r} (use letters, digits and '_')")
        if name not in out:
            out.append(name)
    return tuple(out)


def _load_recipe_file(path: Path, source: str) -> Recipe:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise RecipeError(f"could not read {path.name}: {exc}") from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RecipeError(f"{path.name}: invalid TOML: {exc}") from exc
    # Accept both a flat document and a [recipe] table, so an editor's
    # conventional wrapper does not break the catalog.
    if isinstance(data.get("recipe"), dict):
        data = data["recipe"]
    if not isinstance(data, dict):
        raise RecipeError(f"{path.name}: a recipe must be a TOML table")
    name = _validate_name(data.get("name") or path.stem)
    template = data.get("prompt_template", data.get("prompt", data.get("template", "")))
    if not isinstance(template, str) or not template.strip():
        raise RecipeError(f"{path.name}: 'prompt' must be a non-empty string")
    mode = str(data.get("mode") or "ask").strip().lower()
    if not mode:
        mode = "ask"
    description = str(data.get("description") or "").strip()
    return Recipe(name=name, description=description, mode=mode,
                  prompt_template=template, params=_params(data.get("params")),
                  source=source)


def _recipes_in_dir(directory: Path, source: str, root: Path | None = None
                    ) -> list[Recipe]:
    """Every valid recipe in `directory`, silently skipping broken or unsafe
    files. A project file is contained with `resolve_safe_path` first."""
    if not directory.is_dir():
        return []
    out: list[Recipe] = []
    for path in sorted(directory.glob("*.toml"), key=lambda p: p.name):
        target = path
        if root is not None:
            try:
                target = security.resolve_safe_path(root, path)
            except (security.SecurityError, OSError):
                continue
        try:
            out.append(_load_recipe_file(target, source))
        except RecipeError:
            continue
    return out


def list_recipes(root=None) -> list[Recipe]:
    """Bundled, user and project recipes, de-duplicated by name and sorted.

    A project recipe wins over a user recipe with the same name, and both win
    over the bundled one. Broken recipe files are skipped so one typo cannot
    take the whole catalog down.
    """
    found: dict[str, Recipe] = {r.name: r for r in BUNDLED_RECIPES}
    user_config = globals().get("USER_CONFIG") or config_mod.USER_CONFIG
    user_dir = Path(user_config).parent / "recipes"
    for recipe in _recipes_in_dir(user_dir, "user"):
        found[recipe.name] = recipe
    if root is not None:
        base = Path(root).expanduser()
        for recipe in _recipes_in_dir(base / _RECIPE_DIR, "project", base):
            found[recipe.name] = recipe
    return [found[name] for name in sorted(found)]


def get_recipe(name: str, root=None) -> Recipe:
    """One recipe by exact name, or `RecipeError` with the available names."""
    wanted = _validate_name(name)
    recipes = list_recipes(root)
    for recipe in recipes:
        if recipe.name == wanted:
            return recipe
    for recipe in recipes:
        if recipe.name.lower() == wanted.lower():
            return recipe
    available = ", ".join(r.name for r in recipes) or "(none)"
    raise RecipeError(f"unknown recipe {wanted!r}; available: {available}")


def _normalise_variables(variables: dict[str, str] | None) -> dict[str, str]:
    if variables is None:
        return {}
    if not isinstance(variables, dict):
        raise RecipeError("variables must be a mapping of name -> text")
    out: dict[str, str] = {}
    for key, value in variables.items():
        name = str(key or "").strip()
        if not name or not _VAR_RE.fullmatch(name):
            raise RecipeError(f"invalid variable name {key!r}")
        out[name] = str(value if value is not None else "")
    return out


def render_recipe(recipe: Recipe, variables: dict[str, str]) -> str:
    """Substitute ``{name}`` placeholders in `recipe` with `variables`.

    Every declared param must be supplied, and an undeclared variable is a
    mistake worth naming: silently dropping it would run a prompt the caller
    did not intend. Braces that are not declared placeholders (for example a
    JSON example inside the prompt) are left untouched.
    """
    values = _normalise_variables(variables)
    missing = [p for p in recipe.params if p not in values]
    if missing:
        raise RecipeError(
            f"recipe {recipe.name!r} is missing value(s): "
            + ", ".join(f"--var {m}=VALUE" for m in missing))
    extra = sorted(set(values) - set(recipe.params))
    if extra:
        raise RecipeError(
            f"recipe {recipe.name!r} does not declare variable(s): "
            + ", ".join(extra))
    rendered = _PLACEHOLDER_RE.sub(
        lambda match: values.get(match.group(1), match.group(0)),
        recipe.prompt_template)
    return rendered
