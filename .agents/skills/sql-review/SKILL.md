---
name: sql-review
description: Review BigQuery SQL queries for cost, partition filters, cartesian joins, and read-only safety before execution using sql-review-agent.
---
# BigQuery SQL Review Skill

Use this playbook before executing or merging any BigQuery SQL query.

## Workflow
1. **Instant static check (free, offline):**
   - Call the `quick_check` MCP tool (or run `python ci_review.py <file.sql> --format markdown`) to flag `SELECT *`, missing `WHERE` / partition filters, `CROSS JOIN`, and implicit cartesian joins.
2. **Schema + dry-run cost review (live BigQuery):**
   - Call the `review_sql` MCP tool (or `python agent.py --file <file.sql>`) when GCP credentials are configured to inspect partition/clustering keys, estimate bytes scanned and USD cost ($6.25/TB on-demand), and generate a rewritten query.
3. **CI / PR gate:**
   - Run `python ci_review.py queries/ --fail-on high --read-only --format markdown` in GitHub Actions to fail PRs with high/critical anti-patterns or non-read-only statements.
4. **Never execute mutations:** Reject any DDL/DML statement (`DROP`, `DELETE`, `UPDATE`, `MERGE`, `TRUNCATE`, `ALTER`).
