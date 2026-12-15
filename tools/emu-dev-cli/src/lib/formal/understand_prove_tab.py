# Copyright 2026 The Android Open Source Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Pure zero-I/O `Understand & Prove` tab markup injector for harness UI."""

from __future__ import annotations

from typing import Final

from core.web.preview_sandbox_spec import escape_html_text
from lib.formal.understand_prove_types import UNDERSTAND_PROVE_ACTIONS

__PURE_ZERO_IO__: Final[bool] = True

_TAB_MARKER: Final[str] = 'id="tab-understand-prove"'
_HEAD_CLOSE_ANCHOR: Final[str] = "</head>"
_STYLE_ANCHOR: Final[str] = "</style>"
_TAB_BTN_ANCHOR: Final[str] = (
    '<button class="tab-btn" onclick="switchTab(\'swarm\', this)">'
    "Review Swarm</button>")
_SCRIPT_OPEN_ANCHOR: Final[str] = "  <script>"
_SCRIPT_CLOSE_ANCHOR: Final[str] = "  </script>"

TAB_STYLE_CSS: Final[str] = """
    .up-pill { display: inline-block; padding: 1px 6px; border-radius: 4px; font-size: 10px; font-weight: 700; }
    .up-pill-ok { background: rgba(61, 220, 132, 0.2); color: #3ddc84; }
    .up-pill-warn { background: rgba(251, 191, 36, 0.2); color: #fbbf24; }
    .up-pill-muted { background: rgba(148, 163, 184, 0.2); color: #cbd5e1; }
    .up-preview-box { margin-top: 8px; border: 1px solid var(--border-col); border-radius: 8px; overflow: hidden; }
    .up-preview-bar { display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 6px 8px; border-bottom: 1px solid var(--border-col); flex-wrap: wrap; }
    .up-toggle-grp { display: inline-flex; gap: 4px; }
    .up-mode-btn { padding: 3px 8px; font-size: 11px; border-radius: 4px; }
    .up-mode-btn.active { border-color: #3ddc84; background: rgba(61, 220, 132, 0.18); }
    .up-trunc-banner { padding: 6px 8px; font-size: 11px; background: rgba(251, 191, 36, 0.15); color: #fbbf24; border-bottom: 1px solid rgba(251, 191, 36, 0.4); display: none; }
    .up-preview-frame { width: 100%; height: 320px; border: 0; background: #ffffff; display: none; }
    .up-preview-raw { margin: 0; padding: 8px; max-height: 320px; overflow: auto; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; white-space: pre-wrap; word-break: break-word; }
"""

TAB_BUTTON_HTML: Final[str] = (
    '\n    <button class="tab-btn" onclick="switchTab(\'understand-prove\', '
    'this); refreshUnderstandProve();">Understand &amp; Prove</button>')


def _render_action_buttons_html() -> str:
    """Renders action buttons from `UNDERSTAND_PROVE_ACTIONS` (single source)."""
    lines = []
    for action in UNDERSTAND_PROVE_ACTIONS:
        aid = escape_html_text(action["id"])
        label = escape_html_text(action["label"])
        prompt = escape_html_text(action["prompt"])
        lines.append(
            f'        <button class="up-action-trigger" '
            f'data-action-id="{aid}" data-prompt="{prompt}">{label}</button>')
    lines.append(
        '        <button id="btn-up-refresh" '
        'onclick="refreshUnderstandProve()">Refresh Artifacts</button>')
    return "\n".join(lines)


TAB_PANE_HTML: Final[str] = (
    '  <div id="tab-understand-prove" class="tab-pane">\n'
    '    <div class="section">\n'
    '      <div class="section-title">\n'
    '        <span>Formal Understand &amp; Prove</span>\n'
    '        <span id="up-status-pill" class="up-pill up-pill-muted">'
    'EMPTY</span>\n'
    '      </div>\n'
    '      <div class="btn-grid" style="margin-bottom:8px;">\n'
    f'{_render_action_buttons_html()}\n'
    '      </div>\n'
    '      <div id="up-receipts-list" class="muted">'
    'No formal proof receipts cached yet.</div>\n'
    '    </div>\n'
    '    <div class="section">\n'
    '      <div class="section-title">\n'
    '        <span>Cached Proofs &amp; Statecharts</span>\n'
    '        <span id="up-artifact-count" class="muted">0 files</span>\n'
    '      </div>\n'
    '      <div id="up-artifacts-list" class="muted">'
    'No formal artifacts found under ~/.cache/emu-dev-cli/{formal,harness}.'
    '</div>\n'
    '      <div id="up-preview-box" class="up-preview-box" '
    'style="display:none;">\n'
    '        <div class="up-preview-bar">\n'
    '          <span id="up-preview-title" class="muted">artifact</span>\n'
    '          <div class="up-toggle-grp">\n'
    '            <button id="btn-up-rendered" class="up-mode-btn" '
    'onclick="setUpPreviewMode(\'rendered\')">Rendered</button>\n'
    '            <button id="btn-up-raw" class="up-mode-btn" '
    'onclick="setUpPreviewMode(\'raw\')">Raw Source</button>\n'
    '            <button id="btn-up-copy" class="up-mode-btn" '
    'onclick="copyUpPreviewRaw()">Copy Raw</button>\n'
    '          </div>\n'
    '        </div>\n'
    '        <div id="up-trunc-banner" class="up-trunc-banner"></div>\n'
    '        <iframe id="up-preview-frame" sandbox="" '
    'class="up-preview-frame" title="Sandboxed artifact preview"></iframe>\n'
    '        <pre id="up-preview-raw" class="up-preview-raw"></pre>\n'
    '      </div>\n'
    '    </div>\n'
    '  </div>\n')

TAB_SCRIPT_JS: Final[str] = """
    let upCurrentRawContent = "";
    let upCurrentSrcdoc = "";
    let upCurrentCanRender = false;
    let upPreviewReqSeq = 0;
    function escapeUpHtml(value) {
      return String(value == null ? "" : value)
        .replace(/&/g, "&amp;").replace(/</g, "&lt;")
        .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    }
    function setUpPreviewMode(mode) {
      const frame = document.getElementById("up-preview-frame");
      const rawEl = document.getElementById("up-preview-raw");
      const btnRen = document.getElementById("btn-up-rendered");
      const btnRaw = document.getElementById("btn-up-raw");
      const useRendered = mode === "rendered" && upCurrentCanRender && upCurrentSrcdoc;
      if (frame) frame.style.display = useRendered ? "block" : "none";
      if (rawEl) rawEl.style.display = useRendered ? "none" : "block";
      if (btnRen) btnRen.classList.toggle("active", Boolean(useRendered));
      if (btnRaw) btnRaw.classList.toggle("active", !useRendered);
    }
    function copyUpPreviewRaw() {
      const btn = document.getElementById("btn-up-copy");
      const flashLabel = (label) => {
        if (!btn) return;
        btn.textContent = label;
        setTimeout(() => { btn.textContent = "Copy Raw"; }, 1200);
      };
      if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
        flashLabel("Unavailable");
        return;
      }
      Promise.resolve(navigator.clipboard.writeText(upCurrentRawContent)).then(
        () => flashLabel("Copied!"),
        () => flashLabel("Copy failed")
      );
    }
    async function previewFormalArtifact(filePath) {
      const box = document.getElementById("up-preview-box");
      const title = document.getElementById("up-preview-title");
      const frame = document.getElementById("up-preview-frame");
      const rawEl = document.getElementById("up-preview-raw");
      const banner = document.getElementById("up-trunc-banner");
      const btnRen = document.getElementById("btn-up-rendered");
      if (!box || !title || !frame || !rawEl) return;
      const reqSeq = ++upPreviewReqSeq;
      box.style.display = "block";
      title.textContent = filePath.split(/[\\/]/).pop() || filePath;
      rawEl.textContent = "Loading...";
      frame.removeAttribute("srcdoc");
      if (banner) { banner.textContent = ""; banner.style.display = "none"; }
      upCurrentRawContent = "";
      upCurrentSrcdoc = "";
      upCurrentCanRender = false;
      if (btnRen) btnRen.style.display = "none";
      setUpPreviewMode("raw");
      try {
        const res = await fetch(
          "/api/artifact?path=" + encodeURIComponent(filePath) + "&token=" + encodeURIComponent(uiToken),
          { headers: { "X-Sidecar-Token": uiToken } }
        );
        if (reqSeq !== upPreviewReqSeq) return;
        if (!res.ok) {
          const errData = await res.json().catch(() => ({}));
          if (reqSeq !== upPreviewReqSeq) return;
          rawEl.textContent = (errData && errData.error) || ("HTTP " + res.status);
          return;
        }
        const data = await res.json();
        if (reqSeq !== upPreviewReqSeq) return;
        if (data.filename) title.textContent = String(data.filename);
        upCurrentRawContent = typeof data.content === "string" ? data.content : "";
        upCurrentSrcdoc = typeof data.sandboxed_srcdoc === "string" ? data.sandboxed_srcdoc : "";
        upCurrentCanRender = Boolean(data.renderable && upCurrentSrcdoc);
        rawEl.textContent = upCurrentRawContent || "(Empty file)";
        if (upCurrentCanRender) frame.setAttribute("srcdoc", upCurrentSrcdoc);
        if (btnRen) btnRen.style.display = upCurrentCanRender ? "inline-block" : "none";
        if (banner) {
          if (data.truncated === true) {
            banner.textContent = "Preview truncated (file is " + (data.size || 0) + " bytes) — showing Raw Source.";
            banner.style.display = "block";
          } else {
            banner.style.display = "none";
          }
        }
        const initialMode = (data.truncated === true || data.default_mode === "raw" || !upCurrentCanRender) ? "raw" : "rendered";
        setUpPreviewMode(initialMode);
      } catch (err) {
        if (reqSeq !== upPreviewReqSeq) return;
        rawEl.textContent = "Error: " + (err && err.message ? err.message : String(err));
      }
    }
    function renderUnderstandProvePayload(data) {
      const pill = document.getElementById("up-status-pill");
      const recEl = document.getElementById("up-receipts-list");
      const artEl = document.getElementById("up-artifacts-list");
      const cntEl = document.getElementById("up-artifact-count");
      if (!data || !recEl || !artEl) return;
      const st = String(data.status || "empty").toUpperCase();
      if (pill) {
        pill.textContent = st;
        const isWarn = st === "DEGRADED" || st === "STALE";
        pill.className = "up-pill " + (st === "VERIFIED" ? "up-pill-ok" : (isWarn ? "up-pill-warn" : "up-pill-muted"));
      }
      const headAvailable = Boolean(data.git_context && data.git_context.available);
      const receipts = Array.isArray(data.receipts) ? data.receipts : [];
      if (receipts.length === 0) {
        recEl.innerHTML = '<div class="muted">No formal proof receipts cached yet.</div>';
      } else {
        recEl.innerHTML = receipts.slice(0, 8).map(r => {
          const headPill = r.matches_head === true
            ? '<span class="up-pill up-pill-ok">HEAD</span>'
            : (headAvailable
              ? '<span class="up-pill up-pill-warn">STALE</span>'
              : '<span class="up-pill up-pill-muted">NO HEAD</span>');
          return (
            '<div class="wf-item"><strong>' + escapeUpHtml(r.target_id || "receipt") + "</strong> " +
            '<span class="up-pill ' + (r.degraded ? "up-pill-warn" : "up-pill-ok") + '">' +
            escapeUpHtml(r.verified_mode || r.status_badge || "UNKNOWN") + "</span> " +
            headPill +
            (r.degraded_reason ? '<div class="muted">' + escapeUpHtml(r.degraded_reason) + "</div>" : "") +
            "</div>"
          );
        }).join("");
      }
      const arts = Array.isArray(data.artifacts) ? data.artifacts : [];
      if (cntEl) cntEl.textContent = arts.length + " files";
      if (arts.length === 0) {
        artEl.innerHTML = '<div class="muted">No formal artifacts found under ~/.cache/emu-dev-cli/{formal,harness}.</div>';
      } else {
        artEl.innerHTML = arts.slice(0, 20).map(a => (
          '<div class="wf-item" style="display:flex;justify-content:space-between;align-items:center;gap:6px;">' +
          '<span><strong>' + escapeUpHtml(a.filename) + '</strong> <span class="muted">(' + escapeUpHtml(a.category) + ")</span></span>" +
          '<button class="up-mode-btn up-preview-trigger" data-path="' + escapeUpHtml(a.path) + '">Preview</button></div>'
        )).join("");
      }
    }
    async function refreshUnderstandProve() {
      try {
        const res = await fetch(
          "/api/understand-prove?token=" + encodeURIComponent(uiToken),
          { headers: { "X-Sidecar-Token": uiToken } }
        );
        if (!res.ok) return;
        renderUnderstandProvePayload(await res.json());
      } catch (e) {
        // Ignore transient polling failures
      }
    }
    document.addEventListener("click", (ev) => {
      const actBtn = ev.target && ev.target.closest ? ev.target.closest(".up-action-trigger") : null;
      if (actBtn && actBtn.dataset && actBtn.dataset.prompt) {
        dispatchPrompt(actBtn.dataset.prompt);
        return;
      }
      const btn = ev.target && ev.target.closest ? ev.target.closest(".up-preview-trigger") : null;
      if (btn && btn.dataset && btn.dataset.path) previewFormalArtifact(btn.dataset.path);
    });
"""


def _insert_before_last(text: str, anchor: str, payload: str) -> str:
    head, found, tail = text.rpartition(anchor)
    if not found:
        return text
    return f"{head}{payload}{found}{tail}"


def inject_understand_prove_tab(index_html: str) -> str:
    """Idempotently inserts the `Understand & Prove` tab into sidecar HTML.

    Partitions on `</head>` so CSS always enters `<head>` while the tab button,
    pane markup, and script helpers always enter `<body>` (never landing inside
    an inlined preload `<script>` tag in `<head>`).
    """
    if _TAB_MARKER in index_html:
        return index_html
    head, head_close, body = index_html.partition(_HEAD_CLOSE_ANCHOR)
    if head_close:
        if _STYLE_ANCHOR in head:
            head = head.replace(_STYLE_ANCHOR,
                                f"{TAB_STYLE_CSS}  {_STYLE_ANCHOR}", 1)
    else:
        body = head
        head = ""
        if _STYLE_ANCHOR in body:
            body = body.replace(_STYLE_ANCHOR,
                                f"{TAB_STYLE_CSS}  {_STYLE_ANCHOR}", 1)
    if _TAB_BTN_ANCHOR in body:
        body = body.replace(_TAB_BTN_ANCHOR,
                            f"{_TAB_BTN_ANCHOR}{TAB_BUTTON_HTML}", 1)
    body = _insert_before_last(body, _SCRIPT_OPEN_ANCHOR, f"{TAB_PANE_HTML}\n")
    body = _insert_before_last(body, _SCRIPT_CLOSE_ANCHOR, TAB_SCRIPT_JS)
    return f"{head}{head_close}{body}"


__all__ = (
    "TAB_BUTTON_HTML",
    "TAB_PANE_HTML",
    "TAB_SCRIPT_JS",
    "TAB_STYLE_CSS",
    "inject_understand_prove_tab",
)
