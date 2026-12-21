"""Exercise the shipped Preact renderer with a small focus-aware Node DOM."""
import re
import subprocess
from pathlib import Path

import pytest


STATIC = Path(__file__).resolve().parents[1] / "pedacito/gui/static"

DOM = r"""
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
const vendor = Buffer.from(readFileSync('vendor.js', 'utf8') + '\n//# sourceURL=vendor.js').toString('base64');
const { html, render, useState, useEffect } =
  await import('data:text/javascript;base64,' + vendor);

class Element {
  constructor(localName) {
    this.localName = localName;
    this.childNodes = [];
    this.attrs = {};
    this.listeners = {};
    this.onclick = null;
  }
  get nextSibling() {
    const siblings = this.parentNode.childNodes;
    return siblings[siblings.indexOf(this) + 1] || null;
  }
  insertBefore(child, before) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.childNodes.splice(before ? this.childNodes.indexOf(before) : this.childNodes.length, 0, child);
  }
  appendChild(child) { this.insertBefore(child, null); }
  removeChild(child) {
    this.childNodes.splice(this.childNodes.indexOf(child), 1);
    child.parentNode = null;
    if (child.walk().includes(document.activeElement)) document.body.focus();
  }
  walk() { return [this, ...this.childNodes.flatMap(child => child.walk())]; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  removeAttribute(name) { delete this.attrs[name]; }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  removeEventListener(type) { delete this.listeners[type]; }
  focus() { if (!this.disabled) document.activeElement = this; }
  set disabled(value) {
    this.inertButton = !!value;
    // A native disabled button immediately loses focus, even if later re-enabled.
    if (value && document.activeElement === this) document.body.focus();
  }
  get disabled() { return !!this.inertButton; }
  fire(type, target = this) {
    this.listeners[type].call(this, { type, target, currentTarget: this });
  }
}
const body = new Element('body');
globalThis.document = {
  body, activeElement: body,
  createElement: name => new Element(name),
  createTextNode: data => Object.assign(new Element('#text'), { data }),
};
"""


def run_node(script):
    result = subprocess.run(
        ["node", "--input-type=module"], cwd=STATIC, input=DOM + script,
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert result.returncode == 0, result.stderr[:3000]


@pytest.mark.parametrize("control", ["Refresh", "Detail"])
@pytest.mark.parametrize("outcome", ["success", "error", "navigate"])
def test_usage_focus_through_load(control, outcome):
    usage = (STATIC / "views/usage.js").read_text(encoding="utf-8")
    usage = re.sub(r"^import .*?;$", "", usage, flags=re.M)
    run_node(usage + f"\nconst control = '{control}', outcome = '{outcome}';\n" + r"""
let resolve, reject, calls = 0;
const PDC = {
  fmtInt: String,
  t: (key, vars, fallback) => fallback,
  api: () => {
    calls++;
    return new Promise((ok, fail) => { resolve = ok; reject = fail; });
  },
};
const report = {summary: {}};
const tick = () => new Promise(done => setImmediate(done));
render(html`<${UsageEvidence} sessionId="s" report=${report} />`, body);
const buttons = body.walk().filter(el => el.localName === 'button');
const [detail, refresh, json] = buttons;
const trigger = control === 'Refresh' ? refresh : detail;
trigger.focus();
trigger.fire('click');
await tick();
assert.equal(calls, 1);
assert.ok(document.activeElement === trigger, 'loading dropped trigger focus');
assert.equal(refresh.attrs['aria-disabled'], 'true');
refresh.fire('click');
assert.equal(calls, 1, 'busy Refresh must ignore repeated activation');
if (outcome === 'navigate') json.focus();
if (outcome === 'error') reject(new Error('offline'));
else resolve({ok: true, report});
await tick();
assert.equal(body.walk().some(el => el.attrs.role === 'alert'), outcome === 'error');
assert.notEqual(refresh.attrs['aria-disabled'], 'true');
assert.equal(refresh.disabled, false);
assert.ok(document.activeElement === (outcome === 'navigate' ? json : trigger),
          'completion moved focus');
""")


def test_composer_focus_reveals_clipped_attach():
    chat = (STATIC / "views/chat.js").read_text(encoding="utf-8")
    handler = re.search(r"function revealComposerTool\(event\) \{.*?\n\}", chat, re.S)
    strip = re.search(r'<div class="composer-tools"[^>]*>', chat)
    assert handler and strip
    run_node(handler.group() + "\nrender(html`" + strip.group() + r"""
      <button id="attachBtn">Attach</button></div>`, body);
const [tools] = body.childNodes;
const [attach] = tools.childNodes;
let left = -63.734375, right = 25.28125;
attach.scrollIntoView = options => {
  assert.deepEqual(options, {behavior: 'instant', block: 'nearest', inline: 'nearest'});
  right -= left;
  left = 0;
};
attach.focus();
tools.fire('focusin', attach);
assert.ok(document.activeElement === attach, 'reveal moved focus');
assert.ok(left >= 0 && right <= 300, 'Attach must be visible on focus');
""")
