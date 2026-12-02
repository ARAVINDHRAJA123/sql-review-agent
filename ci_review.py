#!/usr/bin/env python3
"""Offline CI / PR static SQL reviewer for BigQuery `.sql` files.

Zero BigQuery credentials or LLM API keys required. Scans files or directories,
flags read-only violations and static anti-patterns (`SELECT *`, missing `WHERE`,
`CROSS JOIN`, implicit cartesian joins), and outputs Markdown (PR-ready) or JSON.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

from hooks.sql_guard_hook import is_read_only_sql
from tools.sql_tools import analyze

SEVERITY_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}


def collect_sql_files(paths: List[str]) -> List[Path]:
    found: List[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_file() and p.suffix.lower() == ".sql":
            found.append(p)
        elif p.is_dir():
            found.extend(sorted(p.rglob("*.sql")))
    return found


def review_files(paths: List[str], *, enforce_read_only: bool = False) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for sql_path in collect_sql_files(paths):
        sql = sql_path.read_text(encoding="utf-8")
        analysis = analyze(sql)
        issues = [
            {"code": i.code, "severity": i.severity, "message": i.message, "suggestion": i.suggestion}
            for i in analysis.issues
        ]
        severity = analysis.severity
        if enforce_read_only and not is_read_only_sql(sql):
            issues.insert(
                0,
                {
                    "code": "NON_READ_ONLY",
                    "severity": "critical",
                    "message": "Non-read-only DDL/DML statement detected.",
                    "suggestion": "Restrict PR queries to read-only SELECT/WITH statements.",
                },
            )
            severity = "critical"

        results.append(
            {
                "file": str(sql_path),
                "severity": severity,
                "tables": analysis.tables,
                "issues": issues,
            }
        )
    return results


def render_markdown(results: List[Dict[str, Any]]) -> str:
    if not results:
        return "No `.sql` files found."
    lines = [
        "## SQL Review Agent — CI Static Check",
        "",
        "| File | Severity | Issues |",
        "|---|---|---|",
    ]
    for r in results:
        codes = ", ".join(f"`{i['code']}`" for i in r["issues"]) or "None"
        lines.append(f"| `{r['file']}` | **{r['severity'].upper()}** | {codes} |")
    return "\n".join(lines)


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Static BigQuery SQL CI/PR reviewer (offline, zero credentials).")
    parser.add_argument("paths", nargs="+", help="SQL files or directories to scan")
    parser.add_argument(
        "--fail-on",
        default="high",
        choices=("low", "medium", "high", "critical", "never"),
        help="Exit non-zero if any file meets or exceeds this severity (default: high)",
    )
    parser.add_argument("--read-only", action="store_true", help="Flag non-SELECT/WITH DDL/DML as critical")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown", help="Output format")
    parser.add_argument("--allow-empty", action="store_true", help="Exit 0 instead of 2 when no .sql files are found")
    args = parser.parse_args(argv)

    missing = [p for p in args.paths if not Path(p).exists()]
    if missing:
        print(f"Error: path not found: {', '.join(missing)}", file=sys.stderr)
        return 2
    if not collect_sql_files(args.paths) and not args.allow_empty:
        print("Error: no .sql files found in the given paths (pass --allow-empty to accept this)", file=sys.stderr)
        return 2

    results = review_files(args.paths, enforce_read_only=args.read_only)
    if args.format == "json":
        print(json.dumps(results, indent=2))
    else:
        print(render_markdown(results))

    if args.fail_on == "never":
        return 0
    threshold = SEVERITY_RANK[args.fail_on]
    failed = any(SEVERITY_RANK.get(r["severity"], 0) >= threshold for r in results)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
