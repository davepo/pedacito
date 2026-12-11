"""Deterministic static regression tests for GUI static frontend (B12, B13)."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "pedacito" / "gui" / "static"
LOCALES_DIR = ROOT / "pedacito" / "locales"


def test_b12_image_gen_dialog_uses_dedicated_generate_label():
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    start = app_js.index("function imageGenDialog()")
    end = app_js.index("// ------------------------------------------------------------------ ", start + 1)
    dialog_src = app_js[start:end]

    assert "gui.image.generate_btn" in dialog_src
    assert "common.send" not in dialog_src

    locale_files = sorted(LOCALES_DIR.glob("*.json"))
    assert len(locale_files) == 7
    for path in locale_files:
        data = json.loads(path.read_text(encoding="utf-8"))
        gen_label = data.get("gui.image.generate_btn")
        send_label = data.get("common.send")
        assert gen_label, f"{path.name} missing gui.image.generate_btn"
        assert gen_label != send_label, f"{path.name} gui.image.generate_btn must not equal common.send"


def test_b13_staged_review_banner_and_card_have_apply_reject_actions():
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'id="reviewStagedBanner"' in app_js
    assert 'id="reviewBannerApplyBtn"' in app_js
    assert 'id="reviewBannerRejectBtn"' in app_js
    assert "decide('apply')" in app_js
    assert "decide('reject')" in app_js

    chat_js = (STATIC / "views" / "chat.js").read_text(encoding="utf-8")
    assert "from './review.js';" in chat_js and "decide" in chat_js
    start = chat_js.index("function ReviewCard(props)")
    end = chat_js.index("function refinePrompt()", start)
    card_src = chat_js[start:end]
    assert "decide('apply')" in card_src
    assert "decide('reject')" in card_src

    review_js = (STATIC / "views" / "review.js").read_text(encoding="utf-8")
    d_start = review_js.index("function decide(action)")
    d_end = review_js.index("const editBox", d_start)
    decide_src = review_js[d_start:d_end]
    assert ".catch(" in decide_src
    assert "refreshState()" in decide_src
