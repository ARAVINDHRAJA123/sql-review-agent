# AGENTS.md — SQL Review Agent

This repository provides a BigQuery SQL static analyzer, cost estimator (`dry_run`), LLM rewrite agent, MCP server (`mcp_server.py`), CI PR reviewer (`ci_review.py`), and deterministic `PreToolUse` SQL safety hook (`hooks/sql_guard_hook.py`).

## Non-Negotiable Rules
1. **Strictly read-only against BigQuery.** Never execute `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `DROP`, `CREATE`, `ALTER`, `TRUNCATE`, `GRANT`, `REVOKE`, or `CALL` statements. Only `SELECT` / `WITH` dry-runs and metadata lookups are permitted.
2. **Dry-run before running.** Always review SQL via `quick_check` (free static analysis) or `review_sql` (schema + dry-run cost + rewrite) before executing against BigQuery.
3. **Zero credential leakage.** Never print, commit, or log `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, or GCP service account keys.

## Entry Points
- **MCP Server:** `python mcp_server.py` (exposes `quick_check` and `review_sql`).
- **CI / PR Static Reviewer:** `python ci_review.py <paths...> --fail-on high --format markdown` (exits `2` if a path is missing or no `.sql` files are found, unless `--allow-empty`).
- **Universal PreToolUse Hook:** `python3 hooks/sql_guard_hook.py` (auto-detects VS Code Copilot, Copilot CLI, Claude Code, and Cursor payloads).
- **Skill Playbook:** `.github/skills/sql-review/SKILL.md`, mirrored to `.claude/skills/` (Claude Code) and `.agents/skills/` (Codex). Keep the three copies identical.

## Verification
```bash
pytest -q
```
