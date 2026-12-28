"""Project check discovery including WP-9904 rule-to-sensor registrations.

Existing local linter/type-checker detection lives in
:func:`pedacito.workspace._detect_project_checks`; this module keeps that
surface intact and appends the deterministic sensors registered under
``.pedacito/sensors/registry.json`` so callers have one project-check view.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import sensor_promotion


def sensor_checks(root) -> list[dict[str, Any]]:
    """Registered sensors shaped like project-check entries."""
    rows: list[dict[str, Any]] = []
    for sensor in sensor_promotion.list_sensors(root):
        sid = str(sensor.get("id") or "")
        if not sid:
            continue
        kind = str(sensor.get("kind") or "")
        artifact = str(sensor.get("test_file") or sensor.get("config_file") or "")
        exists = bool(sensor.get("test_file_exists")
                      or sensor.get("config_file_exists"))
        rows.append({
            "name": f"sensor:{sid}",
            "kind": "sensor",
            "sensor_kind": kind,
            "sensor_id": sid,
            "command": str(sensor.get("command") or ""),
            "path": artifact,
            "available": exists,
            "source": "sensor",
            "fail_closed": True,
            "status": str(sensor.get("status") or "active"),
        })
    return rows


def project_checks(root) -> list[dict[str, Any]]:
    """Detected local checks plus registered sensors (never raises)."""
    checks: list[dict[str, Any]] = []
    try:
        from .workspace import _detect_project_checks
        checks.extend(_detect_project_checks(Path(root).expanduser().resolve()))
    except Exception:
        checks = []
    try:
        checks.extend(sensor_checks(root))
    except Exception:
        pass
    return checks


def detect_project_checks(root) -> list[dict[str, Any]]:
    """Alias kept for callers that mirror workspace._detect_project_checks."""
    return project_checks(root)


__all__ = [
    "sensor_checks",
    "project_checks",
    "detect_project_checks",
    "list_sensors",
    "run_sensor",
    "run_sensors",
]

list_sensors = sensor_promotion.list_sensors
run_sensor = sensor_promotion.run_sensor
run_sensors = sensor_promotion.run_sensors
