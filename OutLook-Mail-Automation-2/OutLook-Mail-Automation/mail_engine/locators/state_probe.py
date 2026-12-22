"""StateProbe — one round-trip snapshot of what the page is showing.

The probe **observes**; it does not classify. It collects the evidence a
resolver needs (active scope, normalized visible text, phrase matches, basic
structural presence, URL) and returns it as data. Deciding which state that
evidence adds up to belongs to the resolver, and deciding what a failure means
for the sender row belongs to ``mail_engine.recovery``.

Why one script instead of a locator lookup per candidate: every ``safe_find_any``
is a separate WebDriver round-trip, so probing N states one key at a time costs
N round-trips. This collects the whole map in one ``execute_script``.

Deliberately conservative — this is not a DOM crawler. Visibility calculations
that need real Selenium semantics (interactability, staleness, overlay
recovery), and any XPath strategy, stay in the Python locator layer.
"""

from urllib.parse import urlparse

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By

# Scope tiers, most specific first. A dialog is the surface the user is actually
# looking at, so its text wins over matching text left behind on the page under
# it. Hidden containers are skipped: Outlook leaves dismissed dialogs in the DOM.
PROBE_JS = r"""
const phrases = arguments[0] || {};
const cssProbes = arguments[1] || {};

function visible(el) {
  if (!el) return false;
  try {
    if (!el.getClientRects().length) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none';
  } catch (e) { return false; }
}

function pickScope() {
  // Last visible dialog in DOM order is the topmost one.
  const dialogs = document.querySelectorAll('[role=dialog], [role=alertdialog]');
  for (let i = dialogs.length - 1; i >= 0; i--) {
    if (visible(dialogs[i])) {
      return {node: dialogs[i], kind: dialogs[i].getAttribute('role')};
    }
  }
  for (const kind of ['form', 'main']) {
    const nodes = document.querySelectorAll(kind);
    for (let i = nodes.length - 1; i >= 0; i--) {
      if (visible(nodes[i])) return {node: nodes[i], kind: kind};
    }
  }
  return {node: document.body || null, kind: document.body ? 'body' : null};
}

const picked = pickScope();
let raw = '';
try { raw = picked.node ? (picked.node.innerText || picked.node.textContent || '') : ''; }
catch (e) { raw = ''; }
const text = raw.toLowerCase().replace(/\s+/g, ' ').trim();

const hits = {};
for (const state in phrases) {
  const list = phrases[state] || [];
  const matched = [];
  for (const p of list) {
    if (p && text.indexOf(String(p).toLowerCase()) !== -1) matched.push(p);
  }
  if (matched.length) hits[state] = matched;
}

const vis = {};
for (const key in cssProbes) {
  let found = false;
  for (const sel of (cssProbes[key] || [])) {
    try {
      const nodes = document.querySelectorAll(sel);
      for (let i = 0; i < nodes.length; i++) {
        if (visible(nodes[i])) { found = true; break; }
      }
    } catch (e) { /* an invalid selector is simply not present */ }
    if (found) break;
  }
  vis[key] = found;
}

// Lightweight signature (FNV-1a over url + scope kind + visible text), so a
// ProgressGuard can tell "same state, page still changing" from "truly stuck".
const sig = location.href + '|' + (picked.kind || '') + '|' + text;
let h = 2166136261;
for (let i = 0; i < sig.length; i++) { h ^= sig.charCodeAt(i); h = Math.imul(h, 16777619); }

return {
  url: location.href,
  host: location.hostname,
  scope: {
    kind: picked.kind,
    // True only on a real top interaction surface. Step 4's precedence uses
    // this to prefer evidence from the modal over evidence from the page.
    active: picked.kind === 'dialog' || picked.kind === 'alertdialog'
  },
  text: text.slice(0, 400),
  text_len: text.length,
  hits: hits,
  visible: vis,
  fingerprint: (h >>> 0).toString(16)
};
"""

# Shape returned when the document cannot be read at all. Callers get a valid
# snapshot to classify as unknown instead of an exception to special-case.
EMPTY_SNAPSHOT = {
    "url": "", "host": "", "scope": {"kind": None, "active": False},
    "text": "", "text_len": 0, "hits": {}, "visible": {}, "fingerprint": "",
}


def capture(driver, phrases, css_probes=None):
    """Return one evidence snapshot for the current page.

    ``phrases``    — {state_name: [lowercase-able phrase, ...]}
    ``css_probes`` — {locator_key: [css selector, ...]}, checked for a visible match

    A half-rendered or empty document yields a valid snapshot with no hits, not
    an exception. Driver-level failures are left to propagate: liveness is the
    caller's concern, not the probe's.
    """
    snapshot = driver.execute_script(PROBE_JS, dict(phrases or {}), dict(css_probes or {}))
    if not isinstance(snapshot, dict):
        return dict(EMPTY_SNAPSHOT)
    merged = dict(EMPTY_SNAPSHOT)
    merged.update(snapshot)
    if not merged.get("host"):
        # location.hostname is empty for data:/about: documents, where the
        # driver's current_url is the authoritative address.
        merged["host"] = urlparse(merged.get("url") or "").hostname or ""
    if not merged.get("host"):
        try:
            merged["host"] = urlparse(driver.current_url or "").hostname or ""
        except WebDriverException:
            pass
    return merged


def css_probes_for(locators, keys):
    """Build the ``css_probes`` map from the registry, CSS strategies only.

    XPath strategies are skipped on purpose: they stay with the Selenium layer,
    which is where the registry's ordered fallback and rerender handling live.
    A key with no CSS strategy is omitted rather than reported absent, so the
    resolver can tell "no CSS way to check" from "checked, not present".
    """
    probes = {}
    for key in keys:
        selectors = [
            value for by, value in locators.get_locators_safe(key)
            if by == By.CSS_SELECTOR
        ]
        if selectors:
            probes[key] = selectors
    return probes
