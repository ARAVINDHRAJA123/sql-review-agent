#!/usr/bin/env python3
"""Universal PreToolUse SQL guardrail hook for VS Code Copilot, Copilot CLI, Claude Code, and Cursor.

Intercepts shell invocations of `bq query ...` (excluding `--dry_run`) and enforces:
1. Read-only wall: blocks non-SELECT/WITH DML/DDL statements (DROP, DELETE, UPDATE, MERGE, etc.).
2. Static anti-pattern gate: runs `tools.sql_tools.analyze()` and blocks queries at or above
   `SQL_GUARD_FAIL_SEVERITY` (default: `critical`, e.g. CROSS_JOIN / IMPLICIT_CROSS_JOIN).

Fails closed on violations: harness-native JSON deny + stderr reason + exit 2. GitHub Copilot CLI
only shows the reason from exit-0 JSON, so for it the deny exits 0.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
MAX_NESTING = 3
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


BQ_SUBCOMMANDS = {
    "query", "ls", "show", "head", "wait", "version", "help", "init", "shell", "info", "get-iam-policy",
    "rm", "mk", "load", "cp", "update", "insert", "partition", "truncate", "undelete", "cancel", "extract",
    "mkdef", "set-iam-policy", "add-iam-policy-binding", "remove-iam-policy-binding",
}
BQ_READ_ONLY_SUBCOMMANDS = {"query", "ls", "show", "head", "wait", "version", "help", "info", "get-iam-policy", "mkdef"}
QUERY_WRITE_FLAGS = (
    "--destination_table", "--replace", "--append_table", "--destination_schema",
    "--schema_update_option", "--destination_kms_key", "--flagfile",
)
SQL_START_RE = re.compile(
    r"^\s*(?:\(|select|with|insert|update|delete|merge|drop|create|alter|truncate|grant|revoke|call|declare"
    r"|begin|export|load|set|execute|assert)\b",
    re.IGNORECASE,
)
_SQL_LITERALS_AND_COMMENTS_RE = re.compile(
    r"'''[\s\S]*?'''|\"\"\"[\s\S]*?\"\"\"|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|--[^\n]*|#[^\n]*|/\*[\s\S]*?\*/"
)


def _tokens(segment: str) -> List[str]:
    try:
        lex = shlex.shlex(segment, posix=True)
        lex.whitespace_split = True
        lex.commenters = ""
        raw = list(lex)
    except ValueError:
        return []
    out: List[str] = []
    for tok in raw:
        if tok.startswith("#"):
            break
        out.append(tok)
    return out


def _is_dry_run(tokens: List[str]) -> bool:
    return any(t.lower() in ("--dry_run", "--dry_run=true", "--dry-run", "--dry-run=true") for t in tokens)


def _bq_invocations(tokens: List[str]) -> List[Tuple[str, List[str]]]:
    """Return (subcommand, args after subcommand) for every `bq` call in the token list."""
    calls: List[Tuple[str, List[str]]] = []
    for idx, tok in enumerate(tokens):
        if tok.replace("\\", "/").rsplit("/", 1)[-1].lower() not in ("bq", "bq.cmd", "bq.exe"):
            continue
        maybe_value = False
        for j in range(idx + 1, len(tokens)):
            t = tokens[j]
            if t in ("|", "||", "&&", ";"):
                break
            if t.startswith("-"):
                maybe_value = "=" not in t
                continue
            low = t.lower()
            if maybe_value and low not in BQ_SUBCOMMANDS:
                maybe_value = False
                continue
            end = next((k for k in range(j + 1, len(tokens)) if tokens[k] == "|"), len(tokens))
            calls.append((low, tokens[j + 1 : end]))
            break
    return calls


def strip_sql_literals_and_comments(sql: str) -> str:
    return _SQL_LITERALS_AND_COMMENTS_RE.sub(" ", sql)


def is_read_only_sql(sql: str) -> bool:
    stripped = sql.strip().rstrip(";")
    return bool(STARTS_READONLY_RE.match(stripped)) and not FORBIDDEN_SQL_RE.search(
        strip_sql_literals_and_comments(stripped)
    )


def _query_sql(args: List[str]) -> Optional[str]:
    parts = [a for a in args if not a.startswith("-") and (SQL_START_RE.match(a) or any(c.isspace() for c in a))]
    return " ".join(parts).strip() or None


def split_commands(cmd: str) -> List[str]:
    """Split a shell line into command segments.

    `&&`, `||`, `;`, `&`, newlines and parentheses split only outside quotes, so SQL such as
    `COUNT(*)` stays intact. `$(` and backticks split everywhere, because they run commands even
    inside double quotes. Pipes are kept so `... | bq query` is still seen as SQL from stdin.
    """
    segments: List[str] = []
    buf: List[str] = []
    quote: Optional[str] = None
    i = 0

    def flush() -> None:
        if "".join(buf).strip():
            segments.append("".join(buf).strip())
        buf.clear()

    while i < len(cmd):
        c, two = cmd[i], cmd[i : i + 2]
        if quote != "'" and (two == "$(" or c == "`"):
            flush()
            quote = None
            i += 2 if two == "$(" else 1
            continue
        if quote:
            buf.append(c)
            if c == "\\" and quote == '"' and i + 1 < len(cmd):
                buf.append(cmd[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in "'\"":
            quote = c
        elif two in ("&&", "||", "|&"):
            flush()
            i += 2
            continue
        elif c in ";&\n()":
            flush()
            i += 1
            continue
        buf.append(c)
        i += 1
    flush()
    return segments


def _nested_scripts(tokens: List[str]) -> List[str]:
    """Command strings run by `bash -c '...'`, `sh -lc "..."` or `eval ...` inside a segment."""
    nested: List[str] = []
    for idx, tok in enumerate(tokens):
        name = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if name == "eval":
            nested.append(" ".join(tokens[idx + 1 :]))
        elif name in SHELLS:
            for j in range(idx + 1, len(tokens)):
                t = tokens[j]
                if t.startswith("-") and not t.startswith("--") and "c" in t[1:]:
                    if j + 1 < len(tokens):
                        nested.append(tokens[j + 1])
                    break
                if not t.startswith("-"):
                    break
    return nested


def evaluate_command(cmd: str, fail_severity: str = "critical", _depth: int = 0) -> Tuple[bool, Optional[str]]:
    threshold = SEVERITY_RANK.get(fail_severity.lower(), SEVERITY_RANK["critical"])
    for segment in split_commands(cmd):
        if not re.search(r"\bbq(?:\.cmd|\.exe)?\b", segment, re.I):
            continue
        tokens = _tokens(segment)
        if not tokens:
            return False, "SQL Guard: could not parse `bq` command (unbalanced quotes); failing closed."
        for script in _nested_scripts(tokens):
            if _depth >= MAX_NESTING:
                return False, "SQL Guard: too many nested shells around `bq`; failing closed."
            allowed, reason = evaluate_command(script, fail_severity, _depth + 1)
            if not allowed:
                return allowed, reason
        for sub, args in _bq_invocations(tokens):
            if sub not in BQ_READ_ONLY_SUBCOMMANDS:
                return False, f"SQL Guard: `bq {sub}` modifies BigQuery resources and is blocked (read-only wall)."
            if sub != "query":
                continue
            dry = _is_dry_run(args) or _is_dry_run(tokens)
            if not dry and any(a.split("=", 1)[0].lower() in QUERY_WRITE_FLAGS for a in args):
                return False, "SQL Guard: `bq query` writing to a destination table (or using --flagfile) is blocked."
            sql = _query_sql(args)
            if sql is None:
                if dry:
                    continue
                return False, "SQL Guard: `bq query` SQL from stdin or a file cannot be verified; pass the SQL inline."
            if dry:
                continue
            if not is_read_only_sql(sql):
                return False, "SQL Guard: non-read-only BigQuery DDL/DML statement blocked. Run SELECT/WITH or use --dry_run."
            result = analyze(sql.strip().rstrip(";"))
            if SEVERITY_RANK.get(result.severity, 0) >= threshold:
                codes = ", ".join(iss.code for iss in result.issues)
                return False, f"SQL Guard: blocked {result.severity.upper()} BigQuery anti-pattern ({codes}). Rewrite or use --dry_run."
    return True, None


def is_copilot_cli_payload(payload: Dict[str, Any]) -> bool:
    """GitHub Copilot CLI sends Claude-shaped payloads but, unlike Claude Code, no `transcript_path`.

    Copilot CLI drops stdout on exit 2 and shows only "hook exited with code 2", so for it a deny is
    exit 0 plus the top-level `permissionDecision` JSON, which it shows with the reason. Misdetection
    in either direction still blocks: Claude Code honours the same JSON on exit 0, Copilot denies on exit 2.
    """
    if "transcript_path" in payload or "transcriptPath" in payload:
        return False
    return "timestamp" in payload or "toolName" in payload or "toolArgs" in payload


def _deny_exit_code(payload: Dict[str, Any], is_cursor: bool) -> int:
    return 0 if not is_cursor and is_copilot_cli_payload(payload) else 2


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
        return _deny_exit_code(payload, cursor_mode)

    print(json.dumps(_allow_response(cursor_mode)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
