"""WP-9502 / R03: GUI index build must surface a config error, not a crash.

When a project is adopted with an invalid config (missing mandatory
``vram_gb``), ``open_project`` fails with an actionable ConfigError but the
tab's root is already set.  A subsequent GUI-triggered index build used to
dereference the unloaded ``STATE.client`` and surface a raw
``AttributeError: 'NoneType' object has no attribute 'stream_callback'`` in
the transcript instead of the underlying config diagnostics.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# `gui` is test_gui's local HTTP GUI fixture on a free port with an isolated
# config directory (no browser or model server needed).
# ruff: noqa: F811
from test_gui import gui  # noqa: F401, E402

from pedacito.gui import core  # noqa: E402

MISSING_VRAM_CONFIG = '''\
default_profile = "default"

[universal]
base_url = "http://127.0.0.1:1/v1"
model = "fake-model"

[profiles.default]
model = "fake-model"
'''


def test_gui_index_build_surfaces_missing_vram_gb_config_error(gui):  # noqa: F811
    gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
    gui.cfg_path.write_text(MISSING_VRAM_CONFIG, encoding="utf-8")
    root = gui.tmp / "proj"
    root.mkdir()
    (root / "alpha.py").write_text("def f():\n    return 1\n", encoding="utf-8")

    # Match `pedacito gui --project <path>`: the root is adopted before the
    # open job loads/validates its config. The failed open leaves the tab
    # rooted with no cfg/client loaded, and shows the actionable error.
    core.STATE.set_root(root)
    status, _body = gui.post("/api/project", {"path": str(root), "profile": ""})
    assert status in (200, 202)
    assert gui.wait_idle(30)
    opened = gui.get("/api/state")[1]
    assert "vram_gb is mandatory" in opened["error"]

    # A GUI-triggered Quick index build must report the same underlying config
    # failure, never a NoneType/stream_callback AttributeError.
    status, _body = gui.post("/api/index", {"summarise": False})
    assert status in (200, 202)
    assert gui.wait_idle(30)

    state = gui.get("/api/state")[1]
    error = str(state.get("error") or "")
    assert "vram_gb is mandatory" in error, error
    assert "Missing: vram_gb" in error, error
    assert "stream_callback" not in error
    assert "AttributeError" not in error

    texts = [str(m.get("text") or "") for m in state.get("messages") or []]
    joined = "\n".join(texts)
    assert "vram_gb is mandatory" in joined
    assert "Missing: vram_gb" in joined
    assert "stream_callback" not in joined
    assert "AttributeError" not in joined
