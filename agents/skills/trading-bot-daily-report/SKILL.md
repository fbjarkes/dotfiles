---
name: trading-bot-daily-report
description: Build the daily markdown report (findings, run health, signal funnel, blocked entries, correlation, orders, errors) from today's trading-bot debug logs in logs/. Use when the user asks for a daily bot report, a log report or summary, "how did the bot do today", or to check today's debug logs.
argument-hint: [YYYY-MM-DD]
---
Turn the bot's logfmt debug logs (`logs/debug_<bot>_<broker>_<timeframe>_<date>.log`) into one markdown report per log, using `report.py` next to this file. Do not parse the logs by hand; the script holds the metric and finding rules.

The date is the text the user gave with the request (e.g. `/daily-trading-bot-report 2026-12-03`). If none was given, use today.

All commands run from the repo root. If `.venv` is not initialized, run `uv sync --frozen` first (see AGENTS.md).

Steps:
1. List the candidate logs:
   `uv run python .agents/skills/daily-trading-bot-report/report.py candidates` (add `--date=<YYYY-MM-DD>` when the user gave a date).
   Without a date, when there are no logs for today (weekend, holiday, bots not started yet), the script falls back to the latest date that has logs and says so.
2. If no logs are listed, report that and stop.
3. Confirm the selection with the user before running: show the listed logs (path, size, modified time) and the date they belong to, especially when the script fell back to an earlier date. Ask which logs to report on with a multi-select question, with all listed logs as the recommended choice.
   Mention that an existing report for the same log is overwritten.
4. For each selected log, run:
   `uv run python .agents/skills/daily-trading-bot-report/report.py report <log file> --show=False`
   The report is written next to the log as `<date>_<bot label>-<timeframe>-Report.md`, e.g. `logs/2026-12-04_MTF-15min-Report.md` (labels: `MTF` for `arun_multi_timeframe_mr`, `MR` for `mr_bot_runner_async`, the bot name otherwise). The script prints the path it wrote.
5. Read each generated report and reply with:
   - the report paths
   - the 🔴 and 🟡 findings per report, in the report's order, in a sentence each
   - the overview numbers that matter most: runs complete, entry signals, order requests, orders placed, errors
   - how to view a report with colors in the terminal: `uv run python -m rich.markdown <report path>`

Notes:
- `report.py report <log> --output=<path>` writes to another path; without `--show=False` it also renders the report in the terminal with rich, which is only useful when the user runs it themselves.
- `logs/` is gitignored, so reports are not committed.
- Event names and `reason` values in the report are described in `docs/runbooks/runbook-log-events.md`; correlation fields in `docs/specs/correlation.md`.
- The near-miss table uses the gate conditions of the MR setups (`ENTRY_GATE_CONDS`, `EXIT_GATE_CONDS` in `report.py`). If the setups' entry or exit logic changes, update them there.
- Do not change trading code or watchlists based on the findings; report them and suggest next steps.
