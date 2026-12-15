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

"""Shared navigation sidebar, XSS-safe JSON embedding, and GCS helpers for dashboards."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.events import utc_now_iso
from core.web.preview_sandbox_spec import escape_json_for_inline_script
from lib.dashboard_gcs import (
    DEFAULT_DASHBOARD_BUCKET,
    download_gcs_object,
    upload_gcs_object,
)

SIDEBAR_NAV_PAGES: tuple[dict[str, str], ...] = (
    {
        "id": "code-health",
        "label": "Code Coverage",
        "shortlink": "go/aemu-code-health",
        "url": "http://go/aemu-code-health",
        "gcs_url": (
            "https://storage.cloud.google.com/"
            "android-devtools-emulator-archive/code-health/index.html"
        ),
        "icon": "coverage",
    },
    {
        "id": "distribution",
        "label": "Distribution",
        "shortlink": "go/aemu-distribution",
        "url": "http://go/aemu-distribution",
        "gcs_url": (
            "https://storage.cloud.google.com/"
            "android-devtools-emulator-archive/dist-size/index.html"
        ),
        "icon": "package",
    },
    {
        "id": "perf",
        "label": "Performance",
        "shortlink": "go/aemu-perf",
        "url": "http://go/aemu-perf",
        "gcs_url": (
            "https://storage.cloud.google.com/"
            "android-devtools-emulator-archive/perf/index.html"
        ),
        "icon": "perf",
    },
)

SIDEBAR_CSS = """    /* App Layout & Shared Sidebar */
    .app-shell {
      display: flex;
      min-height: 100vh;
    }

    .sidebar {
      width: 232px;
      flex-shrink: 0;
      background: var(--surface);
      border-right: 1px solid var(--border);
      position: sticky;
      top: 0;
      height: 100vh;
      display: flex;
      flex-direction: column;
      z-index: 45;
      transition: width 0.18s ease;
      overflow-x: hidden;
    }

    .sidebar.collapsed {
      width: 0;
      border-right: none;
    }

    .sidebar-brand {
      padding: 14px 16px;
      border-bottom: 1px solid var(--border);
      display: flex;
      align-items: center;
      gap: 10px;
      white-space: nowrap;
    }

    .sidebar-logo {
      width: 30px;
      height: 30px;
      border-radius: 7px;
      background: var(--primary);
      color: #fff;
      display: flex;
      align-items: center;
      justify-content: center;
      font-weight: 700;
      font-size: 12px;
      letter-spacing: -0.02em;
      flex-shrink: 0;
    }

    .sidebar-brand-title {
      font-size: 13.5px;
      font-weight: 700;
      color: var(--text);
      line-height: 1.2;
    }

    .sidebar-brand-sub {
      font-size: 11px;
      color: var(--text-muted);
      font-weight: 500;
    }

    .sidebar-section-label {
      padding: 16px 16px 6px;
      font-size: 11px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--text-muted);
      white-space: nowrap;
    }

    .sidebar-nav {
      padding: 0 10px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }

    .nav-item {
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 8px 10px;
      border-radius: 7px;
      text-decoration: none;
      color: var(--text-secondary);
      transition: all 0.15s ease;
      white-space: nowrap;
    }

    .nav-item:hover {
      background: var(--surface-subtle);
      color: var(--text);
    }

    .nav-item.active {
      background: var(--primary-soft);
      color: var(--primary);
      font-weight: 600;
    }

    .nav-icon {
      width: 17px;
      height: 17px;
      flex-shrink: 0;
    }

    .nav-item-text {
      display: flex;
      flex-direction: column;
      min-width: 0;
    }

    .nav-item-label {
      font-size: 13px;
      line-height: 1.25;
    }

    .nav-item-sub {
      font-family: var(--font-mono);
      font-size: 10.5px;
      color: var(--text-muted);
      line-height: 1.25;
    }

    .nav-item.active .nav-item-sub {
      color: var(--primary);
      opacity: 0.85;
    }

    .main-area {
      flex: 1;
      min-width: 0;
      display: flex;
      flex-direction: column;
    }

    .sidebar-toggle {
      width: 32px;
      height: 32px;
      border-radius: 7px;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text-secondary);
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      transition: all 0.15s ease;
      flex-shrink: 0;
    }

    .sidebar-toggle:hover {
      background: var(--surface-subtle);
      color: var(--text);
    }"""

SIDEBAR_ASIDE_HTML = """    <aside id="sidebar" class="sidebar" aria-label="Android Emulator Dashboards">
      <div class="sidebar-brand">
        <div class="sidebar-logo">AE</div>
        <div>
          <div class="sidebar-brand-title">Android Emulator</div>
          <div class="sidebar-brand-sub">Dashboards</div>
        </div>
      </div>
      <div class="sidebar-section-label">Pages</div>
      <nav id="sidebar-nav" class="sidebar-nav"></nav>
    </aside>"""

SIDEBAR_TOGGLE_BTN_HTML = """          <button class="sidebar-toggle" onclick="toggleSidebar()" title="Toggle navigation sidebar" aria-label="Toggle navigation sidebar">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <rect x="3" y="3" width="18" height="18" rx="2" ry="2"></rect>
              <line x1="9" y1="3" x2="9" y2="21"></line>
            </svg>
          </button>"""

SIDEBAR_JS = """    let _sidebarPages = [];
    let _sidebarCurPage = '';
    const _pageLoadTs = Date.now();
    const _GCS_TOKEN_RENEW_MS = 25 * 60 * 1000;
    const _GCS_TOKEN_BG_RENEW_MS = 45 * 60 * 1000;

    function getCanonicalDashboardUrl() {
      const loc = window.location;
      const hash = loc.hash || '';
      if (loc.hostname && loc.hostname.endsWith('googleusercontent.com')) {
        const m = loc.pathname.match(/^\\/download\\/storage\\/v1\\/b\\/([^/]+)\\/o\\/(.+)$/);
        if (m) {
          return `https://storage.cloud.google.com/${m[1]}/${decodeURIComponent(m[2])}${hash}`;
        }
        const cur = (_sidebarPages || []).find((p) => p.id === _sidebarCurPage);
        if (cur && (cur.gcs_url || cur.url)) {
          return `${cur.gcs_url || cur.url}${hash}`;
        }
      }
      return loc.href;
    }

    function refreshDashboardPage() {
      const targetUrl = getCanonicalDashboardUrl();
      if (targetUrl && targetUrl !== window.location.href) {
        window.location.replace(targetUrl);
      } else {
        window.location.reload();
      }
    }

    function toggleSidebar() {
      const sb = document.getElementById('sidebar');
      if (!sb) return;
      sb.classList.toggle('collapsed');
      localStorage.setItem('aemu-sidebar-collapsed', sb.classList.contains('collapsed') ? '1' : '0');
    }

    function renderSidebar(pages, curPage) {
      const navEl = document.getElementById('sidebar-nav');
      if (!navEl) return;
      const navList = pages || [];
      const icons = {
        coverage: `<svg class="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"></path><polyline points="9 12 11 14 15 10"></polyline></svg>`,
        package: `<svg class="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="16.5" y1="9.4" x2="7.5" y2="4.21"></line><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"></path><polyline points="3.27 6.96 12 12.01 20.73 6.96"></polyline><line x1="12" y1="22.08" x2="12" y2="12"></line></svg>`,
        perf: `<svg class="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"></polyline></svg>`,
      };
      navEl.innerHTML = navList.map((p) => {
        const isActive = p.id === curPage;
        const iconSvg = icons[p.icon] || icons.coverage;
        return `
          <a class="nav-item ${isActive ? 'active' : ''}" href="${escHtml(p.url)}">
            ${iconSvg}
            <div class="nav-item-text">
              <span class="nav-item-label">${escHtml(p.label)}</span>
              <span class="nav-item-sub">${escHtml(p.shortlink)}</span>
            </div>
          </a>
        `;
      }).join('');
    }

    function initSidebar(pages, curPage) {
      _sidebarPages = pages || [];
      _sidebarCurPage = curPage || '';
      if (localStorage.getItem('aemu-sidebar-collapsed') === '1') {
        const sb = document.getElementById('sidebar');
        if (sb) sb.classList.add('collapsed');
      }
      renderSidebar(pages, curPage);

      if (window.location.hostname && window.location.hostname.endsWith('googleusercontent.com')) {
        window.addEventListener('keydown', (e) => {
          const isReloadKey = e.key === 'F5' || ((e.metaKey || e.ctrlKey) && !e.altKey && (e.key === 'r' || e.key === 'R'));
          if (isReloadKey) {
            e.preventDefault();
            refreshDashboardPage();
          }
        });
        const maybeRenewGcsSession = () => {
          if (document.visibilityState === 'visible' && (Date.now() - _pageLoadTs) >= _GCS_TOKEN_RENEW_MS) {
            refreshDashboardPage();
          }
        };
        document.addEventListener('visibilitychange', maybeRenewGcsSession);
        window.addEventListener('focus', maybeRenewGcsSession);
        window.addEventListener('pageshow', (e) => {
          if (e.persisted || (Date.now() - _pageLoadTs) >= _GCS_TOKEN_RENEW_MS) {
            refreshDashboardPage();
          }
        });
        setInterval(() => {
          if ((Date.now() - _pageLoadTs) >= _GCS_TOKEN_BG_RENEW_MS) {
            refreshDashboardPage();
          }
        }, 60 * 1000);
      }
    }"""


def utc_now_z() -> str:
    """Returns the current UTC timestamp formatted as YYYY-MM-DDTHH:MM:SSZ."""
    raw = utc_now_iso()
    base = raw.split(".", 1)[0].split("+", 1)[0]
    return base if base.endswith("Z") else f"{base}Z"


def serialize_json_for_html(payload: Any) -> str:
    """Serializes JSON with HTML-safe escapes for inline <script> blocks."""
    return escape_json_for_inline_script(
        payload, ensure_ascii=False, compact=True
    )


def resolve_dashboard_template_path(
    template_filename: str, template_dir: Path | None = None
) -> Path:
    """Resolves a dashboard HTML template from `template_dir` or `src/templates/`."""
    if template_dir is not None:
        candidate = template_dir / template_filename
        if candidate.exists():
            return candidate
    fallback = (
        Path(__file__).resolve().parent.parent / "templates" / template_filename
    )
    if fallback.exists():
        return fallback
    searched = template_dir or fallback.parent
    raise FileNotFoundError(
        f"Dashboard HTML template '{template_filename}' was not found in "
        f"'{searched}'. Verify the emu-dev-cli installation includes src/templates/."
    )


def inject_sidebar(template_html: str) -> str:
    """Replaces shared sidebar placeholders in a dashboard HTML template."""
    return (
        template_html.replace("__SIDEBAR_CSS__", SIDEBAR_CSS)
        .replace("__SIDEBAR_ASIDE_HTML__", SIDEBAR_ASIDE_HTML)
        .replace("__SIDEBAR_TOGGLE_BTN_HTML__", SIDEBAR_TOGGLE_BTN_HTML)
        .replace("__SIDEBAR_JS__", SIDEBAR_JS)
    )


__all__ = [
    "DEFAULT_DASHBOARD_BUCKET",
    "SIDEBAR_ASIDE_HTML",
    "SIDEBAR_CSS",
    "SIDEBAR_JS",
    "SIDEBAR_NAV_PAGES",
    "SIDEBAR_TOGGLE_BTN_HTML",
    "download_gcs_object",
    "inject_sidebar",
    "resolve_dashboard_template_path",
    "serialize_json_for_html",
    "upload_gcs_object",
    "utc_now_z",
]
