"""Top-level edit coordinators: batch commit, WAL rollback, and apply.

The legacy per-file ``apply_edits`` and the staged all-or-nothing
``apply_edits_atomic`` transaction (WP-4105C) live here. Both orchestrate the
pipeline stages (validate -> classify renames -> resolve anchors -> apply
groups), handle backups, and drive the preimage WAL ledger / rollback.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from .. import fileio, safety, security
from ._common import Edit, Result, _is_anchored, _unified_diff
from .apply_group import apply_group
from .classify_renames import (
    _ORPHAN_CREATE_MSG,
    _creation_text,
    _placeholder_comment,
    classify_renames,
)
from .guards import (
    forbidden_target_refusal,
    merge_conflict_refusal,
    negative_file_scope,
)
from .validate_targets import (
    _plausible_new_path,
    _validate,
    binary_asset_text_refusal,
    existing_path_alias,
    fragment_refusal,
    generated_asset_text_skip,
    is_external_edit_target,
    malformed_write_path_refusal,
    resolve_inside,
    syntax_check,
)


def _reattach_existing_paths(groups: dict[str, list[Edit]],
                             root_resolved: Path) -> dict[str, list[Edit]]:
    """Fold edit paths that miss onto an EXISTING in-root file.

    R13-010: a model that spells a project file as ``project/hello.py`` (the
    project folder it saw in the prompt) used to fail a plain read-only `ask`
    with "no edit matched: this path does not exist yet ... To CREATE the file"
    -- for a file that demonstrably exists. Only a miss whose alias is a real
    file on disk is renamed, so genuine new-file creations are untouched, and
    the canonical path is used for every later gate (policy, allowlist,
    protected paths).
    """
    remapped: dict[str, list[Edit]] = {}
    for rel, group in groups.items():
        # Never reattach an empty-SEARCH (whole-file create/rewrite) group:
        # a documented rename into a subdirectory such as
        # `graveyard/dead.py` is a NEW file even when `dead.py` exists at the
        # root, and folding it onto the old file would merge a create with
        # the source deletion block. Targeted edits (non-empty SEARCH) are
        # the R13-010 project-prefixed path case.
        is_targeted = any(
            str(getattr(e, "search", "") or "").strip() for e in group)
        key = (existing_path_alias(root_resolved, rel) or rel) \
            if is_targeted else rel
        remapped.setdefault(key, []).extend(group)
    return remapped


def _external_edit_rel(root_resolved: Path, rel: str) -> bool:
    """True when `rel` is an explicit absolute/`~` path that resolves OUTSIDE
    the project root (an external edit target, WP-8521 BUG-015).

    A project-relative path (including a relative traversal such as
    ``../../etc/passwd``), and an absolute path that stays inside the root
    (the model spelled a project file with its full path), are both ordinary
    in-root edits and return False. The predicate lives in
    ``validate_targets.is_external_edit_target`` so the incremental target
    resolver and the atomic batch share one definition."""
    return is_external_edit_target(root_resolved, rel)


def _apply_external_group(root_resolved: Path, rel: str, group: list[Edit],
                          cfg, task_text: str, *, backup: bool,
                          backup_dir: Path | None,
                          dry_run: bool) -> Result:
    """Apply one external file's edit blocks through the CAT_EXTERNAL_WRITE
    pipeline (WP-8521 BUG-015).

    Computes the proposed new content by applying the blocks in order against
    the existing external file (or building a creation), then routes it through
    `tools.write.apply_external_edit` -- the exact external-write authorization
    (strict resolve, host denylist, secret scan, scrubbed diff, taint gate,
    diff-gated broker) + preimage backup + atomic write. The absolute path is
    never coerced into the project and never bypasses external security.
    """
    # Refuse a binary asset extension: a text edit can never produce one.
    # B8: an asset this run already produced with `generate_image` is
    # already correct, so a text block for it is a no-op skip, not a refusal.
    generated = getattr(cfg, "_task_generated_images", None) or ()
    skip = generated_asset_text_skip(rel, generated)
    if skip:
        return Result(True, rel, skip)
    refusal = binary_asset_text_refusal(rel)
    if refusal:
        return Result(False, rel, refusal)

    # Resolve strictly up front, so a symlink/junction escape is refused before
    # any content is read or written.
    try:
        resolved, _matched = security.resolve_external_write_path(
            root_resolved, rel, approved_roots=())
    except security.SecurityError as exc:
        return Result(False, rel, f"refused: {exc}")

    if resolved.is_dir():
        return Result(False, rel, "this path is a directory, not a file")

    # Protected configuration is refused outright even with a live broker
    # (--protect-config); no read/preimage or approval path may expose it.
    try:
        from .. import isolation as _isolation
        protected_refusal = _isolation.protected_write_refusal(
            resolved, verb="edit")
        if protected_refusal:
            return Result(False, rel, protected_refusal)
    except Exception:
        pass

    # Defense in depth: with no broker to ask, a host-denylisted target is
    # refused here, BEFORE the file is opened for the preimage read.
    if not security.permission_broker_active():
        host_denied, host_reason = security.is_host_denylisted(resolved)
        if host_denied:
            return Result(False, rel, (
                f"ERROR: refusing external edit to a protected system path "
                f"({host_reason}). Editing outside the project root needs "
                "interactive approval, and this path can never be "
                "Always-Allowed."))

    # Read the existing external file (a missing target is a creation).
    original = ""
    existed = False
    style = None
    if resolved.is_file() and not resolved.is_symlink() \
            and not security.is_junction_or_reparse(resolved):
        existed = True
        if fileio.is_git_lfs_pointer(resolved):
            return Result(False, rel, fileio.git_lfs_pointer_refusal(rel))
        try:
            original, style = fileio.read(resolved, errors="replace")
        except OSError as exc:
            return Result(False, rel, f"could not read file: {exc}")

    if existed:
        outcome = apply_group(rel, resolved, group, original, style, cfg,
                              task_text)
        if outcome.result is not None:
            return outcome.result
        final = outcome.final
    else:
        creating = [e for e in group
                    if not e.search.strip() and not _is_anchored(e)]
        if len(creating) != len(group):
            return Result(False, rel,
                          "no edit matched: this external file does not exist "
                          "yet; to create it, emit exactly one empty-SEARCH "
                          "block for it")
        final = _creation_text(group)

    if final is None:
        return Result(False, rel, "could not compute the external file content")

    # Route the computed content through the exact external-write pipeline.
    from ..tools.write import apply_external_edit
    index = type("_ExtIndex", (), {"root": root_resolved})()
    info = apply_external_edit(index, cfg, rel, final, dry_run=dry_run)
    message = str(info.get("message") or "")
    if not info.get("ok"):
        if message == security.EXTERNAL_WRITE_DENIED_MESSAGE:
            # Keep the historical "outside project root" phrasing this path
            # used to emit (callers assert it), while still surfacing the
            # canonical denial.
            message = "refusing to edit outside project root: " + message
        # A denied edit never applied: return no diff/preimage content, so a
        # refused external file's bytes cannot leak back to the model.
        return Result(False, rel, message)
    diff = security.scrub(_unified_diff(original, final,
                                        f"a/{rel}", f"b/{rel}"))
    sha = hashlib.sha256(original.encode("utf-8")).hexdigest() \
        if original else ""
    return Result(True, rel, message, diff, original, final, sha)


def apply_edits(root: Path, edits: list[Edit], backup: bool = True,
                dry_run: bool = False, backup_dir: Path | None = None,
                cfg=None, allowlist: set[str] | None = None,
                allow_whole_file: bool = False) -> list[Result]:
    """Apply a list of Edits, grouped by file.

    Each path's blocks are applied IN ORDER against the evolving text, the
    result is validated (Python via ast, tree-sitter languages via
    chunker_ts), and then written (with a byte-exact backup of the original)
    or, in dry-run mode, only diffed. One cumulative Result is returned per
    file. An empty SEARCH against a missing file creates it. Paths outside
    `root` are refused. A `delete=True` Edit backs its file up, then unlinks
    it (Result.deleted); secret/credential paths and directories are refused.

    `cfg` enables approximate anchoring (`fuzzy_match`) and rename pairing
    (`allow_rename`); without it matching is exact-only.

    `allowlist`, when given, is a set of normalised (lowercased, no leading
    ./) paths the task may modify. Creating a new file is always allowed;
    editing, moving or deleting an EXISTING file outside the set is refused
    before any pairing, so a blocked rename source cannot be moved away.

    Backups go to `backup_dir` (a snapshot under .pedacito/backups/); an
    existing copy there is never overwritten, so the snapshot holds each
    file's state before the run's FIRST change. Without `backup_dir`, a
    `<file>.bak` is written beside the source.
    """
    results: list[Result] = []
    # Blocks stay unmerged: rename detection and sequential application both
    # need the raw blocks, and gluing several SEARCH bodies together yields a
    # needle that appears nowhere in the file.
    groups: dict[str, list[Edit]] = {}
    for e in edits:
        groups.setdefault(e.file, []).append(e)

    root_resolved = Path(root).resolve()
    task_text = str(getattr(cfg, "_task_text", "") or "")
    policy = getattr(cfg, "policy", None)

    # ---- R13-010: project-prefixed / absolute paths that miss ----------------
    # Applied before every gate below so a policy/allowlist/protected-path
    # decision is made against the real (canonical) project path.
    if groups:
        groups = _reattach_existing_paths(groups, root_resolved)

    # ---- malformed prose/placeholder paths (R1-NEW-D) ----------------------
    # Reject an explanatory label in the file field BEFORE policy/staging or
    # any mkdir/write, so it can never create `N/A (applies to ...)` on disk.
    for rel in list(groups):
        refusal = malformed_write_path_refusal(rel, verb="write")
        if refusal:
            results.append(Result(False, rel, refusal))
            del groups[rel]

    # ---- explicit task-scoped permission denials ---------------------------
    # A human denial of a mutating escalation for a path is terminal for
    # this task. Answer-phase edit blocks (and the atomic/structured edit
    # engines) must not bypass the denied gate and report applied:True
    # (R13-F3).
    for rel in list(groups):
        denial = security.permission_denial_for(
            cfg, action="edit", target=rel, root=root_resolved)
        if denial:
            results.append(Result(False, rel, denial))
            del groups[rel]

    # ---- unified policy engine (WP-4005) -----------------------------------
    try:
        from .. import policy as policy_mod
        for rel in list(groups):
            d = policy_mod.enforce(cfg, "write", rel, root=root_resolved)
            if d is not None and d.decision == "deny":
                results.append(Result(
                    False, rel,
                    f"denied by policy ({d.matched_rule}): {d.reason}"))
                del groups[rel]
                continue
            # A `taint:quarantined` `"ask"` must never be silently allowed:
            # prompt the live broker, else fail closed (ARCH-05 / WP-9001a).
            refusal = security.resolve_quarantine_ask(d, "write", rel)
            if refusal:
                results.append(Result(False, rel, refusal))
                del groups[rel]
    except Exception as exc:
        # FAIL CLOSED: a policy evaluation error must never read as "allowed";
        # every remaining edit is refused rather than applied un-gated.
        for rel in list(groups):
            results.append(Result(
                False, rel,
                f"denied by policy: policy evaluation error: {exc}"))
        groups.clear()

    # ---- protected paths (.git/, .pedacito/, the plan file, config) --------
    for rel in list(groups):
        why = safety.is_protected(rel, cfg)
        if why:
            results.append(Result(False, rel, f"refused: {why}"))
            del groups[rel]

    # ---- Git-LFS pointer non-corruption guard (W024) -----------------------
    # A pointer file is metadata, not editable text: rewriting it corrupts
    # the real asset reference. Refuse edit/delete with `git lfs` guidance.
    for rel in list(groups):
        path = resolve_inside(root_resolved, rel)
        if path is not None and path.is_file() \
                and fileio.is_git_lfs_pointer(path):
            results.append(Result(
                False, rel, fileio.git_lfs_pointer_refusal(rel)))
            del groups[rel]

    # ---- opt-in write allowlist --------------------------------------------
    # With `allowlist`, an EXISTING file may only be edited, moved or deleted
    # when its normalised path is in the set (the task title named it or the
    # lookup phase read it); creating new files is always allowed. Blocked
    # paths are refused here, before rename pairing, so a blocked source can
    # never be moved away by its pair.
    if allowlist is not None:
        case_sensitive = fileio.is_path_case_sensitive(root_resolved)
        allowed = {fileio.path_key(p, case_sensitive=case_sensitive) for p in allowlist}
        for rel in list(groups):
            key = fileio.path_key(rel, case_sensitive=case_sensitive)
            if key in allowed:
                continue
            path = resolve_inside(root_resolved, rel)
            if path is not None and path.is_file():
                results.append(Result(
                    False, rel,
                    "blocked by the write allowlist (auto_allowlist): this "
                    "task never read this file and its title does not name "
                    "it, so it may not be modified; creating new files is "
                    "still allowed"))
                del groups[rel]

    # ---- negative file scope + git merge conflicts (shared with answer.py) --
    # ARCH-17: the "do not modify <path>" / "do not modify any existing file"
    # constraints and the mid-merge refusal gate EVERY edit entry point, not
    # just the ordinary answer path. A dry run filters the negative scope the
    # same way (so a preflight sees exactly what the write would refuse); the
    # merge-conflict refusal is apply-only (a review still shows the proposal).
    deny_paths, forbids_existing, exempt_paths = negative_file_scope(task_text)
    if deny_paths or forbids_existing:
        created = set(getattr(cfg, "_task_created_keys", None) or ()) \
            if cfg is not None else set()
        for rel in list(groups):
            refusal = forbidden_target_refusal(
                root_resolved, rel, deny_paths, forbids_existing, created,
                exempt_paths)
            if refusal:
                results.append(Result(False, rel, refusal))
                del groups[rel]
    if not dry_run:
        for rel in list(groups):
            refusal = merge_conflict_refusal(root_resolved, rel)
            if refusal:
                results.append(Result(False, rel, refusal))
                del groups[rel]

    # ---- whole-file deletions ----------------------------------------------
    # DELETE blocks split out AFTER the protected/allowlist gates (a refused
    # path stays refused) but BEFORE rename pairing: a deletion is never a
    # rename half and never creation text. They apply inside the batch's try
    # below, so a mid-batch OSError rolls them back like every other mutation.
    delete_groups: dict[str, list[Edit]] = {}
    for rel in list(groups):
        deletes = [e for e in groups[rel] if e.delete]
        if not deletes:
            continue
        delete_groups[rel] = deletes
        rest = [e for e in groups[rel] if not e.delete]
        if rest:
            groups[rel] = rest
        else:
            del groups[rel]

    # ---- binary asset guard (BUG-014) --------------------------------------
    # A non-delete text edit can never legitimately produce a binary asset: a
    # model writing "placeholder text" into a .png/.wasm/.pdf corrupts the
    # asset. Refuse creation AND modification of any such path, leaving the
    # filesystem untouched. Deletes were already split out above, so an
    # explicit `DELETE_FILE` on a binary asset can still be policy-checked.
    # B8: a binary path `generate_image` already wrote in THIS run is not
    # refused and not rewritten -- the bytes are correct, so the block is a
    # satisfied no-op (an informational Result, never a failure).
    generated = getattr(cfg, "_task_generated_images", None) or ()
    for rel in list(groups):
        skip = generated_asset_text_skip(rel, generated)
        if skip:
            results.append(Result(True, rel, skip))
            del groups[rel]
            continue
        refusal = binary_asset_text_refusal(rel)
        if refusal:
            results.append(Result(False, rel, refusal))
            del groups[rel]

    # ---- external absolute paths (WP-8521 BUG-015) -------------------------
    # An edit whose explicit `file` path is an absolute/`~` path OUTSIDE the
    # root is an external edit: route it through the CAT_EXTERNAL_WRITE
    # pipeline instead of coercing it into a project path or refusing it as a
    # bare "outside project root". Each external group is applied (and backed
    # up / written) independently of the in-root batch.
    for rel in list(groups):
        if not _external_edit_rel(root_resolved, rel):
            continue
        results.append(_apply_external_group(
            root_resolved, rel, groups[rel], cfg, task_text,
            backup=backup, backup_dir=backup_dir, dry_run=dry_run))
        del groups[rel]

    # ---- rename detection --------------------------------------------------
    renames, by_file, orphan_placeholders = classify_renames(
        groups, root_resolved, cfg)
    for old, new in list(renames.items()):
        if new not in by_file:
            continue
        denial = security.permission_denial_for(
            cfg, action="rename", target=old, root=root_resolved)
        if denial:
            results.append(Result(False, old, denial))
            del by_file[new]

    # ---- unexpected target substitution / creation authorization (R15-F2) --
    # Creating new files is normally allowed, but a new path that substitutes
    # an existing intended file (e.g. `project/conventions/greet.py` while
    # `greet.py` is the task target) must not silently persist under a broad
    # write grant: it needs explicit authorization for the exact target.
    rename_dests = set(renames.values())
    for rel in list(by_file):
        if rel in rename_dests:
            continue
        path = resolve_inside(root_resolved, rel)
        if path is None:
            continue
        refusal = security.unexpected_creation_refusal(
            cfg, root_resolved, rel, verb="edit", exists=path.is_file())
        if refusal:
            results.append(Result(False, rel, refusal))
            del by_file[rel]

    results_before = len(results)   # rollback truncates Results back to here
    undo: list = []                 # (rel, restore-fn) for EVERY mutation below

    def _reverter(p: Path, data: bytes | None):
        """Undo closure: put `p` back exactly as it was before a mutation --
        rewrite the captured bytes, or remove a file that did not exist."""
        def _undo():
            if data is None:
                if p.is_file():
                    p.unlink()
            else:
                # Atomic replace: the failed write already moved `p` onto a
                # fresh inode, but a revert must still never mutate bytes in
                # place (a user or the ratchet may link that inode).
                fileio.write_bytes(p, data)
        return _undo

    def _finish(rel: str, path: Path, original: str | None, text: str, style,
                note: str, fuzzy: bool = False,
                renames_from: tuple[str, ...] = (),
                whole_file: bool = False) -> Result:
        """Validate, diff, back up, and write one finished file's content."""
        # Rename sources move their REAL bytes into the new path; the model's
        # creation REPLACE was only a placeholder. `moved_original` is what the
        # review diffs against and pins by sha (for a pure creation, "").
        moved_original = original or ""
        if renames_from:
            texts = []
            movable = []
            for old in renames_from:
                try:
                    otext, _ = fileio.read(root_resolved / old, errors="strict")
                except (OSError, UnicodeDecodeError):
                    continue     # unreadable or binary: left untouched
                texts.append(otext)
                movable.append(old)
            renames_from = tuple(movable)
            if texts:
                moved_original = texts[0]
                if len(texts) > 1:
                    note += (" [multiple rename sources; the first's contents "
                             "were moved -- the others are backed up and "
                             "removed, merge them manually]")
                if original is not None:      # existing target: append, never clobber
                    base = original.rstrip("\n")
                    add = "\n".join(t.rstrip("\n") for t in texts)
                    text = base + "\n" + add + "\n"
                else:                         # pure creation: placeholder + moved bytes
                    ph = text.strip()
                    body = texts[0].rstrip("\n")
                    if ph:
                        text = _placeholder_comment(ph, path.suffix.lower()) \
                               + body + "\n"
                    else:
                        text = body + "\n"
                    moved_original = ""       # nothing existed at the target
                note += f" [{len(text.splitlines())} line(s) in the final file]"

        # Validate the FINAL text, after the moved bytes are folded in.
        err, ts_unavailable = syntax_check(path, text)
        if ts_unavailable:
            note += (" [syntax gate skipped: tree-sitter grammar unavailable "
                     "offline]")
        if err and original is not None and _validate(path, original):
            # The file did not parse before this edit either; refusing would
            # lock a broken file in that state forever. Apply with a warning.
            err = None
            note += (" [WARNING: this file does not parse -- it did not "
                     "before this edit either, so the edit was applied "
                     "anyway; finish fixing its syntax before relying on it]")
        if err:
            verb = "creation aborted" if original is None else "not written"
            return Result(False, rel, f"edit produced {err}; {verb}",
                          fuzzy=fuzzy)

        diff = _unified_diff(
            moved_original, text, f"a/{rel}", f"b/{rel}")
        sha = hashlib.sha256(moved_original.encode("utf-8")).hexdigest()
        if dry_run:
            return Result(True, rel, note + " (dry run)", diff, moved_original,
                          text, sha, fuzzy=fuzzy, renames_from=renames_from,
                          whole_file=whole_file)

        def _backup(src: Path, old_rel: str) -> None:
            if backup_dir is not None:
                fileio.backup_copy(src, backup_dir / old_rel)
            else:
                fileio.backup_copy(src, src.with_suffix(src.suffix + ".bak"),
                                   keep_existing=False)

        if backup and original is not None:
            _backup(path, rel)
        elif backup and original is None and backup_dir is not None:
            fileio.note_created(backup_dir, rel)

        # Sources are backed up under their OLD path so a snapshot restores a
        # rename by moving files back.
        for old in renames_from:
            opath = root_resolved / old
            try:
                if backup:
                    _backup(opath, old)
                _pre = opath.read_bytes() if opath.is_file() else None
                opath.unlink()
                if _pre is not None:
                    undo.append((old, _reverter(opath, _pre)))
            except FileNotFoundError:
                pass

        path.parent.mkdir(parents=True, exist_ok=True)
        _pre = path.read_bytes() if path.is_file() else None
        fileio.write(path, text, style)
        undo.append((rel, _reverter(path, _pre)))
        return Result(True, rel, note, diff, moved_original, text, sha,
                      fuzzy=fuzzy, renames_from=renames_from,
                      whole_file=whole_file)

    try:
        # Deletions run first: a later edit block for the same path then fails
        # with "does not exist" instead of silently resurrecting the file.
        for rel in delete_groups:
            # WP-8101: a whole-file deletion is its own `delete` capability, not
            # a `write` -- enforce it through the same unified policy engine the
            # write/edit path uses, so a `delete` deny rule (or a read-only
            # sandbox ceiling) refuses it before the file is unlinked.
            try:
                from .. import policy as policy_mod
                d = policy_mod.enforce(cfg, "delete", rel, root=root_resolved)
            except Exception as exc:
                results.append(Result(
                    False, rel,
                    f"denied by policy: policy evaluation error: {exc}"))
                continue
            if d is not None and d.decision == "deny":
                results.append(Result(
                    False, rel,
                    f"denied by policy ({d.matched_rule}): {d.reason}"))
                continue
            # A `taint:quarantined` `"ask"` must never be silently allowed
            # (ARCH-05 / WP-9001a): prompt the live broker, else fail closed.
            refusal = security.resolve_quarantine_ask(d, "delete", rel)
            if refusal:
                results.append(Result(False, rel, refusal))
                continue
            try:
                path = security.resolve_safe_path(root_resolved, rel)
            except security.SecurityError as e:
                results.append(Result(False, rel, f"refused: {e}"))
                continue
            allowed, sensitive_error = security.check_sensitive_write(
                root_resolved, rel, action="delete", policy=policy)
            if not allowed:
                results.append(Result(False, rel,
                                      f"refused: {sensitive_error}"))
                continue
            if path.is_dir():
                results.append(Result(False, rel,
                                      "this path is a directory, not a file"))
                continue
            if not path.is_file():
                results.append(Result(
                    True, rel, "deleted: nothing to delete (already absent)"))
                continue
            pre = path.read_bytes()
            try:
                original, _sty = fileio.read(path, errors="replace")
            except OSError:
                original = ""
            diff = _unified_diff(
                original, "", f"a/{rel}", "/dev/null")
            sha = hashlib.sha256(original.encode("utf-8")).hexdigest()
            note = (f"deleted ({len(original.splitlines())} line(s)); backed "
                    "up first -- undo / `pedacito restore` brings it back")
            if dry_run:
                results.append(Result(True, rel, note + " (dry run)", diff,
                                      original, "", sha, deleted=True))
                continue
            if backup:
                if backup_dir is not None:
                    fileio.backup_copy(path, backup_dir / rel)
                else:
                    fileio.backup_copy(
                        path, path.with_suffix(path.suffix + ".bak"),
                        keep_existing=False)
            path.unlink()
            undo.append((rel, _reverter(path, pre)))
            results.append(Result(True, rel, note, diff, original, "", sha,
                                  deleted=True))

        for rel, group in by_file.items():
            path = resolve_inside(root_resolved, rel)
            if path is None:
                results.append(Result(False, rel, "refusing to edit outside project root"))
                continue
            allowed, sensitive_error = security.check_sensitive_write(
                root_resolved, rel, action="edit", policy=policy)
            if not allowed:
                results.append(Result(False, rel,
                                      f"refused: {sensitive_error}"))
                continue
            # D10: a rename's SOURCE is as sensitive as its destination; the
            # target group carries the source paths that `_finish` unlinks.
            blocked_source = ""
            for old in (o for o, new in renames.items()
                        if new == rel and o != rel):
                src_allowed, src_error = security.check_sensitive_write(
                    root_resolved, old, action="rename", policy=policy)
                if not src_allowed:
                    blocked_source = src_error
                    break
            if blocked_source:
                results.append(Result(False, rel,
                                      f"refused: {blocked_source}"))
                continue
            if path.is_dir():
                results.append(Result(False, rel, "this path is a directory, not a file"))
                continue

            if rel in orphan_placeholders:
                results.append(Result(False, rel, _ORPHAN_CREATE_MSG))
                continue
            if orphan_placeholders and all(not e.replace.strip() for e in group) \
                    and any(e.search.strip() for e in group):
                # The other half of a refused placeholder pair: applying it would
                # delete lines from the live source with no destination written.
                results.append(Result(
                    False, rel,
                    "not applying this clearing block: it looks like the other "
                    "half of a rename whose new path was refused (placeholder "
                    "creation with no matching source). Emit the rename pair "
                    "again with both blocks -- the old path's SEARCH quoting a "
                    "few real lines, the new path's SEARCH empty."))
                continue

            # A rename source equal to the target itself would read the placeholder
            # back as "moved content" and delete it.
            srcs = tuple(o for o, n in renames.items() if n == rel and o != rel)

            # A group of only empty-SEARCH blocks is a creation or an overwrite
            # (a path can be both a rename source and a creation target). Anchored
            # blocks are line replacements and never part of this path.
            creating = [e for e in group
                        if not e.search.strip() and not _is_anchored(e)]
            if creating and len(creating) == len(group):
                original = None
                style = None
                if path.is_file():
                    original, style = fileio.read(path, errors="replace")
                if original is None and not _plausible_new_path(rel):
                    results.append(Result(
                        False, rel,
                        "refusing to create this file: its name looks like a "
                        "copied source line, not a project path"))
                    continue
                text = _creation_text(group)
                # BUG-008: an empty/whitespace-only SEARCH against an EXISTING
                # non-empty file is not a safe whole-file rewrite. A small model
                # emits this shape to "add" a new suite and the harness used to
                # apply it as a whole-file replacement (or, in the append-shaped
                # case, re-write the file with its own content again), silently
                # duplicating the file. A brand-new or empty file still creates
                # cleanly; an existing file must anchor on real lines. Blocks the
                # caller computed itself (exact/whole_file) still pass: those are
                # validated whole-file replacements, not a model's empty-SEARCH.
                # A whitespace-only REPLACE (a wipe) is left to the wipe veto,
                # whose message says exactly what to do.
                if (original is not None and original.strip() and text.strip()
                        and not srcs
                        and not allow_whole_file
                        and not any(e.exact or e.whole_file for e in creating)):
                    results.append(Result(
                        False, rel,
                        "refusing an empty-SEARCH block against an existing "
                        "non-empty file: there is nothing to match, so this "
                        "would overwrite (or duplicate) the whole file. Quote "
                        "the lines to replace in SEARCH, or anchor the block "
                        "with `--- FILE: <path> LINES <start>-<end>` (or "
                        "`SYMBOL <name>`) and put the full replacement text "
                        "in REPLACE."))
                    continue
                if original is not None and original == text and not srcs:
                    results.append(Result(
                        False, rel,
                        "no-op edit block: file already exists with identical "
                        "contents"))
                    continue
                note = f"created with {len(text.splitlines())} line(s)"
                if original is not None:
                    note = f"replaced contents ({len(original.splitlines())} -> {len(text.splitlines())} line(s))"
                # Claim only sources that still exist at apply time.
                srcs_now = tuple(o for o in srcs if (root_resolved / o).is_file())
                gone = [o for o in srcs if o not in srcs_now]
                trusted_span = any(
                    getattr(e, "span_verified", False) for e in creating)
                if original is not None and not srcs_now and not trusted_span:
                    # Overwriting an existing file with model-composed whole-file
                    # content is the edit-path twin of the `write` action, so it
                    # gets the same fragment guard (a window re-quote from a
                    # partial read would silently erase the rest of the file).
                    # A rename target is exempt: its real content arrives from
                    # the moved source, not from the REPLACE text. A verified
                    # revision-bound span is also exempt: it is an intentional
                    # minimal deletion/replacement, not a partial-read rewrite.
                    refusal = fragment_refusal(rel, original, text, task=task_text)
                    if refusal:
                        results.append(Result(False, rel, refusal))
                        continue
                if srcs_now:
                    note += (" -- renamed from " + ", ".join(srcs_now) +
                             " (the moved contents are appended after the new "
                             "text; the old paths are removed)")
                if gone:
                    note += (" [already absent, nothing to move: " +
                             ", ".join(gone) + "]")
                results.append(_finish(rel, path, original, text, style, note,
                                       renames_from=srcs_now,
                                       whole_file=original is not None
                                       and not srcs_now))
                continue

            if not path.exists():
                # A missing file can only be created by empty-SEARCH blocks; a
                # mix with real searches is a failed edit against a file that is
                # not in the tree. The message must say so: "file not found"
                # alone invites the model to answer by renaming files.
                hint = ""
                if path.parent.is_dir():
                    try:
                        near = sorted(p.name for p in path.parent.iterdir()
                                      if p.is_file())[:8]
                    except OSError:
                        near = []
                    if near:
                        hint = f" Files here: {', '.join(near)}."
                results.append(Result(
                    False, rel,
                    "no edit matched: this path does not exist yet. To CREATE "
                    "the file, emit exactly one block for it with an EMPTY "
                    "SEARCH section (between <<<<<<< SEARCH and =======). "
                    "To RENAME a file into this path, also emit a block for "
                    "the old path whose SEARCH is its entire content and "
                    "whose REPLACE is empty -- Pedacito will move the real "
                    "contents and remove the old file." + hint))
                continue

            # The path's blocks apply IN ORDER, each anchored against the text the
            # previous one produced; the file is written (or refused) once at the end.
            try:
                original, style = fileio.read(path, errors="strict")
            except UnicodeDecodeError:
                results.append(Result(False, rel, "file is not valid UTF-8; "
                                      "refusing to edit it as text"))
                continue
            except OSError as e:
                results.append(Result(False, rel, f"could not read file: {e}"))
                continue

            outcome = apply_group(rel, path, group, original, style, cfg,
                                  task_text)
            if outcome.result is not None:
                results.append(outcome.result)
                continue
            results.append(_finish(rel, path, original, outcome.final, style,
                                   outcome.note, fuzzy=outcome.fuzzy,
                                   whole_file=outcome.whole_file))

    except OSError as exc:
        # all-or-nothing batch: without this, a disk or permission failure
        # mid-write left the files already written changed while the rest of
        # the batch never ran -- a half-applied working tree. Undo every
        # mutation this call made (newest first), then report ONE failed
        # Result: the per-file outcomes above no longer describe the tree.
        del results[results_before:]
        total, undone = len(undo), 0
        for _desc, fn in reversed(undo):
            try:
                fn()
                undone += 1
            except OSError:
                pass
        undo.clear()
        msg = (f"write batch failed: {exc}; rolled back {undone} of {total} "
               "file mutation(s) to their pre-batch state")
        if undone != total:
            msg += (f"; {total - undone} could not be restored -- run "
                    "`pedacito restore`")
        results.append(Result(False, "*", msg))

    return results


# --------------------------------------------------------------------------
# Staged atomic batch (WP-4105C)
# --------------------------------------------------------------------------
def _backup_one(src: Path, rel: str, backup_dir: Path | None) -> None:
    """Back up `src`'s exact bytes before an atomic write/delete, matching the
    ordinary `apply_edits` snapshot behaviour (first copy per run wins)."""
    if backup_dir is not None:
        fileio.backup_copy(src, backup_dir / rel)
    else:
        fileio.backup_copy(src, src.with_suffix(src.suffix + ".bak"),
                           keep_existing=False)


def _sha256_text(data: bytes) -> str:
    """The SHA-256 of ``data`` as LF-normalised, BOM-stripped text.

    This is the exact normalisation ``apply_edits`` records in ``Result.sha``
    (``sha256(moved_original.encode())``), so an on-disk CRLF/BOM/UTF-16 file
    hashes to the same digest its preview carried. Used to verify a
    preview/preimage against raw bytes without ever mistaking a Windows
    CRLF/BOM/UTF-16LE file for a stale one (ARCH-02, R6-NEW-03).
    """
    enc, _bom, payload = fileio._detect_bom_encoding(data)
    text = payload.decode(enc, "replace")
    if text.startswith(fileio.BOM):
        text = text[1:]
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def apply_edits_atomic(root: Path, edits: list[Edit], *, backup: bool = True,
                       backup_dir: Path | None = None, cfg=None,
                       allowlist: set[str] | None = None,
                       expected_sha256: dict[str, str] | None = None,
                       allow_whole_file: bool = False
                       ) -> list[Result]:
    """Staged all-or-nothing multi-file edit transaction (WP-4105C).

    The atomic contract, distinct from the per-file legacy apply:

    * every candidate is validated (policy, protected/sensitive paths,
      allowlist, rename pairing, fragment/wipe guards, syntax) against the
      current tree BEFORE anything is written;
    * the preimages of every affected file are snapshotted to a durable WAL
      (``journal.begin_atomic``) before the first write;
    * preimage hashes are re-verified just before commit, so a file changed
      underneath the batch aborts it;
    * an in-process write failure rolls back every file already written;
    * a crash mid-commit is recovered on the next run by
      ``journal.recover_atomic`` (restore preimages / remove creations), not
      by instantaneous filesystem-wide atomic visibility.

    Returns results shaped like :func:`apply_edits`: on any preflight failure,
    the failed results plus one "held" result per clean file (nothing was
    written). ``cfg.atomic_edits`` semantics (explicit value vs tier default)
    are resolved by :func:`config.atomic_edits_enabled`, not here.

    ``expected_sha256`` optionally pins the raw bytes each project-relative
    path must still have before commit, so an engine that previewed a file can
    refuse a stale apply even when a later search/replace would still match.
    """
    from .. import journal as journal_mod

    root = Path(root)
    root_resolved = root.resolve()

    # WP-9003 (ARCH-02): hold the per-root cross-process atomic lock across the
    # entire recover -> validate -> prepare -> commit -> finish sequence so two
    # concurrent threads or processes can never roll back each other's in-flight
    # transaction mid-commit.
    from ..steering import ControlInbox
    inbox = getattr(cfg, "_steer", None)
    if isinstance(inbox, ControlInbox):
        inbox.checkpoint()
    with journal_mod._atomic_lock(root_resolved):
        results = _apply_edits_atomic_locked(
            root, root_resolved, edits, backup=backup, backup_dir=backup_dir,
            cfg=cfg, allowlist=allowlist, expected_sha256=expected_sha256,
            allow_whole_file=allow_whole_file, journal_mod=journal_mod)
    # Park outside the WAL lock; preserve committed results on Stop.
    if isinstance(inbox, ControlInbox):
        from ..llm import CancelledError
        try:
            inbox.checkpoint()
        except CancelledError:
            pass
    return results


def _apply_edits_atomic_locked(
        root: Path, root_resolved: Path, edits: list[Edit], *,
        backup: bool, backup_dir: Path | None, cfg,
        allowlist: set[str] | None,
        expected_sha256: dict[str, str] | None,
        allow_whole_file: bool,
        journal_mod) -> list[Result]:
    # A crashed previous run may have left a "prepared" transaction mid-commit:
    # roll it back before staging anything new.
    try:
        journal_mod.recover_atomic(root_resolved)
    except OSError:
        pass

    # An external edit target (an explicit absolute/`~` path outside the root)
    # routes through the independent CAT_EXTERNAL_WRITE pipeline -- its own
    # preimage backup, diff-gated approval, and atomic write -- so it can never
    # join the in-root WAL transaction, which resolves preimages with
    # ``security.resolve_safe_path`` and would refuse an external path as
    # "path escapes the project root" (R-502). Split them out and apply them
    # through the ordinary external coordinator instead.
    external_edits = [e for e in edits
                      if is_external_edit_target(root_resolved, e.file)]

    # Preflight: validate every candidate, writing nothing (an external target
    # dry-runs through the CAT_EXTERNAL_WRITE pipeline without prompting).
    dry = apply_edits(root, edits, backup=False, dry_run=True, cfg=cfg,
                      allowlist=allowlist, allow_whole_file=allow_whole_file)
    bad = [r for r in dry if not r.ok]
    if bad:
        held = [Result(False, r.file,
                       "not written: atomic_edits is on and another file's "
                       "edit failed; fix that one and resend ALL the blocks")
                for r in dry if r.ok]
        return bad + held

    case_sensitive = fileio.is_path_case_sensitive(root_resolved)

    # Build the in-root commit plan from the clean dry run, EXCLUDING external
    # targets (they are applied through the external pipeline below). A no-op
    # result (empty sha) changes nothing; a rename folds its sources into the
    # target's deletion set.
    write_rels: dict[str, str] = {}
    delete_rels: set[str] = set()
    external_dry: dict[str, Result] = {}
    for r in dry:
        if is_external_edit_target(root_resolved, r.file):
            external_dry[fileio.path_key(r.file, case_sensitive=case_sensitive)] = r
            continue
        if not r.sha:
            continue
        if r.deleted:
            delete_rels.add(r.file)
            continue
        write_rels[r.file] = r.after
        delete_rels.update(r.renames_from)

    # ARCH-17: refuse an atomic commit that would bury unresolved git merge
    # conflicts. The preflight dry run above intentionally does NOT run the
    # apply-only merge-conflict gate (a review still shows the proposal), so it
    # is enforced here, before any preimage is read or written.
    for rel in sorted(set(write_rels) | delete_rels):
        refusal = merge_conflict_refusal(root_resolved, rel)
        if refusal:
            return [Result(False, rel, refusal)]

    # Read the preimage bytes of every existing affected file; new files are
    # recorded as creations so recovery can remove them.
    preimages: dict[str, bytes] = {}
    created: list[str] = []
    for rel in sorted(set(write_rels) | delete_rels):
        try:
            path = security.resolve_safe_path(root_resolved, rel)
        except security.SecurityError as exc:
            return [Result(False, rel, f"refused: {exc}")]
        if path.is_file():
            preimages[rel] = path.read_bytes()
        elif rel in write_rels:
            created.append(rel)

    dry_by_key = {fileio.path_key(r.file, case_sensitive=case_sensitive): r for r in dry}

    # A caller that previewed bytes can pin them: refuse a stale apply before
    # the durable transaction record is even created.  Accept a match against
    # EITHER the raw on-disk bytes SHA-256 OR the LF-normalised, BOM-stripped
    # text SHA-256 (the digest `apply_edits` recorded in `Result.sha`), so a
    # Windows CRLF/BOM file never deterministically aborts as "stale"
    # (ARCH-02).
    if expected_sha256:
        preimages_by_key = {
            fileio.path_key(k, case_sensitive=case_sensitive): v
            for k, v in preimages.items()
        }
        for rel, wanted in expected_sha256.items():
            data = preimages.get(rel)
            if data is None:
                data = preimages_by_key.get(
                    fileio.path_key(rel, case_sensitive=case_sensitive))
            wanted = str(wanted)
            if data is None:
                return [Result(False, rel,
                               "atomic batch aborted: this file changed after "
                               "the preview; nothing was written")]
            if hashlib.sha256(data).hexdigest() != wanted \
                    and _sha256_text(data) != wanted:
                return [Result(False, rel,
                               "atomic batch aborted: this file changed after "
                               "the preview; nothing was written")]

    # Close the TOCTOU gap between the dry-run preview and the preimage capture:
    # a non-rename file whose bytes drifted between the two must abort before
    # the durable transaction record is even created. Renames fold source text
    # into `Result.before`, so their target's raw preimage never matches the
    # preview and is skipped here.
    for rel in sorted(set(write_rels) | delete_rels):
        dr = dry_by_key.get(fileio.path_key(rel, case_sensitive=case_sensitive))
        if dr is None or (getattr(dr, "renames_from", None) or ()):
            continue
        data = preimages.get(rel)
        want = getattr(dr, "sha", "") or ""
        if data is None or not want:
            continue
        if _sha256_text(data) != want \
                and hashlib.sha256(data).hexdigest() != want:
            return [Result(False, rel,
                           "atomic batch aborted: this file changed after the "
                           "preview; nothing was written")]

    # Snapshot + WAL durable before writes; a snapshot failure stops the batch.
    try:
        txn = journal_mod.begin_atomic(root_resolved, preimages, created)
    except OSError as exc:
        return [Result(False, "*",
                       f"atomic batch failed: could not snapshot preimages "
                       f"before writing ({exc}); nothing was written")]

    def _abort(rel: str, why: str) -> list[Result]:
        journal_mod.finish_atomic(root_resolved, txn.tx_id, "rolled_back")
        journal_mod.remove_atomic(root_resolved, txn.tx_id)
        return [Result(False, rel, why)]

    # Re-verify preimage hashes just before commit.
    for rel, data in preimages.items():
        try:
            path = security.resolve_safe_path(root_resolved, rel)
        except security.SecurityError as exc:
            return _abort(rel, f"atomic batch aborted: {exc}")
        if not path.is_file() or path.read_bytes() != data:
            return _abort(rel, "atomic batch aborted: this file changed on "
                               "disk after it was validated; resend the edit "
                               "blocks")

    # Apply external edit targets BEFORE committing any in-root writes and
    # BEFORE finalizing/removing the in-root WAL (P1-1): if an external edit is
    # denied or fails, no in-root file is touched, earlier external writes in
    # the batch are rolled back via external_backups, and the WAL is cleanly
    # rolled back and removed.
    ext_real: dict[str, Result] = {}
    ext_written = 0

    def _rollback_ext(count: int) -> None:
        if count <= 0:
            return
        try:
            from .. import external_backups
        except ImportError:
            return
        for _ in range(count):
            try:
                external_backups.undo_last_external_write(root_resolved)
            except Exception:
                break

    if external_edits:
        try:
            from .. import external_backups
            ext_before = len(external_backups.list_external_backups(root_resolved))
        except Exception:
            ext_before = 0
        ext_results = apply_edits(
            root, external_edits, backup=backup, dry_run=False,
            backup_dir=backup_dir, cfg=cfg, allowlist=allowlist,
            allow_whole_file=allow_whole_file)
        try:
            from .. import external_backups
            ext_after = len(external_backups.list_external_backups(root_resolved))
            ext_written = max(0, ext_after - ext_before)
        except Exception:
            ext_written = 0
        ext_failed = [r for r in ext_results if not r.ok]
        if ext_failed:
            _rollback_ext(ext_written)
            journal_mod.finish_atomic(root_resolved, txn.tx_id, "rolled_back")
            journal_mod.remove_atomic(root_resolved, txn.tx_id)
            failed_keys = {
                fileio.path_key(r.file, case_sensitive=case_sensitive)
                for r in ext_failed
            }
            held = [
                Result(
                    False, r.file,
                    "not written: atomic_edits is on and another file's "
                    "edit failed; fix that one and resend ALL the blocks",
                )
                for r in dry
                if fileio.path_key(r.file, case_sensitive=case_sensitive)
                not in failed_keys
            ]
            return ext_failed + held
        for r in ext_results:
            ext_real[fileio.path_key(r.file, case_sensitive=case_sensitive)] = r

    # Commit in-root writes/deletes, with an in-process rollback ledger.
    undo: list[tuple[str, bytes | None]] = []
    try:
        for rel in write_rels:
            after = write_rels[rel]
            data = preimages.get(rel)
            style = fileio.detect(data) if data is not None else fileio.TextStyle()
            path = security.resolve_safe_path(root_resolved, rel)
            existed = path.is_file()
            if backup and existed:
                _backup_one(path, rel, backup_dir)
            elif backup and not existed and backup_dir is not None:
                fileio.note_created(backup_dir, rel)
            pre = path.read_bytes() if existed else None
            path.parent.mkdir(parents=True, exist_ok=True)
            fileio.write(path, after, style)
            undo.append((rel, pre))
        for rel in sorted(delete_rels):
            if rel in write_rels:
                continue               # a target is never also a source
            path = security.resolve_safe_path(root_resolved, rel)
            if not path.is_file():
                continue
            if backup:
                _backup_one(path, rel, backup_dir)
            pre = path.read_bytes()
            path.unlink()
            undo.append((rel, pre))
    except (OSError, security.SecurityError) as exc:
        undone = 0
        for rel, pre in reversed(undo):
            try:
                path = security.resolve_safe_path(root_resolved, rel)
                if pre is None:
                    if path.is_file() or path.is_symlink():
                        path.unlink()
                else:
                    fileio.write_bytes(path, pre)
                undone += 1
            except (OSError, security.SecurityError):
                pass
        _rollback_ext(ext_written)
        if undone == len(undo):
            journal_mod.finish_atomic(root_resolved, txn.tx_id, "rolled_back")
            journal_mod.remove_atomic(root_resolved, txn.tx_id)
        else:
            # WP-9003 (ARCH-02): a partial rollback must KEEP the WAL record and
            # its preimages on disk (do NOT remove_atomic), so the exact bytes
            # that could not be restored stay recoverable.
            journal_mod.finish_atomic(root_resolved, txn.tx_id,
                                      "recovery_failed")
        msg = (f"write batch failed: {exc}; rolled back {undone} of "
               f"{len(undo)} file mutation(s) to their pre-batch state")
        if undone != len(undo):
            msg += (f"; {len(undo) - undone} could not be restored -- run "
                    "`pedacito restore`")
        return [Result(False, "*", msg)]

    journal_mod.finish_atomic(root_resolved, txn.tx_id, "committed")
    journal_mod.remove_atomic(root_resolved, txn.tx_id)

    # The dry-run already computed each in-root diff/before/after/sha; strip
    # the dry-run marker and return it as the applied result set. External
    # targets keep their real apply result.
    out: list[Result] = []
    for r in dry:
        key = fileio.path_key(r.file, case_sensitive=case_sensitive)
        if key in external_dry:
            real = ext_real.get(key)
            out.append(real if real is not None else r)
            continue
        if not r.sha:
            out.append(r)
            continue
        out.append(Result(r.ok, r.file, r.message.replace(" (dry run)", ""),
                          r.diff, r.before, r.after, r.sha, fuzzy=r.fuzzy,
                          renames_from=r.renames_from,
                          whole_file=r.whole_file, deleted=r.deleted))
    return out
