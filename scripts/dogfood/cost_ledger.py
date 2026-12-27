#!/usr/bin/env python3
"""Read-only cost ledger extractor for OpenCode session spend.

Reads ``~/.local/share/opencode/opencode.db`` through a SQLite read-only URI
(never writes or mutates the database) and emits compact per-session rows for
Plan 11 STATUS.md: model/provider, estimated cost USD, token counters
(input, cache read, cache write, output, reasoning), elapsed/active time where
timestamps are available, and title/scope.

Standard library only. Values are local rate-card estimates, not invoices.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

NOTE = (
    "Values are local rate-card estimates from the OpenCode session store; "
    "they are not provider invoices."
)
_TOKEN_KEYS = (
    ("input", "tokens_input"),
    ("cache_read", "tokens_cache_read"),
    ("cache_write", "tokens_cache_write"),
    ("output", "tokens_output"),
    ("reasoning", "tokens_reasoning"),
)
_COLUMNS = (
    "id", "project_id", "title", "directory", "scope", "model", "cost",
    "tokens_input", "tokens_output", "tokens_reasoning",
    "tokens_cache_read", "tokens_cache_write",
    "time_created", "time_updated", "time_busy", "time_idle",
    "time_suspended",
)


def default_db_path() -> Path:
    """Default OpenCode database path for the current user."""
    override = os.environ.get("OPENCODE_DB", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "share" / "opencode" / "opencode.db"


DEFAULT_DB_PATH = default_db_path()


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _to_ms(value: Any) -> float | None:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    # OpenCode's SQLite schema stores epoch milliseconds. Tolerate synthetic
    # fixtures/tools that write epoch seconds.
    if num < 1e11:
        num *= 1000.0
    return num


def _iso(ms: float | None) -> str:
    if ms is None:
        return ""
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat(
            timespec="seconds").replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return ""


def parse_since(value: Any) -> float | None:
    """Parse --since into epoch milliseconds (ISO date/datetime, epoch, 7d)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return _to_ms(value)
    raw = str(value).strip()
    if not raw:
        return None
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
        return _to_ms(float(raw))
    rel = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([smhdw])", raw.lower())
    if rel:
        amount = float(rel.group(1))
        unit = rel.group(2)
        seconds = {
            "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0, "w": 604800.0,
        }[unit]
        return (time.time() - amount * seconds) * 1000.0
    iso = raw
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso):
            dt = datetime.fromisoformat(iso).replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() * 1000.0
    except ValueError as exc:
        raise ValueError(
            f"invalid --since value {value!r}; use ISO date/datetime, epoch, "
            "or relative 7d/24h/30m") from exc


def _connect_readonly(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        pass
    return conn


def _parse_model(raw: Any) -> tuple[str, str, str]:
    if isinstance(raw, dict):
        obj = raw
    else:
        text = str(raw or "").strip()
        obj = {}
        if text:
            try:
                loaded = json.loads(text)
                if isinstance(loaded, dict):
                    obj = loaded
            except Exception:
                obj = {}
        if not obj:
            return text, "", ""
    model_id = str(obj.get("id") or obj.get("model")
                   or obj.get("name") or "").strip()
    provider = str(obj.get("providerID") or obj.get("provider")
                   or obj.get("provider_id") or "").strip()
    variant = str(obj.get("variant") or obj.get("thinking_level")
                  or "").strip()
    return model_id, provider, variant


def _assistant_active_ms(conn: sqlite3.Connection,
                         session_id: str) -> float:
    try:
        tables = {str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error:
        return 0.0
    if "session_message" not in tables:
        return 0.0
    try:
        rows = conn.execute(
            "SELECT data FROM session_message "
            "WHERE session_id = ? AND type = 'assistant'",
            (session_id,)).fetchall()
    except sqlite3.Error:
        return 0.0
    total_ms = 0.0
    for row in rows:
        try:
            data = json.loads(row[0] or "{}")
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        t = data.get("time") if isinstance(data.get("time"), dict) else {}
        created = _to_ms(t.get("created") or data.get("created"))
        completed = _to_ms(t.get("completed") or t.get("streamed")
                           or data.get("completed"))
        if created and completed and completed >= created:
            total_ms += completed - created
    return total_ms


def _session_row(conn: sqlite3.Connection,
                 row: sqlite3.Row) -> dict[str, Any]:
    def get(name: str, default: Any = None) -> Any:
        try:
            return row[name] if name in row.keys() else default
        except Exception:
            return default

    sid = str(get("id") or "")
    model_id, provider, variant = _parse_model(get("model"))
    try:
        cost = float(get("cost") or 0.0)
    except (TypeError, ValueError):
        cost = 0.0
    tokens = {}
    for label, col in _TOKEN_KEYS:
        try:
            tokens[label] = int(get(col) or 0)
        except (TypeError, ValueError):
            tokens[label] = 0
    created_ms = _to_ms(get("time_created"))
    updated_ms = _to_ms(get("time_updated"))
    elapsed_s = 0.0
    if created_ms and updated_ms and updated_ms >= created_ms:
        elapsed_s = (updated_ms - created_ms) / 1000.0
    active_ms = _assistant_active_ms(conn, sid) if sid else 0.0
    if active_ms > 0:
        active_s: float | None = active_ms / 1000.0
    elif elapsed_s > 0:
        active_s = elapsed_s
    else:
        active_s = None
    directory = str(get("directory") or "")
    scope = str(get("scope") or directory or get("project_id") or "")
    title = str(get("title") or "(untitled)")
    return {
        "id": sid,
        "session_id": sid,
        "title": title,
        "scope": scope,
        "directory": directory,
        "project_id": str(get("project_id") or ""),
        "model": model_id,
        "provider": provider,
        "variant": variant,
        "cost_usd": round(cost, 8),
        "tokens": tokens,
        "tokens_input": tokens["input"],
        "tokens_cache_read": tokens["cache_read"],
        "tokens_cache_write": tokens["cache_write"],
        "tokens_output": tokens["output"],
        "tokens_reasoning": tokens["reasoning"],
        "elapsed_s": round(elapsed_s, 3),
        "active_s": (round(active_s, 3) if active_s is not None else None),
        "created_at": _iso(created_ms),
        "updated_at": _iso(updated_ms),
        "updated_ms": updated_ms or 0.0,
    }


def extract_cost_ledger(db_path: Path | str | None = None, *,
                        session_ids: list[str] | tuple[str, ...] | None = None,
                        since: Any = None,
                        limit: int | None = 50) -> dict[str, Any]:
    """Read-only extraction of OpenCode session cost/token/time rows."""
    path = Path(db_path).expanduser() if db_path else default_db_path()
    result: dict[str, Any] = {
        "ok": False,
        "skipped": False,
        "error": "",
        "db": str(path),
        "note": NOTE,
        "generated_at": datetime.now(timezone.utc).isoformat(
            timespec="seconds").replace("+00:00", "Z"),
        "filters": {
            "session_ids": list(session_ids or []),
            "since": since,
            "limit": limit,
        },
        "totals": {},
        "sessions": [],
    }
    if not path.is_file():
        result["skipped"] = True
        result["error"] = f"opencode database not found: {path}"
        return result
    try:
        since_ms = parse_since(since)
    except ValueError as exc:
        result["error"] = str(exc)
        return result
    conn: sqlite3.Connection | None = None
    try:
        conn = _connect_readonly(path)
        tables = {str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "session_v2" not in tables:
            result["skipped"] = True
            result["error"] = (
                f"opencode database schema missing session_v2 table: {path}")
            return result
        cols = {str(r[1]) for r in conn.execute(
            "PRAGMA table_info(session_v2)")}
        if "id" not in cols:
            result["error"] = (
                f"session_v2 table has no id column: {path}")
            return result
        select_cols = [c for c in _COLUMNS if c in cols]
        where: list[str] = []
        params: list[Any] = []
        ids = [str(s).strip() for s in (session_ids or []) if str(s).strip()]
        if ids:
            where.append(f"id IN ({','.join('?' for _ in ids)})")
            params.extend(ids)
        sql = "SELECT " + ", ".join(select_cols) + " FROM session_v2"
        if where:
            sql += " WHERE " + " AND ".join(where)
        if "time_updated" in cols:
            sql += " ORDER BY COALESCE(time_updated, time_created, 0) DESC"
        rows = conn.execute(sql, params).fetchall()
        sessions: list[dict[str, Any]] = []
        for row in rows:
            item = _session_row(conn, row)
            if since_ms is not None and item.get("updated_ms", 0) < since_ms:
                continue
            sessions.append(item)
            if limit is not None and int(limit) > 0 and len(sessions) >= int(limit):
                break
        totals = {
            "sessions": len(sessions),
            "cost_usd": round(sum(float(s.get("cost_usd") or 0.0)
                                  for s in sessions), 8),
            "tokens": {label: sum(int((s.get("tokens") or {}).get(label) or 0)
                                  for s in sessions)
                       for label, _col in _TOKEN_KEYS},
            "elapsed_s": round(sum(float(s.get("elapsed_s") or 0.0)
                                   for s in sessions), 3),
            "active_s": round(sum(float(s.get("active_s") or 0.0)
                                  for s in sessions), 3),
        }
        for s in sessions:
            s.pop("updated_ms", None)
        result["sessions"] = sessions
        result["totals"] = totals
        result["ok"] = True
        return result
    except (sqlite3.Error, OSError) as exc:
        result["error"] = (
            f"cannot read opencode database {path} read-only: "
            f"{type(exc).__name__}: {exc}")
        return result
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _cell(value: Any, limit: int = 80) -> str:
    text = " ".join(str(value if value is not None else "").split())
    text = text.replace("|", "\\|")
    return text[:limit]


def render_markdown(result: dict[str, Any]) -> str:
    """Render a compact Markdown table suitable for Plan 11 STATUS.md."""
    lines: list[str] = [
        "# OpenCode cost ledger",
        "",
        f"> {result.get('note') or NOTE}",
        "",
    ]
    if not result.get("ok"):
        lines.append(f"_Extraction failed/skipped:_ {result.get('error') or 'unknown error'}")
        return "\n".join(lines) + "\n"
    filters = result.get("filters") or {}
    lines.append(
        f"Database: `{result.get('db')}` · sessions: {len(result.get('sessions') or [])}"
        + (f" · since: `{filters.get('since')}`" if filters.get("since") else "")
        + (f" · session filter: {len(filters.get('session_ids') or [])}"
           if filters.get("session_ids") else "")
    )
    lines.append("")
    lines.append(
        "| Session | Title | Scope | Model | Provider | Cost USD | Input | "
        "Cache Read | Cache Write | Output | Reasoning | Elapsed s | Active s |")
    lines.append("|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for s in result.get("sessions") or []:
        tokens = s.get("tokens") or {}
        active = s.get("active_s")
        lines.append(
            "| {sid} | {title} | {scope} | {model} | {provider} | "
            "${cost:.4f} | {inp} | {cr} | {cw} | {out} | {reason} | "
            "{elapsed:.1f} | {active} |".format(
                sid=_cell(s.get("session_id"), 48),
                title=_cell(s.get("title"), 60),
                scope=_cell(s.get("scope"), 60),
                model=_cell(s.get("model"), 48),
                provider=_cell(s.get("provider"), 24),
                cost=float(s.get("cost_usd") or 0.0),
                inp=int(tokens.get("input") or 0),
                cr=int(tokens.get("cache_read") or 0),
                cw=int(tokens.get("cache_write") or 0),
                out=int(tokens.get("output") or 0),
                reason=int(tokens.get("reasoning") or 0),
                elapsed=float(s.get("elapsed_s") or 0.0),
                active=("" if active is None else f"{float(active):.1f}"),
            ))
    totals = result.get("totals") or {}
    tt = totals.get("tokens") or {}
    lines.append(
        "| **TOTAL** | {n} session(s) | | | | ${cost:.4f} | {inp} | {cr} | "
        "{cw} | {out} | {reason} | {elapsed:.1f} | {active:.1f} |".format(
            n=int(totals.get("sessions") or 0),
            cost=float(totals.get("cost_usd") or 0.0),
            inp=int(tt.get("input") or 0),
            cr=int(tt.get("cache_read") or 0),
            cw=int(tt.get("cache_write") or 0),
            out=int(tt.get("output") or 0),
            reason=int(tt.get("reasoning") or 0),
            elapsed=float(totals.get("elapsed_s") or 0.0),
            active=float(totals.get("active_s") or 0.0),
        ))
    return "\n".join(lines) + "\n"


def render_json(result: dict[str, Any]) -> str:
    return json.dumps(result, indent=2, sort_keys=True,
                      ensure_ascii=False) + "\n"


def _write_out(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    ap = argparse.ArgumentParser(
        description="Read-only OpenCode session cost/token/time ledger")
    ap.add_argument("--db", default=str(default_db_path()),
                    help="path to opencode.db (opened read-only)")
    ap.add_argument("--session-id", action="append", default=[],
                    dest="session_ids", metavar="ID",
                    help="filter to one session id (repeatable)")
    ap.add_argument("--since", default=None,
                    help="only sessions updated since ISO date/epoch/relative")
    ap.add_argument("--limit", type=int, default=50,
                    help="maximum sessions to include (default 50)")
    ap.add_argument("--json", action="store_true",
                    help="emit machine-readable JSON")
    ap.add_argument("--markdown", action="store_true",
                    help="emit compact Markdown table (default)")
    ap.add_argument("--out", default=None, metavar="PATH",
                    help="also write the summary report to PATH")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = ap.parse_args([str(a) for a in raw_argv])
    result = extract_cost_ledger(
        args.db, session_ids=args.session_ids, since=args.since,
        limit=args.limit)
    text = render_json(result) if args.json else render_markdown(result)
    if args.out:
        try:
            _write_out(Path(args.out).expanduser(), text)
        except OSError as exc:
            print(f"cost_ledger: cannot write {args.out}: {exc}",
                  file=sys.stderr)
            return 2
    if not result.get("ok"):
        if args.json:
            print(render_json(result), end="")
        else:
            print(f"cost_ledger: {result.get('error') or 'failed'}",
                  file=sys.stderr)
        return 2
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
