"""Tests for offline CI/PR reviewer and universal multi-IDE PreToolUse SQL guard hook."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import ci_review
from hooks import sql_guard_hook

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_SCRIPT = REPO_ROOT / "hooks" / "sql_guard_hook.py"


def test_ci_review_markdown_and_json_exit_codes(tmp_path: Path) -> None:
    good = tmp_path / "good.sql"
    good.write_text("SELECT user_id FROM `proj.ds.events` WHERE _PARTITIONDATE = '2026-01-01' LIMIT 100;", encoding="utf-8")

    bad = tmp_path / "bad.sql"
    bad.write_text("SELECT * FROM `proj.ds.a` CROSS JOIN `proj.ds.b`;", encoding="utf-8")

    res_good = ci_review.review_files([str(good)])
    assert res_good[0]["severity"] == "none"
    assert ci_review.main([str(good), "--fail-on", "high"]) == 0

    res_bad = ci_review.review_files([str(bad)])
    assert res_bad[0]["severity"] == "critical"
    assert ci_review.main([str(bad), "--fail-on", "high"]) == 1
    assert "CROSS_JOIN" in ci_review.render_markdown(res_bad)


def test_ci_review_read_only_flag_catches_ddl_dml(tmp_path: Path) -> None:
    ddl = tmp_path / "drop.sql"
    ddl.write_text("DROP TABLE `proj.ds.events`;", encoding="utf-8")
    res = ci_review.review_files([str(ddl)], enforce_read_only=True)
    assert res[0]["severity"] == "critical"
    assert res[0]["issues"][0]["code"] == "NON_READ_ONLY"
    assert ci_review.main([str(ddl), "--read-only", "--fail-on", "critical", "--format", "json"]) == 1


def test_ci_review_missing_path_or_no_sql_exits_2(tmp_path: Path) -> None:
    assert ci_review.main([str(tmp_path / "typo")]) == 2
    empty = tmp_path / "empty"
    empty.mkdir()
    assert ci_review.main([str(empty)]) == 2
    assert ci_review.main([str(empty), "--allow-empty"]) == 0


def test_sql_guard_hook_blocks_dml_and_cross_join_allows_safe_and_dry_run() -> None:
    allowed, _ = sql_guard_hook.evaluate_command("bq query 'SELECT id FROM proj.ds.tbl WHERE dt = CURRENT_DATE()'")
    assert allowed is True

    allowed_dry, _ = sql_guard_hook.evaluate_command("bq query --dry_run 'SELECT * FROM a CROSS JOIN b'")
    assert allowed_dry is True

    blocked_dml, reason_dml = sql_guard_hook.evaluate_command("bq query 'DELETE FROM proj.ds.tbl WHERE 1=1'")
    assert blocked_dml is False
    assert "non-read-only" in (reason_dml or "")

    blocked_cj, reason_cj = sql_guard_hook.evaluate_command("bq query 'SELECT * FROM a CROSS JOIN b'")
    assert blocked_cj is False
    assert "CROSS_JOIN" in (reason_cj or "")


def test_sql_guard_hook_blocks_known_bypasses() -> None:
    for cmd in (
        "bq --location=US query 'DROP TABLE ds.t'",
        "bq --location US query 'DROP TABLE ds.t'",
        "bq query 'DROP TABLE ds.t' # --dry_run",
        "bq query --dry_run=false 'DELETE FROM ds.t WHERE true'",
        "echo 'DROP TABLE ds.t' | bq query",
        "bq query < drop.sql",
        "bq query --destination_table ds.t --replace 'SELECT 1'",
        "bq query 'SELECT 1; DROP TABLE x'",
        "bq rm -f -t ds.t",
        "bq mk ds",
        "bash -c \"bq query 'DROP TABLE ds.t'\"",
        "sh -lc \"bq query 'DROP TABLE ds.t'\"",
        "eval \"bq query 'DROP TABLE ds.t'\"",
        "x=$(bq query 'DROP TABLE ds.t')",
        "echo \"$(bq query 'DROP TABLE ds.t')\"",
        "echo `bq rm -f ds.t`",
        "bq query 'DROP TABLE ds.t' &",
        "(bq query 'DROP TABLE ds.t')",
    ):
        allowed, _ = sql_guard_hook.evaluate_command(cmd)
        assert allowed is False, cmd

    for cmd in (
        "bq query --use_legacy_sql=false 'SELECT id FROM ds.t WHERE status = \"delete\"'",
        "bq query --parameter id:INT64:5 'SELECT id FROM ds.t WHERE id = @id'",
        "bq query --dry_run 'DROP TABLE ds.t'",
        "bq ls ds",
        "git commit -m 'bq rm stuff'",
        "bq query 'SELECT COUNT(*) FROM ds.t WHERE dt = CURRENT_DATE()'",
        "bq query 'SELECT a FROM ds.t WHERE x IN (SELECT y FROM ds.u WHERE dt = CURRENT_DATE())'",
        "bq query \"SELECT COUNT(*) AS n FROM ds.t WHERE s = 'a;b'\"",
        "bash -c \"bq query 'SELECT 1 FROM ds.t WHERE dt = CURRENT_DATE()'\"",
    ):
        allowed, reason = sql_guard_hook.evaluate_command(cmd)
        assert allowed is True, f"{cmd}: {reason}"


def test_sql_guard_hook_cli_across_copilot_claude_and_cursor() -> None:
    # Claude Code / VS Code Copilot deny
    p_deny = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "bq query 'DROP TABLE x'"}}),
        text=True,
        capture_output=True,
        cwd=str(REPO_ROOT),
    )
    assert p_deny.returncode == 2
    assert json.loads(p_deny.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "non-read-only" in p_deny.stderr

    # GitHub Copilot CLI (no transcript_path) ignores stdout on exit 2, so it gets exit 0 + top-level reason
    p_copilot = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "timestamp": "2026-12-02T09:10:58.577Z",
                "tool_name": "Bash",
                "tool_input": {"command": "bq query 'DROP TABLE x'"},
            }
        ),
        text=True,
        capture_output=True,
        cwd=str(REPO_ROOT),
    )
    assert p_copilot.returncode == 0
    c_json = json.loads(p_copilot.stdout)
    assert c_json["permissionDecision"] == "deny"
    assert "non-read-only" in c_json["permissionDecisionReason"]

    # Cursor allow must return {"permission": "allow"}
    p_cur_allow = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps(
            {
                "hook_event_name": "beforeShellExecution",
                "cursor_version": "1.7.2",
                "command": "bq query --dry_run 'SELECT id FROM proj.ds.t WHERE dt = CURRENT_DATE()'",
            }
        ),
        text=True,
        capture_output=True,
        cwd=str(REPO_ROOT),
    )
    assert p_cur_allow.returncode == 0
    assert json.loads(p_cur_allow.stdout) == {"permission": "allow"}

    # Cursor deny must return {"permission": "deny", "user_message": ..., "agent_message": ...}
    p_cur_deny = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps(
            {
                "hook_event_name": "beforeShellExecution",
                "cursor_version": "1.7.2",
                "command": "bq query 'SELECT * FROM a CROSS JOIN b'",
            }
        ),
        text=True,
        capture_output=True,
        cwd=str(REPO_ROOT),
    )
    assert p_cur_deny.returncode == 2
    c_out = json.loads(p_cur_deny.stdout)
    assert c_out["permission"] == "deny"
    assert "CROSS_JOIN" in c_out["agent_message"]
