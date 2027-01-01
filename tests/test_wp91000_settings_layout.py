"""WP-91000: Settings -> Profiles layout repair regression tests.

Covers the v0.9.10 Stage C P1 visual defect:
1. LOCAL/HOSTED profile rows rendered profile names one character per line
   (``.pgroup-list .pitem { flex-wrap: nowrap }`` + ``.pname`` with
   ``overflow-wrap: anywhere`` collapsing to 1ch) and the rate pill / score
   chip / tags / move buttons collided in the 270-340px column.
2. The Pricing & Rates panel ran labels and values together
   ("Input $/Mtok0.15") because the two-column grid lived on ``.rates-grid`` /
   ``.rates-overrides`` while the markup nests each pair in a ``.rate-row``
   div that had no CSS at all.

The static tests are pure CSS assertions and always run. The Playwright
geometry probe skips when Playwright/Chromium is unavailable.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
CSS_PATH = ROOT / "pedacito" / "gui" / "static" / "styles" / "components.css"
# Verification artifacts live outside the repo (scratch area), never in evidence.
SCRATCH_DIR = Path("/mnt/hdd/projects/v0910-plan12-scratch/repair-settings-layout")

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _rule(css: str, selector: str) -> str:
    """Return the body of the first CSS rule whose selector starts with selector."""
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert m, f"missing CSS rule: {selector}"
    return m.group(1)


# --------------------------------------------------------------------------
# Static CSS contract (fast, always run)
# --------------------------------------------------------------------------

def test_profile_rows_wrap_so_names_stay_readable() -> None:
    css = CSS_PATH.read_text(encoding="utf-8")
    pitem = _rule(css, ".pgroup-list .pitem")
    # The nowrap override is what squeezed .pname down to one character per
    # line; rows must be allowed to wrap again.
    assert "nowrap" not in pitem, pitem
    assert "wrap" in pitem, pitem
    pname = _rule(css, ".pname")
    # `anywhere` drops min-content to 1ch, which produced the one-char-per-line
    # rendering; plain break-word only breaks as a last resort.
    assert "overflow-wrap: anywhere" not in pname, pname
    assert "word-break: break-word" not in pname, pname


def test_rate_rows_carry_their_own_two_column_grid() -> None:
    css = CSS_PATH.read_text(encoding="utf-8")
    for container in (".rates-grid", ".rates-overrides"):
        rule = _rule(css, container)
        # The containers are plain vertical stacks now; the label/value grid
        # lives on each .rate-row so the nested divs cannot collapse into a
        # single 170px column.
        assert "grid-template-columns" not in rule, (container, rule)
    row = _rule(css, ".rate-row")
    assert "display: grid" in row, row
    assert "grid-template-columns" in row, row
    # Label column may shrink on narrow panels but keeps a readable floor.
    assert "minmax(" in row, row
    assert "min-width: 0" in _rule(css, ".rate-row .rate-name")


# --------------------------------------------------------------------------
# Playwright geometry probe (skipped without Playwright/Chromium)
# --------------------------------------------------------------------------

def _dismiss_overlays(page) -> None:
    for _ in range(3):
        if page.locator(".overlay").count() == 0:
            return
        page.keyboard.press("Escape")
        page.wait_for_timeout(80)


_GEOMETRY_JS = """() => {
  const out = { items: [], pnames: [], rates: [] };
  document.querySelectorAll('.pgroup-list .pitem').forEach(item => {
    out.items.push({
      profile: item.dataset.profile || '',
      scrollW: item.scrollWidth, clientW: item.clientWidth,
    });
  });
  document.querySelectorAll('.pname').forEach(el => {
    const cs = getComputedStyle(el);
    out.pnames.push({
      text: el.textContent, w: el.clientWidth, h: el.clientHeight,
      lh: parseFloat(cs.lineHeight) || parseFloat(cs.fontSize) * 1.3,
    });
  });
  document.querySelectorAll('.rate-row').forEach(row => {
    const name = row.querySelector('.rate-name');
    const val = row.querySelector('.rate-resolved, input');
    if (!name || !val) return;
    const a = name.getBoundingClientRect();
    const b = val.getBoundingClientRect();
    out.rates.push({
      label: name.textContent,
      overlapPx: Math.round((a.right - b.left) * 100) / 100,
      rowScrollW: row.scrollWidth, rowClientW: row.clientWidth,
    });
  });
  return out;
}"""


@requires_pw
def test_settings_profiles_and_rates_geometry_at_1440x900(gui) -> None:
    from playwright.sync_api import sync_playwright

    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1/v1",
        "model": "test-model",
        "vram_gb": "8",
    })
    assert st == 200 and body.get("ok") is True, body
    # Long names reproduce the one-char-per-line collapse; short names must
    # keep sharing a row with the pill/buttons without overflow.
    for name in ("ds-flash", "ds-pro", "qwen3-coder-32b-fp8-ud-iq4-xs"):
        st, body = gui.post("/api/settings/profile", {
            "file": "user", "action": "create", "name": name,
            "values": {"base_url": "http://127.0.0.1:1/v1",
                       "model": "test-model"},
        })
        assert st == 200, (name, body)
        assert not (isinstance(body, dict) and body.get("ok") is False), (name, body)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(f"http://127.0.0.1:{gui.port}/",
                      wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            _dismiss_overlays(page)
            page.click("#settingsBtn")
            page.wait_for_selector(".modal.settings-modal .stabs", timeout=10000)
            page.click("#settingsShowAdvanced")
            page.wait_for_selector(
                ".modal.settings-modal .stabs [data-stab='profiles']",
                timeout=10000)
            page.click(".modal.settings-modal .stabs [data-stab='profiles']")
            page.wait_for_selector(".pitem .pname", timeout=10000)
            # Selecting a profile renders the Pricing & Rates editor.
            page.click(".pitem[data-profile='ds-flash']")
            page.wait_for_selector(".rates-overrides .rate-row", timeout=10000)
            page.wait_for_timeout(150)

            geo = page.evaluate(_GEOMETRY_JS)

            assert geo["items"], "no profile rows rendered"
            for item in geo["items"]:
                # No horizontal overflow/collision in the row.
                assert item["scrollW"] <= item["clientW"] + 1, item

            assert geo["pnames"], "no profile names rendered"
            for pn in geo["pnames"]:
                # Never one character per line: at most 2 clean text lines.
                assert pn["h"] <= pn["lh"] * 2.6, pn
                # Never collapsed to a 1ch sliver.
                assert pn["w"] >= 30, pn

            assert geo["rates"], "no Pricing & Rates rows rendered"
            labels_seen = set()
            for rr in geo["rates"]:
                labels_seen.add(rr["label"])
                # The value/input must start at (or after) the label's right
                # edge: no "Input $/Mtok0.15" run-together.
                assert rr["overlapPx"] <= 0.5, rr
                assert rr["rowScrollW"] <= rr["rowClientW"] + 1, rr
            assert {"Input $/Mtok", "Output $/Mtok"} <= labels_seen, labels_seen

            try:
                SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(SCRATCH_DIR / "settings-profiles-fixed.png"),
                                full_page=False)
                (SCRATCH_DIR / "settings-layout-geometry.json").write_text(
                    json.dumps(geo, indent=2), encoding="utf-8")
            except OSError:
                pass  # scratch area unavailable; geometry asserts already ran
        finally:
            browser.close()
