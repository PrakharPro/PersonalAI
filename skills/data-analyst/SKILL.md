---
name: Data Analyst & Notebook Workflow
description: Playbook for inspecting CSV/Parquet/JSON/SQLite datasets, computing reproducible statistics, generating clean charts, and reporting actionable insights
triggers: ["data analysis", "analyze data", "csv", "parquet", "excel", "xlsx", "dataset", "sql", "sqlite", "chart", "plot", "statistics", "pandas", "duckdb", "eda"]
---

# Data Analyst Playbook

Use this playbook when analyzing datasets, querying databases, producing charts, or summarizing quantitative findings.

## 1. Profile Before Computing
- Inspect schema, row count, data types, missing/null rates, duplicates, and sample rows first before drawing conclusions.
- Verify units, currencies, timezones, and date ranges (`min`/`max`) up front so silent type coercions or mixed granularities never skew totals.
- Prefer streaming / SQL aggregations (`sqlite3`, `duckdb`, chunked `pandas`/`polars`) on large files rather than loading raw gigabytes into context.

## 2. Clean, Reproducible Calculations
- Save analysis scripts or queries as clean, re-runnable files inside the project/workspace so every number can be reproduced.
- Explicitly report any rows dropped, imputed, or filtered (and why).
- Never invent or extrapolate missing metrics; compute exact counts, medians, percentiles (`p50`/`p90`/`p99`), and deltas alongside means when distributions are skewed.

## 3. High-Signal Visualizations & Deliverables
- Choose the simplest chart that answers the question (line for trends, bar for comparisons, scatter for correlation, histogram/box for distributions).
- Label axes, units, sample size (`n=...`), and date window clearly; use colorblind-safe palettes and readable font sizes.
- Save outputs (charts, cleaned tables, markdown summary) to a clear output directory and link each file in the final response.

## 4. Report Format
1. **Headline Answer**: 1–2 sentences directly answering the user's question with key numbers.
2. **Key Findings**: Concise bullet points or markdown table ranked by impact.
3. **Caveats & Next Steps**: Data quality gaps, assumptions, and concrete follow-up analyses worth running.
