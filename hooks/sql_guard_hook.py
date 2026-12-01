#!/usr/bin/env python3
"""Universal PreToolUse SQL guardrail hook for VS Code Copilot, Copilot CLI, Claude Code, and Cursor.

Intercepts shell invocations of `bq query ...` (excluding `--dry_run`) and enforces:
1. Read-only wall: blocks non-SELECT/WITH DML/DDL statements (DROP, DELETE, UPDATE, MERGE, etc.).
2. Static anti-pattern gate: runs `tools.sql_tools.analyze()` and blocks queries at or above
   `SQL_GUARD_FAIL_SEVERITY` (default: `critical`, e.g. CROSS_JOIN / IMPLICIT_CROSS_JOIN).

Fails closed (exit 2 + harness-native JSON deny + stderr reason) on violations.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.sql_tools import analyze  # noqa: E402

SEVERITY_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}
FORBIDDEN_SQL_RE = re.compile(
    r"\b(insert|update|delete|merge|drop|create|alter|truncate|grant|revoke|call)\b",
    re.IGNORECASE,
)
STARTS_READONLY_RE = re.compile(r"^\s*(with|select)\b", re.IGNORECASE | re.DOTALL)
SHELL_SPLIT_RE = re.compile(r"(?:&&|\|\||;|\r?\n)")
CURSOR_PRE_EVENTS = {"beforeshellexecution", "beforereadfile", "beforetabfileread"}


def is_cursor_payload(payload: Dict[str, Any]) -> bool:
    event = str(payload.get("hook_event_name") or payload.get("hookEventName") or "").lower()
    return event in CURSOR_PRE_EVENTS or "cursor_version" in payload or "workspace_roots" in payload


def _extract_command(payload: Dict[str, Any]) -> str:
    tool_input = payload.get("tool_input")
    if tool_input is None:
        tool_input = payload.get("toolArgs")
    if isinstance(tool_input, str):
        try:
            parsed = json.loads(tool_input)
            if isinstance(parsed, dict):
                tool_input = parsed
        except ValueError:
            return tool_input
    if isinstance(tool_input, dict):
        for key in ("command", "CommandLine", "cmd", "script", "bash", "powershell"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return val
    val = payload.get("command")
    return val if isinstance(val, str) else ""


def _extract_bq_query_sql(segment: str) -> Tuple[Optional[str], bool]:
    """If segment invokes `bq query`, return (sql_text_or_None, is_dry_run)."""
    if not re.search(r"(?:^|\s)bq\s+query\b", segment):
        return None, False
    is_dry = bool(re.search(r"--dry[_-]run\b", segment, re.I))
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return segment, is_dry

    try:
        q_idx = tokens.index("query")
    except ValueError:
        return None, is_dry

    positional = []
    skip_next = False
    for tok in tokens[q_idx + 1 :]:
        if skip_next:
            skip_next = False
            continue
        if tok.startswith("-"):
            if "=" not in tok and tok in ("--project_id", "--location", "--format", "--max_rows", "--parameter"):
                skip_next = True
            continue
        positional.append(tok)

    sql = " ".join(positional).strip() if positional else None
    return sql, is_dry


def evaluate_command(cmd: str, fail_severity: str = "critical") -> Tuple[bool, Optional[str]]:
    threshold = SEVERITY_RANK.get(fail_severity.lower(), SEVERITY_RANK["critical"])
    for segment in (s.strip() for s in SHELL_SPLIT_RE.split(cmd) if s.strip()):
        sql, is_dry = _extract_bq_query_sql(segment)
        if not sql or is_dry:
            continue
        stripped = sql.strip().rstrip(";")
        if not STARTS_READONLY_RE.match(stripped) or FORBIDDEN_SQL_RE.search(stripped):
            return False, "SQL Guard: non-read-only BigQuery DDL/DML statement blocked. Run SELECT/WITH or use --dry_run."
        result = analyze(stripped)
        if SEVERITY_RANK.get(result.severity, 0) >= threshold:
            codes = ", ".join(iss.code for iss in result.issues)
            return False, f"SQL Guard: blocked {result.severity.upper()} BigQuery anti-pattern ({codes}). Rewrite or use --dry_run."
    return True, None


def _allow_response(is_cursor: bool) -> Dict[str, Any]:
    return {"permission": "allow"} if is_cursor else {}


def _deny_response(event_name: str, reason: str, *, is_cursor: bool) -> Dict[str, Any]:
    if is_cursor:
        return {"permission": "deny", "user_message": reason, "agent_message": reason}
    return {
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
        "hookSpecificOutput": {
            "hookEventName": event_name or "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }


def main() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        print("{}")
        return 0
    try:
        payload = json.loads(raw)
    except ValueError:
        reason = "SQL Guard: malformed JSON hook input; failing closed."
        print(json.dumps(_deny_response("PreToolUse", reason, is_cursor=False)))
        print(reason, file=sys.stderr)
        return 2

    if not isinstance(payload, dict):
        reason = "SQL Guard: hook input must be a JSON object; failing closed."
        print(json.dumps(_deny_response("PreToolUse", reason, is_cursor=False)))
        print(reason, file=sys.stderr)
        return 2

    event_name = str(payload.get("hook_event_name") or payload.get("hookEventName") or "PreToolUse")
    cursor_mode = is_cursor_payload(payload)
    cmd = _extract_command(payload)
    fail_sev = os.environ.get("SQL_GUARD_FAIL_SEVERITY", "critical")

    allowed, reason = evaluate_command(cmd, fail_severity=fail_sev)
    if not allowed:
        final_reason = reason or "SQL Guard: blocked unsafe query."
        print(json.dumps(_deny_response(event_name, final_reason, is_cursor=cursor_mode)))
        print(final_reason, file=sys.stderr)
        return 2

    print(json.dumps(_allow_response(cursor_mode)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
