"""Read-only JavaScript probes used by Failed Checker.

Every script here only *reads* the DOM / layout (getBoundingClientRect,
getComputedStyle, querySelectorAll, elementFromPoint). None of them clicks,
focuses, scrolls, types, dispatches events, or mutates a node, and none of them
returns input values, cookies, storage or script contents.
"""

from __future__ import annotations

# Shared rule set; mirrors html_sanitizer._is_sensitive_region so the screenshot
# mask and the HTML skeleton agree on what counts as mail content.
_SHARED_JS = r"""
var emailRe = /[A-Za-z0-9._%+'\-]+@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)+/;
var labelRe = /message\s*body|message\s*text|reading\s*pane|account\s*manager|signed\s*in|sign\s*out|profile|^\s*(to|cc|bcc|from)\b|recipient|subject/i;
var idRe = /mecontrol|accountmanager|towell|ccwell|bccwell/i;
var roles = {textbox:1, document:1, article:1, option:1, listitem:1, row:1, gridcell:1, cell:1};
var plainInputs = {button:1, submit:1, reset:1, checkbox:1, radio:1, image:1, hidden:1};
function isSensitive(el) {
  try {
    var tag = (el.tagName || '').toLowerCase();
    if (tag === 'textarea' || tag === 'select') return true;
    if (tag === 'input') return !plainInputs[(el.getAttribute('type') || 'text').toLowerCase()];
    if (tag === 'iframe' || tag === 'frame') return true;
    var ce = el.getAttribute('contenteditable');
    if (ce !== null && String(ce).toLowerCase() !== 'false') return true;
    var role = (el.getAttribute('role') || '').toLowerCase();
    if (roles[role]) return true;
    var label = el.getAttribute('aria-label') || '';
    if (label && (labelRe.test(label) || emailRe.test(label))) return true;
    var title = el.getAttribute('title') || '';
    if (title && emailRe.test(title)) return true;
    if (idRe.test(el.id || '')) return true;
  } catch (e) {}
  return false;
}
function insideSensitive(el) {
  var n = el, hops = 0;
  while (n && n.nodeType === 1 && hops < 40) {
    if (isSensitive(n)) return true;
    n = n.parentElement; hops++;
  }
  return false;
}
"""

SENSITIVE_RECTS_JS = _SHARED_JS + r"""
var out = {w: window.innerWidth, h: window.innerHeight, rects: [], truncated: false};
var LIMIT = 3000;
function push(r) {
  if (!r || r.width <= 0 || r.height <= 0) return;
  if (r.right < 0 || r.bottom < 0 || r.left > out.w || r.top > out.h) return;
  if (out.rects.length >= LIMIT) { out.truncated = true; return; }
  out.rects.push([r.left, r.top, r.width, r.height]);
}
var all = document.querySelectorAll('*');
for (var i = 0; i < all.length && i < 30000; i++) {
  if (isSensitive(all[i])) push(all[i].getBoundingClientRect());
}
var walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT, null);
var node, seen = 0;
while ((node = walker.nextNode()) && seen < 60000) {
  seen++;
  var v = node.nodeValue;
  if (v && v.indexOf('@') !== -1 && emailRe.test(v)) {
    var p = node.parentElement;
    if (p && /^(script|style)$/i.test(p.tagName)) continue;
    var range = document.createRange();
    range.selectNodeContents(node);
    var rs = range.getClientRects();
    for (var j = 0; j < rs.length; j++) push(rs[j]);
  }
}
return out;
"""

FRAME_CONTEXT_JS = _SHARED_JS + r"""
function clip(s, n) { s = (s == null ? '' : String(s)); return s.length > n ? s.slice(0, n) : s; }
function brief(el) {
  return {tag: (el.tagName || '').toLowerCase(), id: clip(el.id, 80),
          cls: clip(typeof el.className === 'string' ? el.className : '', 160),
          role: clip(el.getAttribute('role'), 40)};
}
var res = {};
try { res.in_frame = (window.self !== window.top); } catch (e) { res.in_frame = null; }
res.ready_state = document.readyState;
res.title_len = (document.title || '').length;
var frames = document.querySelectorAll('iframe,frame');
res.frame_count = frames.length;
res.frames = [];
for (var i = 0; i < frames.length && i < 10; i++) {
  var f = brief(frames[i]);
  f.name = clip(frames[i].getAttribute('name'), 60);
  f.title = clip(frames[i].getAttribute('title'), 100);
  var fr = frames[i].getBoundingClientRect();
  f.visible = fr.width > 0 && fr.height > 0;
  res.frames.push(f);
}
function overlays(sel, limit) {
  var list = document.querySelectorAll(sel), items = [];
  for (var k = 0; k < list.length && items.length < limit; k++) {
    var el = list[k], r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    var b = brief(el);
    b.aria_label = clip(el.getAttribute('aria-label'), 120);
    b.visible = r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden';
    b.rect = [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)];
    b.text = insideSensitive(el) ? '' : clip((el.innerText || '').replace(/\s+/g, ' ').trim(), 240);
    items.push(b);
  }
  return items;
}
res.dialogs = overlays('[role=dialog],[role=alertdialog],[aria-modal=true],dialog', 6);
res.alerts = overlays('[role=alert],[role=status]', 6);
var ae = document.activeElement;
res.active_element = ae ? brief(ae) : null;
return res;
"""

# arguments[0] = element. Returns structural + visibility data only.
PROBE_ELEMENT_JS = _SHARED_JS + r"""
var el = arguments[0];
function clip(s, n) { s = (s == null ? '' : String(s)); return s.length > n ? s.slice(0, n) : s; }
function brief(n, withText) {
  var o = {tag: (n.tagName || '').toLowerCase(), id: clip(n.id, 80),
           cls: clip(typeof n.className === 'string' ? n.className : '', 160),
           role: clip(n.getAttribute('role'), 40)};
  if (!insideSensitive(n)) {
    o.aria_label = clip(n.getAttribute('aria-label'), 120);
    o.title = clip(n.getAttribute('title'), 120);
    if (withText) o.text = clip((n.innerText || '').replace(/\s+/g, ' ').trim(), 120);
  } else { o.redacted = true; }
  return o;
}
var r = el.getBoundingClientRect(), cs = getComputedStyle(el);
var res = brief(el, true);
res.type = clip(el.getAttribute('type'), 30);
res.name = clip(el.getAttribute('name'), 60);
res.disabled = !!el.disabled || el.getAttribute('aria-disabled') === 'true';
res.display = cs.display; res.visibility = cs.visibility; res.opacity = cs.opacity;
res.pointer_events = cs.pointerEvents;
res.rect = [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)];
res.in_viewport = r.bottom > 0 && r.right > 0 && r.top < window.innerHeight && r.left < window.innerWidth;
res.rendered = r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden';
res.has_offset_parent = el.offsetParent !== null;
try {
  var cx = Math.min(Math.max(r.left + r.width / 2, 0), window.innerWidth - 1);
  var cy = Math.min(Math.max(r.top + r.height / 2, 0), window.innerHeight - 1);
  var top = document.elementFromPoint(cx, cy);
  res.topmost_at_center = (top && top !== el && !el.contains(top)) ? brief(top, true) : 'self';
} catch (e) { res.topmost_at_center = 'unavailable'; }
res.parents = [];
var p = el.parentElement;
for (var i = 0; p && i < 6; i++) { res.parents.push(brief(p, false)); p = p.parentElement; }
res.children = [];
for (var j = 0; j < el.children.length && j < 10; j++) res.children.push(brief(el.children[j], false));
res.child_count = el.children.length;
return res;
"""
