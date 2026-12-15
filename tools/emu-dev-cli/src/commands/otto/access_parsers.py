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

"""Pure output parsers and result models for Ganpati/aclcheck/troubleshoot."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import re
from typing import Any

from commands.otto.cli_tools import first_non_empty_line

STATE_SERVING = "serving"
STATE_PROPAGATING = "propagating"
STATE_MISSING = "missing"
STATE_ERROR = "error"
STATE_UNCONFIGURED = "unconfigured"

_VALID_ACLCHECK_VERDICTS: frozenset[str] = frozenset({"OK", "Denied", "Eligible"})
_ACLCHECK_LINE_RE = re.compile(r"^\s*([^\s:]+)\s*:\s*([A-Za-z]+)\s*$")
_TROUBLESHOOT_PASS_RE = re.compile(
    r"\[PASS\].*?member of\s+mdb/([a-zA-Z0-9._-]+)"
)
_TROUBLESHOOT_ELIGIBLE_RE = re.compile(
    r"\[FAIL\].*?ELIGIBLE.*?for\s+mdb/([a-zA-Z0-9._-]+)"
)
_TROUBLESHOOT_FAIL_RE = re.compile(
    r"\[FAIL\].*?NOT a member of\s+mdb/([a-zA-Z0-9._-]+)"
)
_TROUBLESHOOT_ERR_RE = re.compile(
    r"\[ERROR\]\s+Failed to check\s+mdb/([a-zA-Z0-9._-]+)\s*:\s*(.+)$"
)
_TROUBLESHOOT_GERRIT_PASS_RE = re.compile(
    r"\[PASS\]\s+Gerrit account\s+'[^']+'\s+exists(?:\s*\(account_id:\s*([0-9]+)\))?"
)
_TROUBLESHOOT_GERRIT_FAIL_RE = re.compile(
    r"\[FAIL\]\s+Gerrit account\s+'[^']+'\s+NOT found"
)
_TROUBLESHOOT_GERRIT_ERR_RE = re.compile(
    r"\[ERROR\]\s+gob-curl failed[^:]*:\s*(.+)$"
)
_TROUBLESHOOT_PROPOSED_RE = re.compile(
    r"\[PROPOSED\]\s+Proposal\s+([0-9]+)\s+\(ADD\s+%([a-zA-Z0-9._-]+)\.prod\)"
    r"(?:\s*[—-]+\s*(\S+))?"
)
_GANPATI_CREATED_RE = re.compile(r"^\s*Created:\s*(\S+)\s*$", re.MULTILINE)
_GANPATI_MEMBER_ID_RE = re.compile(r"^\s*ID:\s*([0-9]+)\b", re.MULTILINE)
_GANPATI_TYPE_RE = re.compile(r"^\s*Type:\s*(\S+)\s*$", re.MULTILINE)
_GANPATI_ANCESTOR_RE = re.compile(
    r"^\s*GRP\s+[0-9]+\s*:\s*%([a-zA-Z0-9._-]+)\.prod\b", re.MULTILINE
)
_GANPATI_PROPOSAL_RE = re.compile(
    r"^\s*PRP\s+([0-9]+)\s*:\s*ADD\s+MEM\s+[0-9]+\s*:\s*INCLUDE\s+\S+\s+"
    r"(?:IN|FOR)\s+%([a-zA-Z0-9._-]+)\.prod\b",
    re.MULTILINE,
)


@dataclass(frozen=True)
class ProposalRef:
    """In-flight Ganpati membership proposal reference."""

    proposal_id: str
    url: str = ""


@dataclass(frozen=True)
class GerritAccountStatus:
    """Result of checking an agent's Gerrit account existence."""

    exists: bool | None
    account_id: str | None = None
    source: str = ""
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serializes this Gerrit account status for JSON output."""
        if self.error:
            state = STATE_ERROR
        elif self.exists is None:
            state = STATE_UNCONFIGURED
        elif self.exists:
            state = STATE_SERVING
        else:
            state = STATE_MISSING
        out: dict[str, Any] = {
            "state": state,
            "exists": self.exists,
            "account_id": self.account_id,
            "source": self.source,
        }
        if self.error:
            out["error"] = self.error
        return out


@dataclass(frozen=True)
class AccessProbeResult:
    """3-state (`serving` / `propagating` / `missing` / `error`) group verdict."""

    access_id: str
    label: str
    group: str
    required: bool
    state: str
    aclcheck: str
    created_at: str | None = None
    proposal_id: str | None = None
    proposal_url: str | None = None
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serializes this access check result for JSON output."""
        out: dict[str, Any] = {
            "label": self.label,
            "group": self.group,
            "required": self.required,
            "state": self.state,
            "aclcheck": self.aclcheck,
        }
        if self.created_at:
            out["created_at"] = self.created_at
        if self.proposal_id:
            out["proposal_id"] = self.proposal_id
        if self.proposal_url:
            out["proposal_url"] = self.proposal_url
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass
class TroubleshootParsed:
    """Structured results parsed from `troubleshoot_agent_identity.sh`."""

    acl_verdicts: dict[str, str] = field(default_factory=dict)
    acl_errors: dict[str, str] = field(default_factory=dict)
    proposals: dict[str, ProposalRef] = field(default_factory=dict)
    gerrit: GerritAccountStatus | None = None


def _parse_single_aclcheck(
    stdout: str, stderr: str, returncode: int, ldap: str
) -> tuple[dict[str, str], str | None]:
    stripped = (stdout or "").strip()
    if returncode == 0 and (not stripped or stripped.startswith("OK")):
        return {ldap: "OK"}, None
    if returncode == 2 or stripped.startswith("Eligible"):
        return {ldap: "Eligible"}, None
    if returncode == 1 and stripped.startswith("Denied"):
        return {ldap: "Denied"}, None
    match = _ACLCHECK_LINE_RE.match(stripped)
    if match and match.group(1) == ldap and match.group(2) in _VALID_ACLCHECK_VERDICTS:
        return {ldap: match.group(2)}, None
    err = first_non_empty_line(stderr) or first_non_empty_line(stdout)
    return {ldap: "Error"}, err or f"aclcheck exited {returncode} for '{ldap}'"


def parse_aclcheck_output(
    stdout: str,
    stderr: str,
    returncode: int,
    ldaps: Sequence[str],
) -> tuple[dict[str, str], str | None]:
    """Parses single- or multi-principal `aclcheck` output."""
    if not ldaps:
        return {}, None
    if len(ldaps) == 1:
        return _parse_single_aclcheck(stdout, stderr, returncode, ldaps[0])

    expected = set(ldaps)
    verdicts: dict[str, str] = {}
    for line in (stdout or "").splitlines():
        match = _ACLCHECK_LINE_RE.match(line)
        if not match:
            continue
        principal, verdict = match.group(1), match.group(2)
        if principal in expected and verdict in _VALID_ACLCHECK_VERDICTS:
            verdicts[principal] = verdict

    parsed_any = bool(verdicts)
    missing = [ldap for ldap in ldaps if ldap not in verdicts]
    for ldap in missing:
        verdicts[ldap] = "Error"
    if not missing:
        return verdicts, None
    err = (
        first_non_empty_line(stderr)
        or ("" if parsed_any else first_non_empty_line(stdout))
        or f"aclcheck exited {returncode} without verdicts for {', '.join(missing)}"
    )
    return verdicts, err


def parse_troubleshoot_output(stdout: str) -> TroubleshootParsed:
    """Parses read-only output from `troubleshoot_agent_identity.sh`."""
    parsed = TroubleshootParsed()
    for line in (stdout or "").splitlines():
        if match := _TROUBLESHOOT_PASS_RE.search(line):
            parsed.acl_verdicts[match.group(1)] = "OK"
            continue
        if match := _TROUBLESHOOT_ELIGIBLE_RE.search(line):
            parsed.acl_verdicts[match.group(1)] = "Eligible"
            continue
        if match := _TROUBLESHOOT_FAIL_RE.search(line):
            parsed.acl_verdicts[match.group(1)] = "Denied"
            continue
        if match := _TROUBLESHOOT_ERR_RE.search(line):
            parsed.acl_verdicts[match.group(1)] = "Error"
            parsed.acl_errors[match.group(1)] = match.group(2).strip()
            continue
        if match := _TROUBLESHOOT_GERRIT_PASS_RE.search(line):
            parsed.gerrit = GerritAccountStatus(
                exists=True,
                account_id=match.group(1) or None,
                source="troubleshoot_script",
            )
            continue
        if _TROUBLESHOOT_GERRIT_FAIL_RE.search(line):
            parsed.gerrit = GerritAccountStatus(
                exists=False, account_id=None, source="troubleshoot_script"
            )
            continue
        if match := _TROUBLESHOOT_GERRIT_ERR_RE.search(line):
            parsed.gerrit = GerritAccountStatus(
                exists=None,
                source="troubleshoot_script",
                error=match.group(1).strip(),
            )
            continue
        if match := _TROUBLESHOOT_PROPOSED_RE.search(line):
            prp_id = match.group(1)
            group = match.group(2)
            url = (
                match.group(3)
                or f"https://ganpati2.corp.google.com/proposal/{prp_id}"
            )
            parsed.proposals[group] = ProposalRef(proposal_id=prp_id, url=url)
    return parsed


def parse_ganpati_membership_show(stdout: str) -> tuple[bool, str | None]:
    """Returns `(exists_as_include, created_timestamp)` from `membership show`."""
    if not (stdout or "").strip():
        return False, None
    type_match = _GANPATI_TYPE_RE.search(stdout)
    if type_match and type_match.group(1).upper() != "INCLUDE":
        return False, None
    has_id = bool(_GANPATI_MEMBER_ID_RE.search(stdout))
    created_match = _GANPATI_CREATED_RE.search(stdout)
    created = created_match.group(1) if created_match else None
    return (has_id or bool(created) or bool(type_match)), created


def parse_ganpati_ancestors(stdout: str) -> frozenset[str]:
    """Returns prod group names (without `%` and `.prod`) from `ancestors`."""
    return frozenset(
        match.group(1) for match in _GANPATI_ANCESTOR_RE.finditer(stdout or "")
    )


def parse_ganpati_proposals(stdout: str) -> dict[str, ProposalRef]:
    """Returns `{group_name: ProposalRef}` for `ADD` `INCLUDE` proposals."""
    proposals: dict[str, ProposalRef] = {}
    for match in _GANPATI_PROPOSAL_RE.finditer(stdout or ""):
        prp_id = match.group(1)
        group = match.group(2)
        proposals[group] = ProposalRef(
            proposal_id=prp_id,
            url=f"https://ganpati2.corp.google.com/proposal/{prp_id}",
        )
    return proposals
