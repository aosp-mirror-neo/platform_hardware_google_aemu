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

"""Renders the static go/aemu-distribution dashboard HTML."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from lib.dashboard_sidebar import (
    SIDEBAR_NAV_PAGES,
    inject_sidebar,
    resolve_dashboard_template_path,
    serialize_json_for_html,
)
from lib.template_engine import get_template_engine

TEMPLATE_FILENAME = "distribution_dashboard.html"
JSON_PLACEHOLDER = "__DIST_DATA_JSON__"


def resolve_distribution_template_path() -> Path:
    """Resolves distribution_dashboard.html from src/templates/."""
    return resolve_dashboard_template_path(
        TEMPLATE_FILENAME, template_dir=get_template_engine().template_dir
    )


def render_distribution_html(payload: Mapping[str, Any]) -> str:
    """Renders the standalone HTML distribution dashboard with shared sidebar and data."""
    merged = dict(payload)
    merged.setdefault("current_page", "distribution")
    merged.setdefault("nav_pages", list(SIDEBAR_NAV_PAGES))
    tpl_path = resolve_distribution_template_path()
    template_html = inject_sidebar(tpl_path.read_text(encoding="utf-8"))
    data_json = serialize_json_for_html(merged)
    return template_html.replace(JSON_PLACEHOLDER, data_json)
