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
"""Comprehensive unit tests for `lib.formal.state_scan` and companion modules."""

from __future__ import annotations

import ast
from collections.abc import Hashable
from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import subprocess
import sys
import unittest

from core.architecture_policies import (
    DEFAULT_MAX_FILE_LOC,
    extract_module_policy_markers,
)
from core.architecture_validators import validate_pure_zero_io_module
from lib.commit_file_provider import (
    CommitFileProvider,
    CommitFileProviderError,
    GitBlobCommitFileProvider,
    PrePostFilePair,
    TreeDiffEntry,
)
from lib.dependency_graph import TreeSnapshotView
from lib.formal import state_scan as ss
from lib.formal.state_scan import (
    CONTRACT_MIN_SUBSYSTEMS,
    DEFAULT_MAX_SUBSYSTEMS,
    DEFAULT_MIN_SUBSYSTEMS,
    FormalGateError,
    ParsedMarkdownReport,
    RadarAxis,
    SCHEMA_VERSION,
    SEVERITY_LABELS,
    SLOPCHART_URL_RE,
    SUPPORTED_SCHEMA_VERSIONS,
    StateScanAnchorRef,
    StateScanEntry,
    StateScanPackageSummary,
    StateScanReport,
    StateScanTotals,
    StateScanValidationResult,
    StateScanValidator,
    StateScanViolation,
    VALID_CARRIER_CATEGORIES,
    VALID_SCAN_DISPOSITIONS,
    VALID_SEVERITIES,
    VALID_SOURCE_FORMATS,
    VALID_VIOLATION_SEVERITIES,
    anchor_from_dict,
    anchor_to_dict,
    compute_span_sha256,
    compute_text_sha256,
    entry_from_dict,
    entry_to_dict,
    normalize_severity,
    normalize_strict_posix_path,
    package_summary_from_dict,
    package_summary_to_dict,
    parse_component_cell,
    parse_radar_beta,
    parse_state_scan_json,
    parse_state_scan_markdown,
    render_state_scan_markdown,
    report_from_dict,
    report_to_dict,
    require_optional_sha256,
    serialize_state_scan_json,
    split_markdown_table_row,
    totals_from_dict,
    totals_to_dict,
    validate_state_diagram_block,
    validate_state_scan_json,
    validate_state_scan_markdown,
    validate_state_scan_report,
)
from lib.formal.state_scan_anchors import (
    SnapshotTextLoader,
    validate_text_map,
    verify_anchor_ref,
)
from lib.formal.state_scan_md_render import extract_summary_claims
from lib.formal.state_scan_md_table import (
    col_index,
    is_table_separator_row,
)
from lib.formal.state_scan_parity import (
    MarkdownContractSummary,
    collect_markdown_contract_violations,
)
from lib.formal.state_scan_primitives import (
    freeze_radar_counts,
    freeze_str_metadata,
    freeze_str_tuple,
    freeze_typed_tuple,
    has_unsafe_posix_path_chars,
    iter_mermaid_body_lines,
    normalize_package_paths,
    slugify_subsystem_label,
    strip_mermaid_comment,
)
from testlib.git_repo import TempGitRepo

UNICODE_TAG = "测试_🚀_é"
# Non-dereferencing path stays inside the Bazel sandbox runfiles tree.
FORMAL_DIR = Path(__file__).absolute().parents[2] / "src" / "lib" / "formal"
STATE_SCAN_MODULES = (
    "state_scan.py",
    "state_scan_anchors.py",
    "state_scan_component.py",
    "state_scan_diagram.py",
    "state_scan_entries.py",
    "state_scan_json.py",
    "state_scan_markdown.py",
    "state_scan_md_render.py",
    "state_scan_md_table.py",
    "state_scan_parity.py",
    "state_scan_primitives.py",
    "state_scan_radar.py",
    "state_scan_results.py",
    "state_scan_types.py",
    "state_scan_validator.py",
)

EXPECTED_FORBIDDEN_IMPORTS = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.receipt_schema",
    "lib.formal.receipt_store",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)


class _StubCommitFileProvider(CommitFileProvider):
    """Minimal in-memory `CommitFileProvider` tracking read calls and errors."""

    def __init__(
        self,
        *,
        pre_map: dict[str, str | None] | None = None,
        post_map: dict[str, str | None] | None = None,
        fail_on_read: bool = False,
    ) -> None:
        self._pre = dict(pre_map or {})
        self._post = dict(post_map or {})
        self._fail = fail_on_read
        self.calls: list[tuple[str, str, str]] = []

    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        return self._post.get(rel_path) is not None

    def glob_nonempty_files(self, commit_sha: str,
                            pattern: str) -> tuple[str, ...]:
        return ()

    def read_blob_text(
        self,
        commit_sha: str,
        rel_path: str,
        *,
        max_bytes: int | None = None,
        encoding_errors: str = "replace",
    ) -> str | None:
        return self._post.get(rel_path)

    def read_pre_image(
        self,
        commit_sha: str,
        old_path: str,
        *,
        max_bytes: int | None = None,
        encoding_errors: str = "replace",
    ) -> str | None:
        self.calls.append(("pre", commit_sha, old_path))
        if self._fail:
            raise CommitFileProviderError(
                f"shallow graft missing parent of {commit_sha}",
                error_code="SHALLOW_HISTORY_BOUNDARY",
                remediation="Run git fetch --unshallow.",
            )
        return self._pre.get(old_path)

    def read_post_image(
        self,
        commit_sha: str,
        new_path: str,
        *,
        max_bytes: int | None = None,
        encoding_errors: str = "replace",
    ) -> str | None:
        self.calls.append(("post", commit_sha, new_path))
        if self._fail:
            raise CommitFileProviderError(
                f"blob too large for {new_path}",
                error_code="BLOB_TOO_LARGE",
                remediation="Raise max_blob_bytes.",
            )
        return self._post.get(new_path)

    def read_file_pair(
        self,
        commit_sha: str,
        *,
        old_path: str | None,
        new_path: str | None,
        max_bytes: int | None = None,
        encoding_errors: str = "replace",
    ) -> PrePostFilePair:
        return PrePostFilePair(old_path, new_path, None, None, None, None)

    def diff_trees(
        self,
        tree_a: str,
        tree_b: str,
        *,
        detect_renames: bool = True,
        detect_copies: bool = False,
    ) -> tuple[TreeDiffEntry, ...]:
        return ()

    def build_tree_snapshot_view(
        self,
        commit_sha: str,
        *,
        max_blob_bytes: int = 1024,
    ) -> TreeSnapshotView:
        return TreeSnapshotView(
            paths=frozenset(),
            blob_oids={},
            read_text_fn=lambda _: None,
        )


def _sample_files() -> dict[str, str]:
    return {
        "orders/intake.go":
            "package orders\nfunc expireCart() {\n  resetStatus()\n}\n",
        "orders/coupons.go":
            "package orders\nfunc redeemCoupon() bool { return true }\n",
        "billing/settlement.go":
            "package billing\nfunc releasePayout() {\n  commitPayout()\n}\n",
        "warehouse/labels.go":
            "package warehouse\nfunc requeueLabel() {\n  pushHead()\n}\n",
        "returns/batches.go":
            "package returns\nfunc closeBatch() {\n  slot >= maxSlot\n}\n",
        f"src/{UNICODE_TAG}.py":
            f"# header\ndef {UNICODE_TAG}(state):\n    return state\n",
    }


def _sample_report(*, include_sha: bool = False) -> StateScanReport:
    files = _sample_files()
    intake_src = files["orders/intake.go"]
    billing_src = files["billing/settlement.go"]
    file_sha = compute_text_sha256(intake_src) if include_sha else ""
    span_sha = (compute_span_sha256(billing_src, 2, 3) if include_sha else "")
    packages = (
        StateScanPackageSummary(
            package_id="intake",
            display_name="Order intake",
            package_paths=("orders/intake.go", "orders/coupons.go"),
            state_machines_before=3,
            state_machines_after=2,
            states_before=6,
            states_after=4,
            p0_count=0,
            p1_count=1,
            p2_count=0,
            excluded_count=1,
            deferred_count=0,
            owner_summary="Order intake owns cart reservation lifecycles.",
        ),
        StateScanPackageSummary(
            package_id="billing",
            display_name="Payment settlement",
            package_paths=("billing/settlement.go",),
            state_machines_before=2,
            state_machines_after=1,
            states_before=5,
            states_after=3,
            p0_count=1,
            p1_count=0,
            p2_count=0,
            excluded_count=0,
            deferred_count=1,
            owner_summary="Payment settlement manages fraud holds.",
        ),
        StateScanPackageSummary(
            package_id="warehouse",
            display_name="Warehouse fulfillment",
            package_paths=("warehouse/labels.go",),
            state_machines_before=2,
            state_machines_after=2,
            states_before=4,
            states_after=3,
            p0_count=0,
            p1_count=0,
            p2_count=0,
            owner_summary="Warehouse fulfillment dispatches parcel labels.",
        ),
    )
    entries = (
        StateScanEntry(
            entry_id="BUG-1",
            package_id="intake",
            severity="P1",
            category="explicit_state_machine",
            state_carrier="cart status column",
            trigger_event="expiration poll",
            failure_mode="Reopens canceled carts.",
            structural_fix="Exclude canceled status in update predicate.",
            direct_callers=("orders.RunPoller",),
            downstream_targets=("ledger.Store",),
            anchors=(StateScanAnchorRef(
                file_path="orders/intake.go",
                start_line=2,
                end_line=3,
                symbol_name="expireCart",
                formal_symbol="ExpireCart",
                enclosing_start_line=1,
                enclosing_end_line=4,
                expected_file_sha256=file_sha,
                expected_snippet="resetStatus()",
            ),),
            states_before=4,
            states_after=3,
        ),
        StateScanEntry(
            entry_id="GUARD-1",
            package_id="intake",
            severity="P2",
            category="implicit_composite_state",
            disposition="excluded_guarded",
            state_carrier="coupon epoch",
            anchors=(StateScanAnchorRef(file_path="orders/coupons.go",
                                        start_line=2,
                                        end_line=2,
                                        symbol_name="redeemCoupon"),),
            guard_note="Unique index blocks duplicate redemption.",
        ),
        StateScanEntry(
            entry_id="BUG-2",
            package_id="billing",
            severity="P0",
            category="cross_boundary_lifecycle",
            state_carrier="settlement phase and hold flag",
            trigger_event="concurrent hold",
            failure_mode="Blind write clears fraud hold.",
            structural_fix="Use conditional update with hold check.",
            anchors=(StateScanAnchorRef(
                file_path="billing/settlement.go",
                start_line=2,
                end_line=3,
                symbol_name="releasePayout",
                expected_span_sha256=span_sha,
            ),),
        ),
        StateScanEntry(
            entry_id="DEF-1",
            package_id="billing",
            severity="P2",
            category="implicit_composite_state",
            disposition="deferred",
            state_carrier="retry backoff counter",
            anchors=(StateScanAnchorRef(file_path="billing/settlement.go"),),
        ),
    )
    return StateScanReport(
        title="Order fulfillment lifecycle audit",
        commit_sha="0123456789abcdef0123456789abcdef01234567",
        packages=packages,
        entries=entries,
        declared_totals=StateScanTotals(
            p0_count=1,
            p1_count=1,
            p2_count=0,
            total_confirmed=2,
            excluded_count=1,
            deferred_count=1,
            subsystem_count=3,
            states_before=15,
            states_after=10,
        ),
        radar_counts={
            "intake": {
                "P0": 0,
                "P1": 1,
                "P2": 0
            },
            "billing": {
                "P0": 1,
                "P1": 0,
                "P2": 0
            },
            "warehouse": {
                "P0": 0,
                "P1": 0,
                "P2": 0
            },
        },
        simplification_titles=("Conditional settlement write",),
        slopchart_url="https://slopdoc.corp.google.com/c/chart42",
        executive_callout="Use conditional updates without merging lock tables.",
        metadata={"author": f"audit_{UNICODE_TAG}"},
    )


def _contract_markdown_report() -> str:
    return (
        "# Order fulfillment lifecycle audit and simplification plan\n\n"
        "Across 4 subsystems, the fulfillment service has 4 confirmed "
        "state-machine defects: 1 P0, 2 P1, and 1 P2. The "
        "[full state machine](https://slopdoc.corp.google.com/c/abc123) maps "
        "every audited transition.\n\n"
        "> [!IMPORTANT]\n"
        "> Introduce a shared pure transition kernel without merging locks.\n\n"
        "## Severity profile across subsystems\n\n"
        "```mermaid\n"
        "radar-beta\n"
        "  title Severity distribution across subsystems\n"
        '  axis intake["Order intake"], billing["Payment settlement"], '
        'warehouse["Warehouse fulfillment"], returns["Return handling"]\n'
        '  curve p0["P0 Critical"]{intake: 0, billing: 1, warehouse: 0, '
        "returns: 0}\n"
        '  curve p1["P1 High"]{intake: 1, billing: 0, warehouse: 1, '
        "returns: 0}\n"
        '  curve p2["P2 Medium"]{intake: 0, billing: 0, warehouse: 0, '
        "returns: 1}\n"
        "  showLegend true\n"
        "  max 2\n"
        "  graticule polygon\n"
        "```\n\n"
        "## Architectural simplifications\n\n"
        "### Replace split settlement checks with conditional transitions\n\n"
        "Keep sharded table locks intact while validating state predicates.\n\n"
        "```mermaid\n"
        "stateDiagram-v2\n"
        "  direction LR\n"
        '  state "Before: split check" as Before {\n'
        "    direction TB\n"
        "    [*] --> Verified\n"
        "    Verified --> FraudHold : concurrent hold\n"
        "    Verified --> PaidOut : blind write\n"
        "    FraudHold --> Overwritten : hold overwritten\n"
        "    Overwritten --> [*]\n"
        "    PaidOut --> [*]\n"
        "  }\n"
        '  state "After: conditional transition" as After {\n'
        "    direction TB\n"
        "    [*] --> PendingRelease\n"
        "    PendingRelease --> PaidOut : cleared\n"
        "    PendingRelease --> BlockedByHold : held\n"
        "    PaidOut --> [*]\n"
        "    BlockedByHold --> [*]\n"
        "  }\n"
        "```\n\n"
        "### Bound retry loop for permanent rejections\n\n"
        "Classify timeouts separately from validation rejections.\n\n"
        "```mermaid\n"
        "stateDiagram-v2\n"
        '  state "Before: unbounded retry" as Before {\n'
        "    [*] --> Dispatched\n"
        "    Dispatched --> Settled : ok\n"
        "    Dispatched --> Backoff : timeout\n"
        "    Backoff --> Dispatched : retry\n"
        "    Dispatched --> Requeue : bad request\n"
        "    Requeue --> Dispatched : spin\n"
        "  }\n"
        '  state "After: bounded retry" as After {\n'
        "    [*] --> Dispatched\n"
        "    Dispatched --> Settled : ok\n"
        "    Dispatched --> Dispatched : timeout under cap\n"
        "    Dispatched --> Quarantined : reject\n"
        "  }\n"
        "```\n\n"
        "## Confirmed findings by subsystem\n\n"
        "### Order intake\n\n"
        "Cart expiration flow.\n\n"
        "| ID | Severity | Component | Failure mode and impact | "
        "Structural fix |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| BUG-1 | P1 High | `orders/intake.go:2-3` | Reopens canceled carts. "
        "| Add exclusion list. |\n\n"
        "### Payment settlement\n\n"
        "Payout flow.\n\n"
        "| ID | Severity | Component | Failure mode and impact | "
        "Structural fix |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| BUG-2 | P0 Critical | `billing/settlement.go:2` | Overwrites hold. "
        "| Use conditional SQL. |\n\n"
        "### Warehouse fulfillment\n\n"
        "Label generation flow.\n\n"
        "| ID | Severity | Component | Failure mode and impact | "
        "Structural fix |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| BUG-3 | P1 High | `warehouse/labels.go:L2-L3` | Retry spin. | "
        "Classify rejections. |\n\n"
        "### Return handling\n\n"
        "Batch settlement flow.\n\n"
        "| ID | Severity | Component | Failure mode and impact | "
        "Structural fix |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| BUG-4 | P2 Medium | `returns/batches.go#L2-L3` | Off-by-one cap. | "
        "Use strict inequality. |\n\n"
        "<details>\n\n"
        "<summary>State machine census and verified guards</summary>\n\n"
        "| Subsystem | Component | State carrier | Audit disposition |\n"
        "| --- | --- | --- | --- |\n"
        "| Order intake | `orders/intake.go`, `orders/coupons.go` | status | "
        "1 confirmed |\n"
        "| Payment settlement | `billing/settlement.go` | phase | "
        "1 confirmed |\n\n"
        "```mermaid\n"
        "flowchart LR\n"
        "  A --> B\n"
        "```\n\n"
        "</details>\n")


class StateScanArchitectureTests(unittest.TestCase):
    """Enforces pure zero-I/O markers, LOC caps, exports, and isolation."""

    def test_all_modules_pure_zero_io_loc_and_markers(self) -> None:
        for name in STATE_SCAN_MODULES:
            path = FORMAL_DIR / name
            self.assertTrue(path.is_file(), f"Missing {name}")
            src = path.read_text(encoding="utf-8")
            loc = len(src.splitlines())
            self.assertLessEqual(
                loc,
                DEFAULT_MAX_FILE_LOC,
                f"{name} is {loc} LOC (> {DEFAULT_MAX_FILE_LOC})",
            )
            io_errs = validate_pure_zero_io_module(src,
                                                   f"src/lib/formal/{name}")
            self.assertEqual(io_errs, [], f"{name}: {io_errs}")
            tree = ast.parse(src, filename=name)
            markers = extract_module_policy_markers(tree, name)
            self.assertTrue(markers.pure_zero_io, name)
            self.assertEqual(markers.forbidden_dotted_imports,
                             EXPECTED_FORBIDDEN_IMPORTS, name)

    def test_facade_exports_and_isolated_import(self) -> None:
        self.assertEqual(SCHEMA_VERSION, "1.0")
        self.assertIn("1.0", SUPPORTED_SCHEMA_VERSIONS)
        self.assertEqual(DEFAULT_MIN_SUBSYSTEMS, 1)
        self.assertEqual(CONTRACT_MIN_SUBSYSTEMS, 3)
        self.assertEqual(DEFAULT_MAX_SUBSYSTEMS, 8)
        self.assertEqual(VALID_SEVERITIES, frozenset({"P0", "P1", "P2"}))
        self.assertEqual(
            VALID_CARRIER_CATEGORIES,
            frozenset({
                "explicit_state_machine",
                "implicit_composite_state",
                "cross_boundary_lifecycle",
            }),
        )
        self.assertEqual(
            VALID_SCAN_DISPOSITIONS,
            frozenset({"confirmed", "excluded_guarded", "deferred"}),
        )
        self.assertEqual(VALID_VIOLATION_SEVERITIES,
                         frozenset({"error", "warning"}))
        self.assertEqual(VALID_SOURCE_FORMATS,
                         frozenset({"report", "json", "markdown"}))
        self.assertEqual(SEVERITY_LABELS["P0"], "P0 Critical")
        self.assertTrue(
            SLOPCHART_URL_RE.fullmatch("http://slopdoc/c/abc_1-2.z"))
        self.assertTrue(SLOPCHART_URL_RE.fullmatch("https://slopdoc/c/a"))  # NOTYPO
        for bad_url in (
                "https://slopdoc/c/..",  # NOTYPO
                "https://slopdoc/c/.",  # NOTYPO
                "https://slopdoc/c/.abc",  # NOTYPO
                "https://slopdoc/c/abc.",  # NOTYPO
                "https://slopdoc/c/abc..def",  # NOTYPO
        ):
            self.assertIsNone(SLOPCHART_URL_RE.fullmatch(bad_url), bad_url)
        sm_ok = SLOPCHART_URL_RE.search("See https://slopdoc/c/abc123.")  # NOTYPO
        assert sm_ok is not None
        self.assertEqual(sm_ok.group(0), "https://slopdoc/c/abc123")  # NOTYPO
        for bad_prose in (
                "https://evil.com/?next=https://slopdoc/c/abc",  # NOTYPO
                "https://evil.com/https://slopdoc/c/abc",  # NOTYPO
                "See https://slopdoc/c/abc..def",  # NOTYPO
                "See https://slopdoc/c/abc/extra",  # NOTYPO
        ):
            self.assertIsNone(SLOPCHART_URL_RE.search(bad_prose), bad_prose)
        for sym in ss.__all__:
            self.assertTrue(hasattr(ss, sym), f"Missing export {sym!r}")
        src_root = str(FORMAL_DIR.parents[1])
        forbidden = (
            "commands",
            "workflows",
            "install",
            "lib.commit_file_provider",
            "lib.git_blob_provider",
            "lib.working_tree_file_provider",
            *EXPECTED_FORBIDDEN_IMPORTS,
        )
        probe = ("import json, sys\n"
                 "sys.path.insert(0, sys.argv[1])\n"
                 "import lib.formal.state_scan as ss\n"
                 "prefixes = tuple(json.loads(sys.argv[2]))\n"
                 "bad = sorted(m for m in sys.modules if "
                 "any(m == p or m.startswith(p + '.') for p in prefixes))\n"
                 "print(json.dumps({'bad': bad, 'count': len(ss.__all__)}))\n")
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-X",
                "utf8",
                "-c",
                probe,
                src_root,
                json.dumps(forbidden),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["bad"], [])
        self.assertEqual(data["count"], len(ss.__all__))


class StateScanPrimitivesTests(unittest.TestCase):
    """Covers `state_scan_primitives` validation, POSIX paths, and comments."""

    def test_normalize_severity_aliases_and_rejections(self) -> None:
        self.assertEqual(normalize_severity("P0"), "P0")
        self.assertEqual(normalize_severity("  p0   critical "), "P0")
        self.assertEqual(normalize_severity("P1 High"), "P1")
        self.assertEqual(normalize_severity("p1"), "P1")
        self.assertEqual(normalize_severity("P2 Medium"), "P2")
        for bad in ("", "  ", "P3", "high", "critical", 0, True, None):
            with self.assertRaises(ValueError):
                normalize_severity(bad)

    def test_strict_posix_path_and_mermaid_comment_helpers(self) -> None:
        self.assertFalse(has_unsafe_posix_path_chars("src/a.py"))
        self.assertEqual(
            normalize_strict_posix_path("./src//a.py", label="p"),
            "src/a.py",
        )
        file_url = "file://" + "/etc/passwd"  # NOTYPO
        http_url = "https://" + "evil.example/a.py"
        for bad in (
                " src/a.py",
                "src/a.py ",
                file_url,
                "./" + file_url,
                ".//" + file_url,
                http_url,
                r"orders\intake.go",
                "orders/",
                "/etc/passwd",
                "C:/win/a.py",
                ".//C:10",
                "a\nb.py",
                "a\rb.py",
                "../escape.py",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    normalize_strict_posix_path(bad, label="p")
        self.assertTrue(has_unsafe_posix_path_chars(file_url))
        self.assertEqual(
            strip_mermaid_comment('A --> B : "keep %% inside" %% drop'),
            'A --> B : "keep %% inside" ',
        )
        parsed_body = iter_mermaid_body_lines(
            (
                "",
                "---",
                "title: hidden frontmatter",
                "---",
                "%%{init:",
                "  {'theme': 'neutral'}",
                "}%%",
                "%%{init: {'theme': 'base'}}%%",
                "%% note",
                "%%{init: {}}%% %% comment",
                "%%{init: {}}%% %%{config: {}}%% stateDiagram-v2",
            ),
            start_line=1,
        )
        self.assertEqual(parsed_body, [(11, "stateDiagram-v2")])
        inline_dir = iter_mermaid_body_lines(
            ("%%{init:", "  {'theme': 'neutral'}", "}%% flowchart LR"),
            start_line=1,
        )
        self.assertEqual(inline_dir, [(3, "flowchart LR")])

    def test_sha256_helpers_and_crlf_normalization(self) -> None:
        self.assertEqual(require_optional_sha256("", label="sha"), "")
        self.assertEqual(require_optional_sha256("   ", label="sha"), "")
        valid = "0" * 64
        self.assertEqual(require_optional_sha256(f" {valid} ", label="sha"),
                         valid)
        for bad in ("A" * 64, "0" * 63, "0" * 65, "z" * 64, 123):
            with self.assertRaises(ValueError):
                require_optional_sha256(bad, label="sha")
        lf = f"line1\n{UNICODE_TAG}\nline3\n"
        crlf = f"line1\r\n{UNICODE_TAG}\r\nline3\r\n"
        self.assertEqual(compute_text_sha256(lf), compute_text_sha256(crlf))
        self.assertEqual(
            compute_span_sha256(lf, 2, 2),
            compute_span_sha256(crlf, 2, 2),
        )
        with self.assertRaises(ValueError):
            compute_text_sha256(123)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            compute_span_sha256(lf, True, 2)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            compute_span_sha256(lf, 3, 2)
        with self.assertRaises(ValueError):
            compute_span_sha256(lf, 1, 99)

    def test_freeze_helpers_and_collision_rejection(self) -> None:
        self.assertEqual(freeze_str_tuple([" a ", "b"], label="x"), ("a", "b"))
        for bad in ("abc", b"abc", bytearray(b"a"), {"a": 1}, 42):
            with self.assertRaises(ValueError):
                freeze_str_tuple(bad, label="x")
            with self.assertRaises(ValueError):
                freeze_typed_tuple(bad, str, label="y")
        with self.assertRaises(ValueError):
            freeze_str_tuple(["  "], label="x")
        with self.assertRaises(ValueError):
            freeze_typed_tuple([123], str, label="y")
        self.assertEqual(
            normalize_package_paths(["./a//b.py", "c.py"], label="p"),
            ("a/b.py", "c.py"),
        )
        for bad_paths in (
            ["a/b.py", "./a//b.py"],
            ["../secret.py"],
            ["./C:/win.py"],
            ["https://" + "evil.example/a.py"],
            [r"src\a.py"],
        ):
            with self.assertRaises(ValueError):
                normalize_package_paths(bad_paths, label="p")

    def test_freeze_radar_counts_and_metadata(self) -> None:
        rc = freeze_radar_counts({"pkg": {"p0 critical": 2, "P1": 0}})
        self.assertEqual(rc["pkg"]["P0"], 2)
        with self.assertRaises(TypeError):
            rc["pkg"] = {}  # type: ignore[index]
        with self.assertRaises(TypeError):
            rc["pkg"]["P0"] = 9  # type: ignore[index]
        for bad in (
            ["not-a-map"],
            {
                "pkg": "not-a-map"
            },
            {
                "a": {
                    "P0": 1
                },
                " a ": {
                    "P0": 2
                }
            },
            {
                "a": {
                    "P0": 1,
                    "p0 critical": 2
                }
            },
            {
                "a": {
                    "P0": True
                }
            },
            {
                "a": {
                    "P0": -1
                }
            },
        ):
            with self.assertRaises(ValueError):
                freeze_radar_counts(bad)
        meta = freeze_str_metadata({"k": UNICODE_TAG}, label="meta")
        self.assertEqual(meta["k"], UNICODE_TAG)
        with self.assertRaises(TypeError):
            meta["k"] = "x"  # type: ignore[index]
        for bad_meta in ("nope", {"a": "1", " a ": "2"}, {"a": 123}):
            with self.assertRaises(ValueError):
                freeze_str_metadata(bad_meta, label="meta")
        self.assertEqual(slugify_subsystem_label("  Order   Intake  "),
                         "order intake")


class StateScanDataclassTests(unittest.TestCase):
    """Covers immutability, hashability, and strict validation on dataclasses."""

    def test_anchor_ref_validation_and_conversion(self) -> None:
        ref = StateScanAnchorRef(
            file_path="./src//a.py",
            start_line=2,
            end_line=4,
            symbol_name=UNICODE_TAG,
            formal_symbol="Action",
            enclosing_start_line=1,
            enclosing_end_line=10,
            expected_snippet="a\r\nb",
        )
        self.assertEqual(ref.file_path, "src/a.py")
        self.assertEqual(ref.expected_snippet, "a\nb")
        self.assertEqual(ref.format_ref(), "src/a.py:2-4")
        self.assertIsInstance(ref, Hashable)
        self.assertIsInstance(hash(ref), int)
        sym = ref.to_symbol_anchor(anchor_id="A1")
        self.assertEqual(sym.symbol_name, UNICODE_TAG)
        self.assertEqual(sym.enclosing_end_line, 10)
        single = StateScanAnchorRef(file_path="src/a.py",
                                    start_line=5,
                                    end_line=5)
        self.assertEqual(single.format_ref(), "src/a.py:5")
        self.assertEqual(
            single.to_symbol_anchor(fallback_symbol="BUG-1").symbol_name,
            "BUG-1")
        with self.assertRaises(ValueError):
            single.to_symbol_anchor()
        file_only = StateScanAnchorRef(file_path="src/a.py")
        self.assertEqual(file_only.format_ref(), "src/a.py")
        with self.assertRaises(ValueError):
            file_only.to_symbol_anchor(fallback_symbol="x")
        with self.assertRaises(FrozenInstanceError):
            ref.file_path = "other.py"  # type: ignore[misc]
        bad_file_url = "file://" + "/etc/passwd"  # NOTYPO
        bad_cases = [
            dict(file_path="src/a.py", image_role="bogus"),
            dict(file_path="src/a.py", image_role=[]),
            dict(file_path="src/a.py", start_line=1),
            dict(file_path="src/a.py", end_line=2),
            dict(file_path="src/a.py", start_line=True, end_line=2),
            dict(file_path="src/a.py", start_line=0, end_line=1),
            dict(file_path="src/a.py", start_line=5, end_line=3),
            dict(file_path="src/a.py",
                 start_line=2,
                 end_line=3,
                 enclosing_start_line=1),
            dict(file_path="src/a.py",
                 enclosing_start_line=1,
                 enclosing_end_line=5),
            dict(file_path="src/a.py",
                 start_line=2,
                 end_line=4,
                 enclosing_start_line=3,
                 enclosing_end_line=5),
            dict(file_path="src/a.py", expected_span_sha256="a" * 64),
            dict(file_path="../escape.py"),
            dict(file_path=bad_file_url),
            dict(file_path=r"orders\intake.go"),
            dict(file_path="orders/"),
            dict(file_path="src/a.py", symbol_name=123),
        ]
        for kwargs in bad_cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    StateScanAnchorRef(**kwargs)  # type: ignore[arg-type]

    def test_entry_package_totals_and_report_validation(self) -> None:
        r = StateScanAnchorRef(file_path="a.py", start_line=1, end_line=1)
        ent = StateScanEntry(
            entry_id="E1",
            package_id="p",
            severity="P1 High",  # type: ignore[arg-type]
            category="explicit_state_machine",
            state_carrier="status",
            anchors=(r,),
            states_before=5,
            states_after=2,
        )
        self.assertEqual(ent.severity, "P1")
        self.assertTrue(ent.is_confirmed)
        self.assertEqual(ent.file_paths, frozenset({"a.py"}))
        self.assertEqual(ent.state_reduction, 3)
        self.assertIsInstance(hash(ent), int)
        for bad_cat in ("bogus", [], {}):
            with self.assertRaises(ValueError):
                StateScanEntry(
                    entry_id="E",
                    package_id="p",
                    severity="P0",
                    category=bad_cat,  # type: ignore[arg-type]
                    state_carrier="s")
        for bad_disp in ("bogus", [], {}):
            with self.assertRaises(ValueError):
                StateScanEntry(
                    entry_id="E",
                    package_id="p",
                    severity="P0",
                    category="explicit_state_machine",
                    disposition=bad_disp,  # type: ignore[arg-type]
                    state_carrier="s")
        with self.assertRaises(ValueError):
            StateScanEntry(
                entry_id="E",
                package_id="p",
                severity="P0",
                category="explicit_state_machine",
                state_carrier="s",
                anchors=(
                    StateScanAnchorRef("src/a.py", 1, 1),
                    StateScanAnchorRef("./src//a.py", 1, 1),
                ),
            )
        pkg = StateScanPackageSummary(
            package_id="p",
            display_name="Pkg",
            package_paths=("src/a.py",),
            states_before=6,
            states_after=4,
            p0_count=1,
            p1_count=2,
            p2_count=3,
            excluded_count=1,
            deferred_count=2,
        )
        self.assertEqual(pkg.confirmed_count, 6)
        self.assertEqual(pkg.total_entries, 9)
        self.assertEqual(pkg.reduction_delta, 2)
        self.assertIsInstance(hash(pkg), int)
        with self.assertRaises(ValueError):
            StateScanPackageSummary("p", "Pkg", p0_count=True)
        tot = StateScanTotals(1, 2, 3, 6, excluded_count=1)
        self.assertEqual(tot.excluded_count, 1)
        self.assertIsInstance(hash(tot), int)
        rep = _sample_report()
        self.assertNotIsInstance(rep, Hashable)
        self.assertEqual(rep.compute_confirmed_totals(), {
            "P0": 1,
            "P1": 1,
            "P2": 0,
            "total": 2,
        })
        with self.assertRaises(ValueError):
            StateScanReport(title="T", schema_version="9.9")
        with self.assertRaises(ValueError):
            StateScanReport(title="T",
                            declared_totals="bad")  # type: ignore[arg-type]

    def test_violation_and_validation_result_invariants(self) -> None:
        v = StateScanViolation(
            code="C",
            message="msg",
            remediation="fix",
            severity="warning",
            file_path="a.py",
            package_id="p",
            entry_id="E1",
            line=3,
            details={"k": "v"},
        )
        d = v.to_dict()
        self.assertEqual(d["file_path"], "a.py")
        self.assertEqual(d["package_id"], "p")
        self.assertEqual(d["entry_id"], "E1")
        self.assertEqual(d["line"], 3)
        self.assertEqual(d["details"], {"k": "v"})
        with self.assertRaises(TypeError):
            v.details["k"] = "x"  # type: ignore[index]
        v_min = StateScanViolation("C", "msg", "fix")
        self.assertNotIn("file_path", v_min.to_dict())
        for bad_sev in ("info", [], {}):
            with self.assertRaises(ValueError):
                StateScanViolation("C", "msg", "fix",
                                   severity=bad_sev)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            StateScanViolation("C", "msg", "fix",
                               details="bad")  # type: ignore[arg-type]
        ok_res = StateScanValidationResult(passed=True, violations=(v,))
        ok_res.raise_for_violations()
        self.assertEqual(len(ok_res.warnings), 1)
        self.assertEqual(len(ok_res.errors), 0)
        parsed_json = json.loads(ok_res.to_json(indent=0))
        self.assertTrue(parsed_json["passed"])
        self.assertEqual(parsed_json["warning_count"], 1)
        self.assertIn("\n", ok_res.to_json(indent=2))
        bad_res = StateScanValidationResult(passed=False, violations=(v_min,))
        with self.assertRaises(FormalGateError) as ctx:
            bad_res.raise_for_violations()
        self.assertEqual(ctx.exception.error_code,
                         "STATE_SCAN_VALIDATION_FAILED")
        for bad_kwargs in (
                dict(passed=True, violations=(v_min,)),
                dict(passed=False, violations=(v,)),
                dict(passed=True, source_format="xml"),
                dict(passed=True, source_format=[]),
                dict(passed=True, confirmed_totals="bad"),
                dict(passed=True, confirmed_totals={
                    "P0": 0,
                    "extra": 1
                }),
                dict(passed=True, confirmed_totals={
                    "P0": 0,
                    1: 2
                }),
                dict(passed=True, confirmed_totals={"P0": True}),
        ):
            with self.assertRaises(ValueError):
                StateScanValidationResult(**
                                          bad_kwargs)  # type: ignore[arg-type]


class StateScanJsonCodecTests(unittest.TestCase):
    """Covers strict JSON serialization, parsing, and fail-closed errors."""

    def test_roundtrip_all_fields_and_unicode(self) -> None:
        rep = _sample_report(include_sha=True)
        pre_anchor = StateScanAnchorRef(
            file_path=f"src/{UNICODE_TAG}.py",
            start_line=2,
            end_line=2,
            image_role="pre",
            symbol_name=UNICODE_TAG,
            formal_symbol="F",
            enclosing_start_line=1,
            enclosing_end_line=3,
            expected_file_sha256="a" * 64,
            expected_span_sha256="b" * 64,
            expected_snippet=UNICODE_TAG,
        )
        raw_a = anchor_to_dict(pre_anchor)
        self.assertEqual(anchor_from_dict(raw_a, label="a"), pre_anchor)
        self.assertEqual(
            entry_from_dict(entry_to_dict(rep.entries[0]), label="e"),
            rep.entries[0],
        )
        self.assertEqual(
            package_summary_from_dict(package_summary_to_dict(rep.packages[0]),
                                      label="p"),
            rep.packages[0],
        )
        assert rep.declared_totals is not None
        self.assertEqual(
            totals_from_dict(totals_to_dict(rep.declared_totals), label="t"),
            rep.declared_totals,
        )
        txt = serialize_state_scan_json(rep, indent=2)
        self.assertIn(UNICODE_TAG, txt)
        compact = serialize_state_scan_json(rep, indent=0)
        self.assertNotIn("\n", compact)
        restored = parse_state_scan_json(txt)
        self.assertEqual(restored.schema_version, rep.schema_version)
        self.assertEqual(restored.title, rep.title)
        self.assertEqual(restored.commit_sha, rep.commit_sha)
        self.assertEqual(restored.packages, rep.packages)
        self.assertEqual(restored.entries, rep.entries)
        self.assertEqual(restored.declared_totals, rep.declared_totals)
        self.assertEqual(
            {
                k: dict(v) for k, v in restored.radar_counts.items()
            },
            {
                k: dict(v) for k, v in rep.radar_counts.items()
            },
        )
        self.assertEqual(restored.simplification_titles,
                         rep.simplification_titles)
        self.assertEqual(restored.slopchart_url, rep.slopchart_url)
        self.assertEqual(restored.executive_callout, rep.executive_callout)
        self.assertEqual(dict(restored.metadata), dict(rep.metadata))
        no_tot = StateScanReport(title="Minimal")
        self.assertNotIn("declared_totals", report_to_dict(no_tot))
        self.assertEqual(
            report_from_dict(report_to_dict(no_tot)).title, "Minimal")

    def test_reject_malformed_duplicate_keys_unhashable_and_mixed_keys(
            self) -> None:
        with self.assertRaises(ValueError):
            report_to_dict("not-a-report")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            report_from_dict({1: "bad", "title": "T", "packages": []})
        file_url = "file://" + "/etc/passwd"  # NOTYPO
        bad_payloads = (
            123,
            "",
            "   ",
            "{bad",
            "[]",
            '{"title": "A", "title": "B", "packages": []}',
            '{"title": "A", "packages": [], "extra_field": 1}',
            '{"title": "A"}',
            '{"title": "A", "packages": "not-list"}',
            '{"title": "A", "packages": [{"package_id": "p", '
            '"display_name": "P", "states_before": NaN}]}',
            '{"title": "A", "packages": [{"package_id": "p", '
            '"display_name": "P", "states_before": Infinity}]}',
            '{"title": "A", "packages": [{"package_id": "p", '
            '"display_name": "P", "states_before": -Infinity}]}',
            '{"title": "A", "packages": [{"package_id": "p", '
            '"package_id": "q", "display_name": "P"}]}',
            '{"title": "A", "packages": [{"package_id": "p", '
            '"display_name": "P", "p0_count": true}]}',
            '{"title": "A", "packages": [{"package_id": "p", '
            '"display_name": "P", "package_paths": ["../escape"]}]}',
            '{"title": "A", "packages": [], "entries": [123]}',
            # Unhashable list/dict in enum positions must fail closed, never TypeError.
            '{"title": "T", "packages": [], "entries": [{"entry_id": "E1", '
            '"package_id": "p", "severity": "P0", "category": [], '
            '"state_carrier": "s"}]}',
            '{"title": "T", "packages": [], "entries": [{"entry_id": "E1", '
            '"package_id": "p", "severity": "P0", '
            '"category": "explicit_state_machine", "disposition": {}, '
            '"state_carrier": "s"}]}',
            '{"title": "T", "packages": [], "entries": [{"entry_id": "E1", '
            '"package_id": "p", "severity": "P0", '
            '"category": "explicit_state_machine", "state_carrier": "s", '
            '"anchors": [{"file_path": "a.py", "image_role": []}]}]}',
            json.dumps({
                "title":
                    "T",
                "packages": [],
                "entries": [{
                    "entry_id": "E1",
                    "package_id": "p",
                    "severity": "P0",
                    "category": "explicit_state_machine",
                    "state_carrier": "s",
                    "anchors": [{
                        "file_path": file_url
                    }],
                }],
            }),
        )
        for payload in bad_payloads:
            with self.subTest(payload=str(payload)[:60]):
                with self.assertRaises(FormalGateError) as ctx:
                    parse_state_scan_json(payload)  # type: ignore[arg-type]
                self.assertEqual(ctx.exception.error_code,
                                 "INVALID_STATE_SCAN_JSON")
        res = validate_state_scan_json(
            '{"title": "T", "packages": [], "entries": [{"entry_id": "E1", '
            '"package_id": "p", "severity": "P0", "category": [], '
            '"state_carrier": "s"}]}')
        self.assertFalse(res.passed)
        self.assertEqual(res.source_format, "json")
        self.assertEqual([e.code for e in res.errors],
                         ["INVALID_STATE_SCAN_JSON"])


class StateScanComponentAndMermaidTests(unittest.TestCase):
    """Covers `Component` cell anchors, `radar-beta`, and `stateDiagram-v2`."""

    def test_component_cell_valid_and_invalid_tokens(self) -> None:
        refs, errs = parse_component_cell(
            f"`orders/intake.go:88`, `orders/a.go:L10-L15`, "
            f"`orders/b.go#L4-L9`, `src/{UNICODE_TAG}.py`")
        self.assertEqual(errs, ())
        self.assertEqual(len(refs), 4)
        self.assertEqual((refs[0].start_line, refs[0].end_line), (88, 88))
        self.assertEqual((refs[1].start_line, refs[1].end_line), (10, 15))
        self.assertEqual((refs[2].start_line, refs[2].end_line), (4, 9))
        self.assertIsNone(refs[3].start_line)

        def _codes(raw: str) -> list[str]:
            _, v = parse_component_cell(raw, line=5)
            return [x.code for x in v]

        file_url = "file://" + "/etc/passwd"  # NOTYPO
        cases = (
            ("", ["MISSING_COMPONENT_PATH"]),
            ("   ,  ", ["MISSING_COMPONENT_PATH"]),
            ("`unclosed", ["MISSING_COMPONENT_PATH"]),
            ("``", ["MISSING_COMPONENT_PATH"]),
            ("orders/intake.go", ["MISSING_COMPONENT_PATH"]),
            ("`a.go` `b.go`", ["MISSING_COMPONENT_PATH"]),
            ("`a.go``b.go`", ["MISSING_COMPONENT_PATH"]),
            ("`a.go`,,`b.go`", ["MISSING_COMPONENT_PATH"]),
            (", `orders/intake.go`", ["MISSING_COMPONENT_PATH"]),
            ("`orders/intake.go`,", ["MISSING_COMPONENT_PATH"]),
            (", `orders/intake.go`,", ["MISSING_COMPONENT_PATH"]),
            (f"`{file_url}`", ["PATH_TRAVERSAL_IN_COMPONENT"]),
            (f"`./{file_url}#L1`", ["PATH_TRAVERSAL_IN_COMPONENT"]),
            ("`/abs/path.go:1`", ["PATH_TRAVERSAL_IN_COMPONENT"]),
            ("`C:/win/file.go:1`", ["PATH_TRAVERSAL_IN_COMPONENT"]),
            ("`./C:/win/file.go:1`", ["PATH_TRAVERSAL_IN_COMPONENT"]),
            ("`.//C:10`", ["PATH_TRAVERSAL_IN_COMPONENT"]),
            (r"`a\b.go`", ["PATH_TRAVERSAL_IN_COMPONENT"]),
            ("`orders/`", ["PATH_TRAVERSAL_IN_COMPONENT"]),
            ("`orders/:10`", ["PATH_TRAVERSAL_IN_COMPONENT"]),
            ("`orders/../secret.go:1`", ["PATH_TRAVERSAL_IN_COMPONENT"]),
            ("`a.go:bad`", ["INVALID_LINE_RANGE"]),
            ("`a.go:0`", ["INVALID_LINE_RANGE"]),
            ("`a.go:10-5`", ["INVALID_LINE_RANGE"]),
            ("`orders/intake.go#Lbad`", ["INVALID_LINE_RANGE"]),
            ("`orders/intake.go#L10-foo`", ["INVALID_LINE_RANGE"]),
            ("`orders/a.go:10#L2`", ["INVALID_LINE_RANGE"]),
            ("`#L1`", ["INVALID_LINE_RANGE"]),
            ("`:1`", ["INVALID_LINE_RANGE"]),
            ("`src/a.go:1`, `./src//a.go:1`", ["DUPLICATE_COMPONENT_ANCHOR"]),
        )
        for cell, expected in cases:
            with self.subTest(cell=cell):
                self.assertEqual(_codes(cell), expected)

    def test_radar_beta_keyed_positional_tabs_and_boundary_checks(self) -> None:
        chart, errs = parse_radar_beta(
            (
                "radar-beta %% header note",
                "  %% comment",
                "  title\tSeverity chart",
                f'  axis\ta["Alpha, 1"], b["{UNICODE_TAG}"]',
                '  curve\tp0["P0 Critical"]{0, 1}',
                '  curve p1["P1 High"]{1, 0}',
                '  curve p2["P2 Medium"]{0, 2}',
                "  showLegend true",
            ),
            start_line=10,
        )
        self.assertEqual(errs, ())
        assert chart is not None
        self.assertEqual(chart.title, "Severity chart")
        self.assertEqual(chart.axes[0], RadarAxis("a", "Alpha, 1"))
        self.assertEqual(chart.curves["a"]["P1"], 1)
        self.assertEqual(chart.curves["b"]["P2"], 2)

        # Reject p10/prefix clash, conflicting id/label, and empty interior slots.
        _, errs_conflict = parse_radar_beta(
            (
                "radar-beta",
                "  axis a, b",
                '  curve p0["P0"]{0, , 1}',
                '  curve p10["P10 Low"]{0, 0}',
                '  curve p0["P1 High"]{0, 0}',
                '  curve p2["P2"]{0, 0}',
            ),
            start_line=1,
        )
        self.assertEqual(
            sorted(v.code for v in errs_conflict),
            [
                "INVALID_SEVERITY",
                "INVALID_SEVERITY",
                "INVALID_SEVERITY",
                "RADAR_COUNT_MISMATCH",
            ],
        )

        # Keyed empty slot, mixed positional, unknown/dup key, dup curve, neg count.
        _, errs_bad = parse_radar_beta(
            (
                "radar-beta",
                '  axis a["A"], a["Dup"], "bad_token", ',
                "  curve bad_line",
                '  curve x["Unknown"]{a: 1}',
                '  curve p0["P0"]{a: 1, bad_pos, ghost: 1, a: 2, }',
                '  curve p0["P0"]{a: 0}',
                '  curve p1["P1"]{a: -1}',
                '  curve p2["P2"]{1, 2, 3}',
            ),
            start_line=1,
        )
        self.assertEqual(
            {v.code for v in errs_bad},
            {"RADAR_AXIS_MISMATCH", "INVALID_SEVERITY", "RADAR_COUNT_MISMATCH"},
        )

        # Missing keyed axis & non-int positional count.
        _, errs2 = parse_radar_beta(
            (
                "radar-beta",
                "  axis a, b",
                '  curve p0["P0"]{a: 1}',
                '  curve p1["P1"]{0, nope}',
            ),
            start_line=1,
        )
        self.assertEqual(
            {v.code for v in errs2},
            {"RADAR_AXIS_MISMATCH", "RADAR_COUNT_MISMATCH", "INVALID_SEVERITY"},
        )
        none_chart, zero_errs = parse_radar_beta(("radar-beta",), start_line=1)
        self.assertIsNone(none_chart)
        self.assertEqual(
            sorted(e.code for e in zero_errs),
            ["INVALID_SEVERITY", "RADAR_AXIS_MISMATCH"],
        )

    def test_state_diagram_v2_scc_invariance_and_braces(self) -> None:
        nested_ok = validate_state_diagram_block(
            (
                "---",
                "title: diagram",
                "---",
                "stateDiagram-v2 %% note",
                "  %% keep quoted; semicolon inside label",
                '  state "Before; init" as Before { %% header comment',
                '    state "Inner" as inner {',
                "      [*] --> S1",
                "      S1 --> S2 : go %% trailing; -> comment",
                "      S2 --> S1 : retry",
                "    }",
                "  } %% close before",
                '  state "After" as After {',
                "    [*] --> S1",
                "    S1 --> [*] : done",
                "  }",
            ),
            start_line=1,
        )
        self.assertEqual(nested_ok, ())

        # Naming-invariant cyclic rank: isomorphic renamed Before vs After fails.
        iso_errs = validate_state_diagram_block(
            (
                "stateDiagram-v2",
                "  state Before {",
                "    b --> c",
                "    c --> d",
                "    d --> b",
                "    b --> a",
                "    a --> c",
                "  }",
                "  state After {",
                "    b --> c",
                "    c --> d",
                "    d --> b",
                "    b --> z",
                "    z --> c",
                "  }",
            ),
            start_line=1,
        )
        self.assertEqual([v.code for v in iso_errs],
                         ["DEGENERATE_LINEAR_STATE_DIAGRAM"])

        # Duplicate identical edge line must NOT appear branching.
        dup_edge_errs = validate_state_diagram_block(
            (
                "stateDiagram-v2",
                "  state Before {",
                "    [*] --> A",
                "    A --> B",
                "    A --> B",
                "    B --> [*]",
                "  }",
                "  state After {",
                "    [*] --> A",
                "    A --> [*]",
                "  }",
            ),
            start_line=1,
        )
        self.assertEqual([v.code for v in dup_edge_errs],
                         ["DEGENERATE_LINEAR_STATE_DIAGRAM"])

        # Duplicate Before block, unclosed brace, stray closing brace.
        brace_errs = validate_state_diagram_block(
            (
                "stateDiagram-v2",
                "  A -> B ; C -> D",
                "  Before : invalid composite description",
                "  }",
                "  state Before {",
                "    [*] --> A",
                "    A --> B",
                "  }",
                "  state Before {",
                "    [*] --> C",
            ),
            start_line=1,
        )
        self.assertEqual(
            {v.code for v in brace_errs},
            {
                "BANNED_SEMICOLON_IN_STATE_DIAGRAM",
                "BANNED_SINGLE_ARROW_IN_STATE_DIAGRAM",
                "COMPOSITE_DESCRIPTION_LINE",
                "UNBALANCED_STATE_DIAGRAM_BRACE",
                "DUPLICATE_STATE_BLOCK",
                "MISSING_BEFORE_AFTER_COMPOSITE",
            },
        )


class StateScanMarkdownTests(unittest.TestCase):
    """Covers Markdown table parsing, contract rules, rendering, and guards."""

    def test_table_splitter_handles_escapes_and_multi_backticks(self) -> None:
        self.assertEqual(
            split_markdown_table_row(r"| BUG-1 | `a\|b` | foo\|bar | `c|d` |"),
            ["BUG-1", r"`a\|b`", "foo|bar", "`c|d`"],
        )
        self.assertEqual(
            split_markdown_table_row(r"| foo\\|bar | ``x|y`` |"),
            [r"foo\\", "bar", "``x|y``"],
        )
        self.assertEqual(
            split_markdown_table_row(r"| end\\|"),
            [r"end\\"],
        )
        self.assertEqual(split_markdown_table_row("a | b"), ["a", "b"])
        self.assertFalse(is_table_separator_row("no pipes here"))
        self.assertTrue(is_table_separator_row("| - | -- | :---: | ---: |"))
        self.assertIsNone(col_index(["A", "B"], "missing"))

    def test_renderer_roundtrip_escapes_multiline_and_dedups_anchors(
            self) -> None:
        with self.assertRaises(ValueError):
            render_state_scan_markdown("bad")  # type: ignore[arg-type]
        rep = _sample_report()
        md = render_state_scan_markdown(rep)
        res = validate_state_scan_markdown(md, file_texts=_sample_files())
        self.assertTrue(res.passed, [v.to_dict() for v in res.violations])
        self.assertEqual(res.confirmed_totals["total"], 2)
        self.assertEqual(res.verified_anchors, 6)

        # Render with empty package_paths, Unicode/quotes, multi-line callout,
        # CRLF title, unsafe/colliding package_ids, and dual pre/post anchors.
        complex_rep = StateScanReport(
            title=f'Unicode\r\n"{UNICODE_TAG}" audit',
            executive_callout="Line one\n\nLine two",
            packages=(
                StateScanPackageSummary(
                    package_id=f"mod {UNICODE_TAG}[1]",
                    display_name=f'Sub "{UNICODE_TAG}"',
                    p1_count=1,
                ),
                StateScanPackageSummary(
                    package_id=f"mod_{UNICODE_TAG}_1",
                    display_name="Sibling sub",
                    p1_count=0,
                ),
            ),
            entries=(StateScanEntry(
                entry_id="U-1",
                package_id=f"mod {UNICODE_TAG}[1]",
                severity="P1",
                category="explicit_state_machine",
                state_carrier="state\r\ncarrier",
                anchors=(
                    StateScanAnchorRef(
                        file_path=f"src/{UNICODE_TAG}.py",
                        start_line=2,
                        end_line=2,
                        image_role="pre",
                    ),
                    StateScanAnchorRef(
                        file_path=f"src/{UNICODE_TAG}.py",
                        start_line=2,
                        end_line=2,
                        image_role="post",
                    ),
                ),
            ),),
        )
        md_c = render_state_scan_markdown(complex_rep)
        self.assertIn("> Line one\n>\n> Line two", md_c)
        self.assertNotIn("\r", md_c)
        res_c = validate_state_scan_markdown(md_c, file_texts=_sample_files())
        self.assertTrue(res_c.passed, [v.to_dict() for v in res_c.violations])

        # Percent signs in package_id and pipes in display_name round-trip cleanly.
        pipe_rep = StateScanReport(
            title="Pipe and percent audit",
            packages=(StateScanPackageSummary(
                package_id="a%%b",
                display_name="Sub | Pipe",
                package_paths=("orders/intake.go",),
                p1_count=1,
            ),),
            entries=(StateScanEntry(
                entry_id="P-1",
                package_id="a%%b",
                severity="P1",
                category="explicit_state_machine",
                state_carrier="status",
                anchors=(StateScanAnchorRef("orders/intake.go", 2, 3),),
            ),),
        )
        md_pipe = render_state_scan_markdown(pipe_rep)
        self.assertIn('axis a_b["Sub | Pipe"]', md_pipe)
        self.assertIn("### Sub | Pipe\n\nLifecycle audit for Sub | Pipe.",
                      md_pipe)
        self.assertIn(r"| Sub \| Pipe |", md_pipe)
        res_pipe = validate_state_scan_markdown(md_pipe,
                                                file_texts=_sample_files())
        self.assertTrue(res_pipe.passed,
                        [v.to_dict() for v in res_pipe.violations])

        # Package with no anchors omits empty <details> table cleanly.
        solo = StateScanReport(
            title="Solo",
            packages=(StateScanPackageSummary("solo", "Solo"),),
        )
        md_min = render_state_scan_markdown(solo, include_radar=False)
        self.assertNotIn("<details>", md_min)
        parsed = parse_state_scan_markdown(md_min)
        self.assertIsInstance(parsed, ParsedMarkdownReport)
        self.assertEqual(parsed.violations, ())

    def test_full_contract_markdown_passes_strict_validator(self) -> None:
        v = StateScanValidator(
            min_subsystems=3,
            max_subsystems=8,
            require_radar_chart=True,
            require_contract_sections=True,
            require_slopchart=True,
        )
        res = validate_state_scan_markdown(_contract_markdown_report(),
                                           file_texts=_sample_files(),
                                           validator=v)
        self.assertTrue(res.passed, [x.to_dict() for x in res.violations])
        self.assertEqual(res.confirmed_totals, {
            "P0": 1,
            "P1": 2,
            "P2": 1,
            "total": 4,
        })
        self.assertEqual(res.source_format, "markdown")

    def test_mermaid_comment_frontmatter_and_commonmark_fence_bypass(
            self) -> None:
        # Leading comment/directive/frontmatter must NOT hide banned diagrams.
        for block in (
                "%% overview\nflowchart LR\n  A --> B",
                "%%{init: {'theme':'neutral'}}%%\ngraph",
                "%%{init: {'theme':'neutral'}}%% flowchart LR\n  A --> B",
                "%%{init:\n  {'theme':'neutral'}\n}%% graph",
                "---\ntitle: t\n---\narchitecture-beta",
        ):
            with self.subTest(block=block):
                md = (f"# Audit\n\n```mermaid\n{block}\n```\n\n"
                      "## Confirmed findings by subsystem\n\n### Sub\n")
                r = validate_state_scan_markdown(md)
                self.assertEqual([e.code for e in r.errors],
                                 ["BANNED_OVERVIEW_DIAGRAM"])

        # CommonMark §4.5: 4-space indented ``` inside fence must NOT close it.
        indented_fence = ("# Audit\n\n"
                          "```python\n"
                          "    ```\n"
                          "x = '`still_in_fence`'\n"
                          "   ```  \n\n"
                          "## Confirmed findings by subsystem\n\n"
                          "### Sub\n")
        self.assertTrue(validate_state_scan_markdown(indented_fence).passed)

        # Empty/comment-only mermaid fence is cleanly ignored.
        empty_fence = ("# Audit\n\n```mermaid\n%% only comment\n```\n\n"
                       "## Confirmed findings by subsystem\n\n### Sub\n")
        self.assertTrue(validate_state_scan_markdown(empty_fence).passed)

        # CommonMark §4.5: inline triple-backtick span must NOT swallow sections.
        inline_ticks = ("# Audit\n\n"
                        "```orders/intake.go``` is mentioned here.\n\n"
                        "## Confirmed findings by subsystem\n\n"
                        "### Sub\n\n"
                        "| ID | Severity | Component |\n"
                        "| -- | -- | -- |\n"
                        "| BUG-1 | P0 | `../escape.go:1` |\n")
        parsed = parse_state_scan_markdown(inline_ticks,
                                           check_backtick_hygiene=False)
        self.assertEqual(
            [v.code for v in parsed.violations],
            ["PATH_TRAVERSAL_IN_COMPONENT"],
        )

    def test_duplicate_table_columns_separator_width_and_monotonic_ids(
            self) -> None:
        md = ("# Audit\n\n"
              "## Confirmed findings by subsystem\n\n"
              "### Intake\n\n"
              "| Severity | Component |\n"
              "| -- | -- |\n"
              "| P1 | `orders/intake.go:2` |\n\n"
              "| Severity | Component |\n"
              "| - | - |\n"
              "| P2 | `orders/intake.go:3` |\n")
        parsed = parse_state_scan_markdown(md)
        assert parsed.report is not None
        self.assertEqual([e.entry_id for e in parsed.report.entries],
                         ["Intake-1", "Intake-2"])
        self.assertTrue(
            validate_state_scan_markdown(md, file_texts=_sample_files()).passed)

        dup_cols = (
            "# Audit\n\n"
            "## Confirmed findings by subsystem\n\n"
            "### Intake\n\n"
            "| ID | Severity | Severity | Component | Component |\n"
            "| --- | --- |\n"
            "| B1 | P0 | P1 | `orders/intake.go:2` | `../secret.go:1` |\n\n"
            "<DETAILS open>\n\n"
            "<summary>Appendix</summary>\n\n"
            "| Component | Component |\n"
            "| - | - |\n"
            "| `orders/intake.go` | `orders/intake.go` |\n\n"
            "</DETAILS>\n")
        p_dup = parse_state_scan_markdown(dup_cols)
        self.assertEqual(
            sorted(v.code for v in p_dup.violations),
            [
                "DUPLICATE_TABLE_COLUMN",
                "DUPLICATE_TABLE_COLUMN",
                "DUPLICATE_TABLE_COLUMN",
                "MALFORMED_TABLE_ROW",
                "PATH_TRAVERSAL_IN_COMPONENT",
            ],
        )

    def test_details_stack_and_summary_claims_parity(self) -> None:
        nested_unclosed = ("# Audit\n\n<details open>\n<details>\n</details>\n"
                           "## Confirmed findings by subsystem\n")
        self.assertEqual(
            [
                v.code
                for v in parse_state_scan_markdown(nested_unclosed).violations
            ],
            ["UNCLOSED_DETAILS"],
        )

        # Claims without inline P0/P1/P2 breakdown are still verified!
        no_breakdown = (
            "# Audit\n\n"
            "Across **99** subsystems, **42** confirmed defects.\n\n"
            "## Confirmed findings by subsystem\n\n"
            "### Intake\n")
        res_nb = validate_state_scan_markdown(no_breakdown)
        self.assertEqual(
            sorted(e.code for e in res_nb.errors),
            ["SUBSYSTEM_COUNT_MISMATCH", "TOTAL_COUNT_MISMATCH"],
        )

        # Callout line claim with label-first P0: N syntax & distraction prose.
        callout_md = ("# Audit\n\n"
                      "We fixed 99 defects last quarter.\n\n"
                      "> [!IMPORTANT]\n"
                      "> Across 1 subsystem, found **1** confirmed defect: "
                      "P0: 1, P1: 0, P2: 0.\n\n"
                      "## Confirmed findings by subsystem\n\n"
                      "### Intake\n\n"
                      "| ID | Severity | Component |\n"
                      "| --- | --- | --- |\n"
                      "| B1 | P0 | `orders/intake.go:2` |\n")
        res_call = validate_state_scan_markdown(callout_md,
                                                file_texts=_sample_files())
        self.assertTrue(res_call.passed,
                        [v.to_dict() for v in res_call.violations])

        # Historical generic defect count used when no "confirmed" phrase.
        hist_md = ("# Audit\n\n"
                   "Found 5 defects total.\n\n"
                   "## Confirmed findings by subsystem\n\n"
                   "### Intake\n")
        res_hist = validate_state_scan_markdown(hist_md)
        self.assertEqual([e.code for e in res_hist.errors],
                         ["TOTAL_COUNT_MISMATCH"])

        # Breakdown without explicit total falls back to sum(p0, p1, p2).
        sum_totals, sub_c, def_c = extract_summary_claims(
            ("1 P0, 2 P1, 3 P2 across 2 subsystems.",), ())
        self.assertIsNotNone(sum_totals)
        assert sum_totals is not None
        self.assertEqual(sum_totals.total_confirmed, 6)
        self.assertEqual(sum_totals.subsystem_count, 2)
        self.assertIsNone(sub_c)
        self.assertIsNone(def_c)

    def test_markdown_structural_and_hygiene_violations(self) -> None:
        bad_in = validate_state_scan_markdown(123)  # type: ignore[arg-type]
        self.assertEqual([e.code for e in bad_in.errors],
                         ["INVALID_MARKDOWN_INPUT"])
        empty_res = validate_state_scan_markdown("   \n")
        self.assertEqual([e.code for e in empty_res.errors], ["MISSING_TITLE"])

        md_bad = ("No top heading with em-dash \u2014 here and `tick`\n"
                  "> [!IMPORTANT] inline text\n"
                  "<details>inline</details>\n"
                  "</details>\n"
                  "<summary>**bold** `tick` <b>tag</b></summary>\n"
                  "## Appendix raw\n"
                  "```mermaid\n"
                  "radar-beta\n"
                  '  axis a["A"]\n'
                  '  curve p0["P0"]{a: 0}\n'
                  '  curve p1["P1"]{a: 0}\n'
                  '  curve p2["P2"]{a: 0}\n'
                  "```\n"
                  "```mermaid\n"
                  "radar-beta\n"
                  '  axis a["A"]\n'
                  '  curve p0["P0"]{a: 0}\n'
                  '  curve p1["P1"]{a: 0}\n'
                  '  curve p2["P2"]{a: 0}\n'
                  "```\n"
                  "```mermaid\n"
                  "sequenceDiagram\n"
                  "  A->>B: ping\n"
                  "```\n"
                  "~~~~text\n"
                  "~~~\n")
        parsed = parse_state_scan_markdown(md_bad)
        self.assertEqual(
            {e.code for e in parsed.violations},
            {
                "EM_DASH",
                "INLINE_BACKTICK_IN_PROSE",
                "ALERT_INLINE_BODY",
                "SINGLE_LINE_DETAILS_TAG",
                "UNCLOSED_DETAILS",
                "INVALID_SUMMARY_FORMAT",
                "UNCOLLAPSED_APPENDIX",
                "DUPLICATE_RADAR_CHART",
                "UNCLOSED_CODE_FENCE",
                "MISSING_TITLE",
            },
        )

        # Uncollapsed ## Appendix resets findings/simplifications section state.
        app_after_findings = ("# Audit\n\n"
                              "## Architectural simplifications\n\n"
                              "### Simp A\n\n"
                              "## Confirmed findings by subsystem\n\n"
                              "### Intake\n\n"
                              "## Appendix raw\n\n"
                              "| Key | Value |\n"
                              "| --- | --- |\n"
                              "| k | v |\n")
        p_app = parse_state_scan_markdown(app_after_findings)
        self.assertEqual([v.code for v in p_app.violations],
                         ["UNCOLLAPSED_APPENDIX"])
        assert p_app.report is not None
        self.assertEqual(p_app.report.entries, ())

        # Single-line <details><summary>...</summary> still updates details_stack.
        inline_open_details = (
            "# Audit\n\n"
            "## Confirmed findings by subsystem\n\n"
            "### Intake\n\n"
            "<details><summary>State machine census and verified guards"
            "</summary>\n\n"
            "| Subsystem | Component | Audit disposition |\n"
            "| --- | --- | --- |\n"
            "| Intake | `orders/intake.go:2` | 0 confirmed |\n\n"
            "</details>\n")
        p_det = parse_state_scan_markdown(inline_open_details)
        self.assertEqual([v.code for v in p_det.violations],
                         ["SINGLE_LINE_DETAILS_TAG"])
        self.assertEqual([a.format_ref() for a in p_det.census_anchors],
                         ["orders/intake.go:2"])

        # Embedded query-param slopchart URL rejected; trailing period accepted.
        slop_v = StateScanValidator(require_slopchart=True)
        bad_slop_md = ("# Audit\n\n"
                       "See https://evil.com/?next=https://slopdoc/c/abc\n\n"  # NOTYPO
                       "## Confirmed findings by subsystem\n\n"
                       "### Intake\n")
        self.assertEqual(
            [
                e.code
                for e in validate_state_scan_markdown(bad_slop_md,
                                                      validator=slop_v).errors
            ],
            ["MISSING_SLOPCHART_LINK"],
        )
        good_slop_md = ("# Audit\n\n"
                        "See https://slopdoc.corp.google.com/c/abc123.\n\n"
                        "## Confirmed findings by subsystem\n\n"
                        "### Intake\n")
        p_slop = parse_state_scan_markdown(good_slop_md)
        assert p_slop.report is not None
        self.assertEqual(p_slop.report.slopchart_url,
                         "https://slopdoc.corp.google.com/c/abc123")
        self.assertTrue(
            validate_state_scan_markdown(good_slop_md, validator=slop_v).passed)

        # Backtick in heading/header/non-component cell, missing cols, bad sev.
        md_tbl = ("# Title with `tick`\n\n"
                  "## Confirmed findings by subsystem\n\n"
                  "### Sub A\n\n"
                  "| ID | `Bad` |\n"
                  "| --- | --- |\n"
                  "| 1 | `x` |\n"
                  "| extra | col | count |\n\n"
                  "### Sub B\n\n"
                  "| ID | Severity | Component | Notes |\n"
                  "| --- | --- | --- | --- |\n"
                  "| BUG-1 | P9 | `orders/intake.go:2` | `oops` |\n")
        parsed_t = parse_state_scan_markdown(md_tbl)
        self.assertEqual(
            {e.code for e in parsed_t.violations},
            {
                "INLINE_BACKTICK_IN_PROSE",
                "INLINE_BACKTICK_IN_NON_COMPONENT_CELL",
                "MALFORMED_TABLE_ROW",
                "INVALID_SEVERITY",
                "MISSING_COMPONENT_PATH",
            },
        )

        # Per-subsection simplification check: 2 diagrams in A, 0 in B!
        per_sub_md = ("# Audit\n\n"
                      "## Architectural simplifications\n\n"
                      "### Sub A\n\n"
                      "```mermaid\n"
                      "stateDiagram-v2\n"
                      "  state Before {\n"
                      "    [*] --> A\n    A --> B\n    A --> C\n    C --> A\n"
                      "  }\n"
                      "  state After {\n"
                      "    [*] --> A\n    A --> B\n"
                      "  }\n"
                      "```\n\n"
                      "```mermaid\n"
                      "stateDiagram-v2\n"
                      "  state Before {\n"
                      "    [*] --> X\n    X --> Y\n    X --> Z\n"
                      "  }\n"
                      "  state After {\n"
                      "    [*] --> X\n    X --> Y\n"
                      "  }\n"
                      "```\n\n"
                      "### Sub B missing diagram\n\n"
                      "Prose only.\n\n"
                      "## Confirmed findings by subsystem\n\n"
                      "### Intake\n")
        strict_sec = StateScanValidator(require_contract_sections=True)
        r_ps = validate_state_scan_markdown(per_sub_md, validator=strict_sec)
        self.assertEqual([e.code for e in r_ps.errors],
                         ["MISSING_STATE_DIAGRAM"])
        self.assertIn("Sub B missing diagram", r_ps.errors[0].message)

        # Reordered radar axis emits RADAR_AXIS_MISMATCH exactly ONCE (no dup!).
        minimal_md = ("# Audit\n\n"
                      "0 confirmed defects: 0 P0, 0 P1, and 0 P2.\n\n"
                      "```mermaid\n"
                      "radar-beta\n"
                      '  axis a["One"], b["Two"]\n'
                      '  curve p0["P0"]{a: 0, b: 0}\n'
                      '  curve p1["P1"]{a: 0, b: 0}\n'
                      '  curve p2["P2"]{a: 0, b: 0}\n'
                      "```\n\n"
                      "## Confirmed findings by subsystem\n\n"
                      "### Two\n\n"
                      "### One\n")
        strict_all = StateScanValidator(
            require_radar_chart=True,
            require_contract_sections=True,
            require_slopchart=True,
        )
        r_mis = validate_state_scan_markdown(minimal_md, validator=strict_all)
        self.assertEqual(
            sorted(e.code for e in r_mis.errors),
            [
                "MISSING_SLOPCHART_LINK",
                "MISSING_STATE_DIAGRAM",
                "RADAR_AXIS_MISMATCH",
            ],
        )

        no_secs = validate_state_scan_markdown("# Just a title\n",
                                               validator=strict_all)
        self.assertEqual(
            {e.code for e in no_secs.errors},
            {
                "MISSING_RADAR_CHART",
                "MISSING_FINDINGS_SECTION",
                "MISSING_STATE_DIAGRAM",
                "MISSING_SLOPCHART_LINK",
                "SUBSYSTEM_COUNT_OUT_OF_RANGE",
            },
        )

        # Non-callable label_norm_fn must fail loudly with ValueError.
        bad_sum = MarkdownContractSummary(
            parsed_violations=(),
            radar_axis_labels=None,
            radar_start_line=None,
            findings_subsections=(),
            has_findings_section=True,
            has_simplifications_section=True,
            simplification_diagrams=1,
            missing_simplification_subsections=(),
            has_slopchart_link=True,
        )
        with self.assertRaises(ValueError):
            collect_markdown_contract_violations(
                bad_sum,
                require_radar_chart=False,
                require_contract_sections=False,
                require_slopchart=False,
                label_norm_fn=None,  # type: ignore[arg-type]
            )


class StateScanValidatorAndAnchorsTests(unittest.TestCase):
    """Covers `StateScanValidator`, parity checks, `StateAnchorChecker`, and Git."""

    def test_validator_option_bounds_and_text_map_validation(self) -> None:
        with self.assertRaises(ValueError):
            StateScanValidator(min_subsystems=5, max_subsystems=3)
        with self.assertRaises(ValueError):
            StateScanValidator(
                verify_symbol_tokens="yes")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            validate_state_scan_report("not-report")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            validate_text_map("bad",
                              label="file_texts")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            validate_text_map({"a.py": b"bytes"},
                              label="file_texts")  # type: ignore[dict-item]
        with self.assertRaises(ValueError):
            validate_text_map({
                "src/a.py": "x",
                "./src//a.py": "y"
            },
                              label="file_texts")
        self.assertIsNone(validate_text_map(None, label="file_texts"))

    def test_valid_report_and_non_markdown_contract_flags(self) -> None:
        rep = _sample_report(include_sha=True)
        strict = StateScanValidator(require_radar_chart=True,
                                    require_slopchart=True)
        res = validate_state_scan_report(rep,
                                         file_texts=_sample_files(),
                                         validator=strict)
        self.assertTrue(res.passed, [v.to_dict() for v in res.violations])
        self.assertEqual(res.verified_anchors, 4)
        self.assertEqual(res.checked_packages,
                         ("intake", "billing", "warehouse"))
        json_text = serialize_state_scan_json(rep)
        res_j = validate_state_scan_json(json_text,
                                         file_texts=_sample_files(),
                                         validator=strict)
        self.assertTrue(res_j.passed)
        self.assertEqual(res_j.source_format, "json")

        # Non-markdown inputs must enforce require_radar_chart & require_slopchart.
        bare_json = ('{"title": "T", "slopchart_url": "https://evil.com/x", '
                     '"packages": [{"package_id": "a", "display_name": "A"}]}')
        fail_j = validate_state_scan_json(bare_json, validator=strict)
        self.assertEqual(
            sorted(e.code for e in fail_j.errors),
            ["MISSING_RADAR_CHART", "MISSING_SLOPCHART_LINK"],
        )

    def test_anchor_failures_file_missing_oob_symbol_sha_snippet(self) -> None:
        files = _sample_files()
        missing_line = StateScanAnchorRef("missing/a.go", 1, 1, symbol_name="f")
        missing_file = StateScanAnchorRef("missing/b.go")
        oob = StateScanAnchorRef("orders/intake.go", 1, 99)
        bad_sym_line = StateScanAnchorRef("orders/intake.go",
                                          2,
                                          3,
                                          symbol_name="reset")
        bad_sym_file = StateScanAnchorRef("orders/intake.go",
                                          symbol_name="nonexistent")
        bad_sha = StateScanAnchorRef("orders/intake.go",
                                     2,
                                     3,
                                     expected_file_sha256="0" * 64,
                                     expected_span_sha256="f" * 64,
                                     expected_snippet="not present")
        uni_path = f"src/{UNICODE_TAG}.py"
        uni_ok = StateScanAnchorRef(
            uni_path,
            symbol_name=UNICODE_TAG,
            expected_file_sha256=compute_text_sha256(files[uni_path]),
            expected_snippet=f"def {UNICODE_TAG}",
        )
        rep = StateScanReport(
            title="Anchor checks",
            packages=(StateScanPackageSummary("p", "P", p1_count=1),),
            entries=(StateScanEntry(
                "E1",
                "p",
                "P1",
                "explicit_state_machine",
                "s",
                anchors=(missing_line, missing_file, oob, bad_sym_line,
                         bad_sym_file, bad_sha, uni_ok),
            ),),
        )
        res = validate_state_scan_report(rep, file_texts=files)
        self.assertEqual(
            sorted(v.code for v in res.errors),
            sorted([
                "ANCHOR_FILE_MISSING",
                "UNRESOLVED_COMPONENT_PATH",
                "ANCHOR_OUT_OF_BOUNDS",
                "ANCHOR_SYMBOL_NOT_FOUND",
                "ANCHOR_SYMBOL_NOT_FOUND",
                "ANCHOR_SHA_MISMATCH",
                "ANCHOR_SPAN_SHA_MISMATCH",
                "ANCHOR_SNIPPET_MISMATCH",
            ]),
        )
        self.assertEqual(res.verified_anchors, 1)

    def test_unverified_checksum_and_warning_suppression_guard(self) -> None:
        rep = StateScanReport(
            title="Checksums without text",
            packages=(StateScanPackageSummary("p", "P", p0_count=1),),
            entries=(StateScanEntry(
                "E1",
                "p",
                "P0",
                "explicit_state_machine",
                "s",
                anchors=(StateScanAnchorRef(
                    "orders/intake.go",
                    start_line=2,
                    end_line=2,
                    expected_snippet="expireCart",
                ),),
            ),),
        )
        self.assertEqual(
            [e.code for e in validate_state_scan_report(rep).errors],
            ["ANCHOR_TEXT_SOURCE_MISSING"],
        )
        self.assertTrue(
            validate_state_scan_report(
                rep,
                validator=StateScanValidator(fail_on_unverified_checksum=False),
            ).passed)

        # Warning-severity extra_violation MUST NOT suppress MISSING_COMPONENT_PATH.
        no_anchor_rep = StateScanReport(
            title="Empty anchor",
            packages=(StateScanPackageSummary("p", "P", p0_count=1),),
            entries=(StateScanEntry("E1", "p", "P0", "explicit_state_machine",
                                    "s"),),
        )
        warn_only = StateScanViolation(
            code="ADVISORY",
            message="note",
            remediation="none",
            severity="warning",
            entry_id="E1",
        )
        res_w = StateScanValidator().validate_report(
            no_anchor_rep, extra_violations=(warn_only,))
        self.assertFalse(res_w.passed)
        self.assertEqual([e.code for e in res_w.errors],
                         ["MISSING_COMPONENT_PATH"])

        # Pre/post snapshot source checking.
        pre_rep = StateScanReport(
            title="Pre anchor",
            packages=(StateScanPackageSummary("p", "P", p1_count=1),),
            entries=(StateScanEntry(
                "E1",
                "p",
                "P1",
                "explicit_state_machine",
                "s",
                anchors=(StateScanAnchorRef("orders/intake.go",
                                            1,
                                            2,
                                            image_role="pre",
                                            symbol_name="oldFn"),),
            ),),
        )
        self.assertEqual(
            [
                e.code for e in validate_state_scan_report(
                    pre_rep, file_texts=_sample_files()).errors
            ],
            ["ANCHOR_TEXT_SOURCE_MISSING"],
        )
        self.assertTrue(
            validate_state_scan_report(
                pre_rep,
                pre_texts={
                    "orders/intake.go": "pkg\nfunc oldFn() {}\n"
                },
            ).passed)

    def test_overlapping_package_paths_with_dot_and_hyphen_siblings(
            self) -> None:
        for sibling in ("src/auth.py", "src/auth-util"):
            with self.subTest(sibling=sibling):
                rep = StateScanReport(
                    title="ASCII trap",
                    packages=(
                        StateScanPackageSummary("a",
                                                "A",
                                                package_paths=("src/auth",)),
                        StateScanPackageSummary("c",
                                                "C",
                                                package_paths=(sibling,)),
                        StateScanPackageSummary(
                            "b", "B", package_paths=("src/auth/token.py",)),
                    ),
                )
                res = validate_state_scan_report(rep)
                self.assertEqual([e.code for e in res.errors],
                                 ["OVERLAPPING_PACKAGE_PATH"])
                self.assertTrue(
                    validate_state_scan_report(
                        rep,
                        validator=StateScanValidator(
                            allow_nested_package_paths=True),
                    ).passed)

    def test_parity_duplicates_totals_and_state_count_messages(self) -> None:
        # Individual and combined STATE_COUNT_INCREASE diagnostic messages.
        sm_only = StateScanReport(
            title="SM inc",
            packages=(StateScanPackageSummary(
                "p",
                "P",
                state_machines_before=1,
                state_machines_after=3,
                states_before=6,
                states_after=4,
            ),),
        )
        r_sm = validate_state_scan_report(sm_only)
        self.assertTrue(r_sm.passed)
        self.assertIn("state_machines 1->3", r_sm.warnings[0].message)
        self.assertNotIn("states 6->4", r_sm.warnings[0].message)

        rep = StateScanReport(
            title="Parity errors",
            packages=(
                StateScanPackageSummary("a",
                                        "A",
                                        package_paths=("pkg",),
                                        states_before=2,
                                        states_after=5,
                                        state_machines_before=1,
                                        state_machines_after=2,
                                        p0_count=9,
                                        excluded_count=3,
                                        deferred_count=2),
                StateScanPackageSummary("a", "A dup", package_paths=("pkg",)),
                StateScanPackageSummary("b", "B",
                                        package_paths=("pkg/sub.py",)),
            ),
            entries=(
                StateScanEntry("E1",
                               "a",
                               "P1",
                               "explicit_state_machine",
                               "s",
                               anchors=()),
                StateScanEntry("E1",
                               "missing_pkg",
                               "P2",
                               "explicit_state_machine",
                               "s",
                               anchors=(StateScanAnchorRef("x.py", 1, 1),)),
                StateScanEntry("E2",
                               "a",
                               "P2",
                               "explicit_state_machine",
                               "s",
                               disposition="excluded_guarded",
                               anchors=(StateScanAnchorRef("x.py", 1, 1),)),
            ),
            declared_totals=StateScanTotals(
                p0_count=1,
                p1_count=0,
                p2_count=0,
                total_confirmed=99,
                excluded_count=99,
                deferred_count=99,
                subsystem_count=7,
                states_before=99,
                states_after=99,
            ),
            radar_counts={
                "b": {
                    "P0": 1
                },
                "a": {
                    "P0": 0,
                    "P1": 9,
                    "P2": 0
                },
            },
        )
        v = StateScanValidator(
            min_subsystems=1,
            max_subsystems=2,
            require_monotonic_reduction=True,
            reject_duplicate_entry_anchors=True,
        )
        res = v.validate_report(rep)
        self.assertFalse(res.passed)
        self.assertEqual(
            {x.code for x in res.errors},
            {
                "SUBSYSTEM_COUNT_OUT_OF_RANGE",
                "DUPLICATE_PACKAGE_ID",
                "STATE_COUNT_INCREASE",
                "DUPLICATE_PACKAGE_PATH",
                "OVERLAPPING_PACKAGE_PATH",
                "DUPLICATE_ENTRY_ID",
                "UNKNOWN_PACKAGE_ID",
                "MISSING_COMPONENT_PATH",
                "DUPLICATE_ANCHOR_REF",
                "PACKAGE_COUNT_MISMATCH",
                "TOTAL_COUNT_MISMATCH",
                "SUBSYSTEM_COUNT_MISMATCH",
                "RADAR_AXIS_MISMATCH",
                "RADAR_COUNT_MISMATCH",
            },
        )
        self.assertEqual([w.code for w in res.warnings], ["MISSING_GUARD_NOTE"])

    def test_snapshot_loader_errors_and_real_git_repo(self) -> None:
        stub = _StubCommitFileProvider(
            pre_map={"a.py": "def old_sym():\n    pass\n"},
            post_map={"a.py": "def new_sym():\n    return 1\n"},
        )
        # Verify stub satisfies TreeSnapshotView signature cleanly.
        self.assertEqual(
            stub.build_tree_snapshot_view("deadbeef").paths, frozenset())
        loader = SnapshotTextLoader(
            file_texts={
                "src/a.py": "normalized\n",
                "deleted.py": None
            },
            pre_texts=None,
            commit_provider=None,
            commit_sha=None,
            max_blob_bytes=4096,
        )
        self.assertEqual(loader.load("post", "./src//a.py"), "normalized\n")
        self.assertEqual(loader.load("post", "src/a.py"), "normalized\n")
        self.assertIsNone(loader.load("post", "deleted.py"))
        with self.assertRaises(ValueError):
            loader.load("bogus", "src/a.py")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            SnapshotTextLoader(file_texts=None,
                               pre_texts=None,
                               commit_provider=None,
                               commit_sha=None,
                               max_blob_bytes=0)
        with self.assertRaises(FormalGateError) as no_src:
            loader.load("pre", "src/a.py")
        self.assertEqual(no_src.exception.error_code, "MISSING_TEXT_SOURCE")
        self.assertIn("pre_texts", no_src.exception.remediation)
        pre_only_loader = SnapshotTextLoader(
            file_texts=None,
            pre_texts={"src/a.py": "old\n"},
            commit_provider=None,
            commit_sha=None,
            max_blob_bytes=4096,
        )
        with self.assertRaises(FormalGateError) as no_post:
            pre_only_loader.load("post", "src/a.py")
        self.assertEqual(no_post.exception.error_code, "MISSING_TEXT_SOURCE")
        self.assertIn("file_texts", no_post.exception.remediation)
        self.assertNotIn("post_texts", no_post.exception.remediation)

        # Override precedence with commit_provider fallback.
        mixed = SnapshotTextLoader(file_texts={"a.py": "override\n"},
                                   pre_texts=None,
                                   commit_provider=stub,
                                   commit_sha="deadbeef",
                                   max_blob_bytes=4096)
        self.assertEqual(mixed.load("post", "a.py"), "override\n")
        self.assertEqual(mixed.load("pre", "a.py"),
                         "def old_sym():\n    pass\n")
        self.assertEqual(stub.calls, [("pre", "deadbeef", "a.py")])

        # Missing commit_sha and CommitFileProviderError via validate_state_scan_report.
        with self.assertRaises(FormalGateError) as ctx_sha:
            SnapshotTextLoader(file_texts=None,
                               pre_texts=None,
                               commit_provider=stub,
                               commit_sha="   ",
                               max_blob_bytes=4096)
        self.assertEqual(ctx_sha.exception.error_code, "MISSING_COMMIT_SHA")
        fail_stub = _StubCommitFileProvider(fail_on_read=True)
        err_rep = StateScanReport(
            title="Provider failure",
            commit_sha="abc123",
            packages=(StateScanPackageSummary("p", "P", p0_count=1),),
            entries=(StateScanEntry(
                "E1",
                "p",
                "P0",
                "explicit_state_machine",
                "s",
                anchors=(StateScanAnchorRef("a.py", 1, 1),),
            ),),
        )
        with self.assertRaises(FormalGateError) as ctx_err:
            validate_state_scan_report(err_rep, commit_provider=fail_stub)
        self.assertEqual(ctx_err.exception.error_code, "BLOB_TOO_LARGE")

        # Empty file & relaxed excluded parity checks.
        rep_empty = StateScanReport(
            title="Empty file",
            packages=(StateScanPackageSummary("p", "P", p1_count=1),),
            entries=(StateScanEntry(
                "E1",
                "p",
                "P1",
                "explicit_state_machine",
                "s",
                anchors=(StateScanAnchorRef("empty.py"),),
            ),),
        )
        self.assertTrue(
            validate_state_scan_report(rep_empty, file_texts={
                "empty.py": ""
            }).passed)
        rep_empty_line = StateScanReport(
            title="Empty line",
            packages=(StateScanPackageSummary("p", "P", p1_count=1),),
            entries=(StateScanEntry(
                "E1",
                "p",
                "P1",
                "explicit_state_machine",
                "s",
                anchors=(StateScanAnchorRef("empty.py", 1, 1),),
            ),),
        )
        self.assertEqual(
            [
                v.code for v in validate_state_scan_report(rep_empty_line,
                                                           file_texts={
                                                               "empty.py": ""
                                                           }).errors
            ],
            ["ANCHOR_OUT_OF_BOUNDS"],
        )
        rep_over = StateScanReport(
            title="Over excluded",
            packages=(StateScanPackageSummary("p", "P", excluded_count=0),),
            entries=(StateScanEntry(
                "G1",
                "p",
                "P2",
                "explicit_state_machine",
                "s",
                disposition="excluded_guarded",
                guard_note="mutex held",
                anchors=(StateScanAnchorRef("a.py"),),
            ),),
        )
        self.assertEqual(
            [
                e.code for e in validate_state_scan_report(
                    rep_over,
                    validator=StateScanValidator(
                        require_excluded_entry_parity=False),
                ).errors
            ],
            ["PACKAGE_COUNT_MISMATCH"],
        )

        # Full end-to-end verification using real GitBlobCommitFileProvider.
        with TempGitRepo() as repo:
            src_v1 = f"package demo\nfunc oldFn() {{}}\n// {UNICODE_TAG}\n"
            repo.commit_file("demo/state.go", src_v1, "init")
            src_v2 = f"package demo\nfunc {UNICODE_TAG}() {{}}\nreturn\n"
            sha = repo.commit_file("demo/state.go", src_v2,
                                   "update state machine")
            provider = GitBlobCommitFileProvider(repo.path)
            rep = StateScanReport(
                title="Real git repo scan",
                commit_sha=sha,
                packages=(StateScanPackageSummary(
                    package_id="demo",
                    display_name="Demo",
                    package_paths=("demo/state.go",),
                    p0_count=1,
                ),),
                entries=(StateScanEntry(
                    entry_id="BUG-1",
                    package_id="demo",
                    severity="P0",
                    category="explicit_state_machine",
                    state_carrier="demo state",
                    anchors=(
                        StateScanAnchorRef(
                            file_path="demo/state.go",
                            start_line=2,
                            end_line=2,
                            image_role="pre",
                            symbol_name="oldFn",
                        ),
                        StateScanAnchorRef(
                            file_path="demo/state.go",
                            start_line=2,
                            end_line=2,
                            image_role="post",
                            symbol_name=UNICODE_TAG,
                            expected_file_sha256=compute_text_sha256(src_v2),
                        ),
                    ),
                ),),
            )
            res = validate_state_scan_report(rep, commit_provider=provider)
            self.assertTrue(res.passed, [x.to_dict() for x in res.violations])
            self.assertEqual(res.verified_anchors, 2)

        # Direct verify_anchor_ref calls without pre-allocated checkers and
        # with a failing file-only SHA-256 digest check.
        direct_loader = SnapshotTextLoader(
            file_texts={"demo/a.go": "line1\nfunc targetFn() {}\n"},
            pre_texts=None,
            commit_provider=None,
            commit_sha=None,
            max_blob_bytes=4096,
        )
        direct_viols: list[StateScanViolation] = []
        direct_files: set[str] = set()
        self.assertEqual(
            verify_anchor_ref(
                StateScanAnchorRef("demo/a.go", 2, 2, symbol_name="targetFn"),
                loader=direct_loader,
                entry_id="D-1",
                package_id="demo",
                verify_symbol_tokens=True,
                require_anchor_text_source=True,
                fail_on_unverified_checksum=True,
                max_blob_bytes=4096,
                violations=direct_viols,
                checked_files=direct_files,
            ),
            1,
        )
        self.assertEqual(
            verify_anchor_ref(
                StateScanAnchorRef("demo/a.go", 2, 2),
                loader=direct_loader,
                entry_id="D-2",
                package_id="demo",
                verify_symbol_tokens=False,
                require_anchor_text_source=True,
                fail_on_unverified_checksum=True,
                max_blob_bytes=4096,
                violations=direct_viols,
                checked_files=direct_files,
            ),
            1,
        )
        self.assertEqual(direct_viols, [])
        self.assertEqual(
            verify_anchor_ref(
                StateScanAnchorRef("demo/a.go", expected_file_sha256="0" * 64),
                loader=direct_loader,
                entry_id="D-3",
                package_id="demo",
                verify_symbol_tokens=True,
                require_anchor_text_source=True,
                fail_on_unverified_checksum=True,
                max_blob_bytes=4096,
                violations=direct_viols,
                checked_files=direct_files,
            ),
            0,
        )
        self.assertEqual(direct_files, {"demo/a.go"})
        self.assertEqual([v.code for v in direct_viols],
                         ["ANCHOR_SHA_MISMATCH"])


if __name__ == "__main__":
    unittest.main()
