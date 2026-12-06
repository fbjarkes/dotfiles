#!/usr/bin/env python
"""Markdown report of a bot's logfmt debug log: findings, run health, entry signal funnel, blocked entries, correlation, exits and errors.

The report is written next to the log file, named after the log's date, bot and timeframe (e.g. logs/2026-12-04_MTF-15min-Report.md),
and shown in the terminal with rich. Event names and reason values are described in docs/runbooks/runbook-log-events.md.

Part of the daily-trading-bot-report skill. Run from the repo root:
    uv run python .agents/skills/daily-trading-bot-report/report.py candidates [--date=2026-12-04]
    uv run python .agents/skills/daily-trading-bot-report/report.py report logs/debug_arun_multi_timeframe_mr_ib_15min_2026-12-04.log
    uv run python .agents/skills/daily-trading-bot-report/report.py report <log file> --output=report.md --show=False
"""

import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from itertools import islice
from pathlib import Path

import fire
from rich.console import Console
from rich.markdown import Markdown

from bot.core import DEFAULT_MAX_CORRELATED_POSITIONS

LogEvent = dict[str, str]

MAX_LINES = 5_000_000  # guard against reading an unbounded file into memory
MAX_LOG_FILES = 10_000  # guard against an unbounded logs folder
DEBUG_LOG_GLOB = "debug_*.log"
LOG_FILE_DATE = re.compile(r"_(\d{4}-\d{2}-\d{2})\.log$")
BYTES_PER_MB = 1024 * 1024
MAX_TABLE_ROWS = 40
TOP_N = 10
POSITION_CAP_BINDING_SHARE = 0.5  # max_positions blocks per entry signal above which the position cap is reported as binding
CONTEXT_AGE_WARN_SHARE = 0.8  # context age as share of max_age_sec above which stale broker data is reported
LIST_SEP = ","
MIN_QUOTED_LEN = len('""')
TIME_SLICE = slice(11, 19)  # HH:MM:SS of an ISO 8601 timestamp
DATE_SLICE = slice(0, 10)

# Gate conditions that must all be true for an MR entry/exit; the roc*_cond fields only feed into them
ENTRY_GATE_CONDS = ("avg_entry_cond", "hrs_delay_cond", "oversold_cond", "two_roc_negative_cond", "one_below_threshold_cond", "bb_lower_cond", "below_prev_low_cond")
EXIT_GATE_CONDS = ("hrs_delay_cond", "three_roc_pos_cond", "one_above_threshold_cond", "above_prev_high_cond")

BOT_LABELS = {"arun_multi_timeframe_mr": "MTF", "mr_bot_runner_async": "MR"}
TIMEFRAME_ORDER = ("1min", "5min", "15min", "30min", "60min", "240min", "day")
RUN_PREAMBLE_EVENTS = frozenset({"bot_run_started", "logging_initialized"})
LEVEL_ICONS = {"critical": "🛑", "error": "🚨", "exception": "🚨", "warning": "⚠️"}

BLOCK_REASON_MEANINGS = {
    "max_positions": "Max open positions reached",
    "open_order": "Open entry order already exists",
    "open_position": "Symbol already has a position",
    "max_position_value": "Position value above max_position_value",
    "max_losing_trades": "Max losing trades for the session",
    "correlation_limit": "Too many correlated positions held",
    "open_sell_orders": "Close order already open (long)",
    "open_buy_orders": "Close order already open (short)",
}

ERROR_HINTS = {
    "Need minimum": "The broker returned too little history; check the contract (symbol change, relisting) or drop the symbol from the watchlist.",
}

LOGFMT_PAIR = re.compile(r'([^\s=]+)=("(?:[^"\\]|\\.)*"|\S*)')
ESCAPED_CHAR = re.compile(r"\\(.)")
POSITION_NAME = re.compile(r"([\w.]+) \(")


class Severity(Enum):
    RED = "🔴"
    YELLOW = "🟡"
    BLUE = "🔵"
    GREEN = "🟢"


SEVERITY_ORDER = {severity: rank for rank, severity in enumerate(Severity)}


@dataclass(frozen=True)
class Finding:
    severity: Severity
    title: str
    detail: str


@dataclass(frozen=True)
class RunSummary:
    start: str
    end: str
    complete: bool
    failed: bool
    duration_sec: float | None
    host: str
    entry_signals: int
    blocked: int
    orders: int
    errors: int


@dataclass(frozen=True)
class LogReport:
    log_name: str
    events: Sequence[LogEvent]
    runs: Sequence[RunSummary]
    max_correlated: int


# --- Parsing ---


def _unescape(match: re.Match[str]) -> str:
    char = match.group(1)
    return "\n" if char == "n" else char


def _unquote(raw: str) -> str:
    """Value of a logfmt token: quoted values (as written by structlog's LogfmtRenderer) are unescaped, others are taken as they are."""
    if len(raw) < MIN_QUOTED_LEN or not (raw.startswith('"') and raw.endswith('"')):
        return raw
    return ESCAPED_CHAR.sub(_unescape, raw[1:-1])


def parse_logfmt_line(line: str) -> LogEvent:
    """Split one logfmt line into its key=value fields, e.g. 'msg=x symbol=QQQ' -> {'msg': 'x', 'symbol': 'QQQ'}."""
    return {key: _unquote(value) for key, value in LOGFMT_PAIR.findall(line)}


def read_events(path: Path, max_lines: int = MAX_LINES) -> list[LogEvent]:
    """All structured events (lines with a msg field) of a logfmt log file, at most max_lines lines."""
    with path.open(encoding="utf-8", errors="replace") as file:
        return [event for event in map(parse_logfmt_line, islice(file, max_lines)) if "msg" in event]


# --- Event helpers ---


def select(events: Iterable[LogEvent], msg: str, **fields: str) -> list[LogEvent]:
    """Events named msg whose fields equal the given values."""
    return [event for event in events if event.get("msg") == msg and all(event.get(key) == value for key, value in fields.items())]


def split_list(value: str) -> list[str]:
    return [item for item in value.split(LIST_SEP) if item]


def parse_time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def to_float(value: str) -> float | None:
    try:
        return float(value)
    except ValueError:
        return None


def hhmmss(event: LogEvent) -> str:
    return event.get("time", "")[TIME_SLICE]


def error_text(event: LogEvent) -> str:
    """Short error message of an event: the last line of its traceback, else its error or message field."""
    exception = event.get("exception", "")
    if exception:
        lines = [line.strip() for line in exception.splitlines() if line.strip()]
        return lines[-1] if lines else ""
    return event.get("error") or event.get("message") or ""


def timeframe_key(timeframe: str) -> tuple[int, str]:
    return (TIMEFRAME_ORDER.index(timeframe) if timeframe in TIMEFRAME_ORDER else len(TIMEFRAME_ORDER), timeframe)


def pct(part: int, total: int) -> str:
    return f"{part / total:.0%}" if total else "-"


# --- Metrics ---


def split_runs(events: Sequence[LogEvent]) -> list[Sequence[LogEvent]]:
    """Events grouped per bot run, each run starting at its bot_starting event."""
    starts = [index for index, event in enumerate(events) if event.get("msg") == "bot_starting"]
    return [events[start:end] for start, end in zip(starts, [*starts[1:], len(events)], strict=True)]


def summarize_run(run: Sequence[LogEvent]) -> RunSummary:
    # A complete run ends at bot_run_complete (MTF runner) or else bot_run_finished (every runner): the scheduler's wait and the next
    # run's preamble (bot_run_started, logging_initialized) are logged after it but before the next bot_starting
    completed = select(run, "bot_run_complete") or select(run, "bot_run_finished")
    failed = bool(select(run, "bot_run_failed"))
    body = [event for event in run if event.get("msg") not in RUN_PREAMBLE_EVENTS]
    start, end = run[0].get("time", ""), (completed[-1] if completed else body[-1]).get("time", "")
    start_dt, end_dt = parse_time(start), parse_time(end)
    params = next(iter(select(run, "bot_params")), {})
    return RunSummary(
        start=start,
        end=end,
        complete=bool(completed) and not failed,
        failed=failed,
        duration_sec=(end_dt - start_dt).total_seconds() if start_dt and end_dt else None,
        host=params.get("params.host", ""),
        entry_signals=len(select(run, "entry_signal_new")),
        blocked=len(select(run, "entry_blocked")),
        orders=len(select(run, "order_placed")),
        errors=sum(event.get("level") in LEVEL_ICONS and event.get("level") != "warning" for event in run),
    )


def summarize_runs(events: Sequence[LogEvent]) -> list[RunSummary]:
    return [summarize_run(run) for run in split_runs(events)]


def max_correlated_positions(events: Iterable[LogEvent]) -> int:
    """max_correlated_positions as logged on correlation blocks, else the bot's default."""
    logged = [int(event["max_correlated_positions"]) for event in select(events, "entry_blocked") if event.get("max_correlated_positions", "").isdigit()]
    return logged[-1] if logged else DEFAULT_MAX_CORRELATED_POSITIONS


def hidden_correlation_blocks(events: Iterable[LogEvent], max_correlated: int) -> list[LogEvent]:
    """Entries blocked for another reason that the correlation limit would also have blocked.

    The correlation check runs after the other checks, so these never show up as correlation_limit, but corr_held is logged on every block.
    """
    return [event for event in select(events, "entry_blocked") if event.get("reason") != "correlation_limit" and len(split_list(event.get("corr_held", ""))) >= max_correlated]


def near_miss_conditions(events: Iterable[LogEvent], msg: str, gates: Sequence[str]) -> Counter[str]:
    """Per gate condition, how many conditions_not_met decisions failed on that gate alone (null gates were not evaluated)."""
    failed_single = ([gate for gate in gates if event.get(gate) == "false"] for event in select(events, msg, reason="conditions_not_met"))
    return Counter(failed[0] for failed in failed_single if len(failed) == 1)


def errors_by_symbol(events: Iterable[LogEvent]) -> dict[tuple[str, str, str], list[LogEvent]]:
    """Error and warning events grouped by (level, event, symbol), in log order."""
    groups: dict[tuple[str, str, str], list[LogEvent]] = {}
    for event in events:
        if event.get("level") in LEVEL_ICONS:
            groups.setdefault((event.get("level", ""), event.get("msg", ""), event.get("symbol", "")), []).append(event)
    return groups


def build_report(events: Sequence[LogEvent], log_name: str) -> LogReport:
    return LogReport(log_name=log_name, events=events, runs=summarize_runs(events), max_correlated=max_correlated_positions(events))


def report_filename(events: Sequence[LogEvent]) -> str:
    """Report file name from the log's first date, bot and timeframe, e.g. '2026-12-04_MTF-15min-Report.md'."""
    start = next(iter(select(events, "bot_starting")), {})
    date = events[0].get("time", "")[DATE_SLICE] if events else "unknown-date"
    bot = start.get("bot", "bot")
    return f"{date}_{BOT_LABELS.get(bot, bot)}-{start.get('timeframe', 'na')}-Report.md"


# --- Findings ---


def finding_incomplete_runs(report: LogReport) -> list[Finding]:
    incomplete = [run for run in report.runs if not run.complete and not run.failed]
    if not incomplete:
        return []
    starts = ", ".join(run.start[TIME_SLICE] for run in incomplete[:TOP_N]) + (", ..." if len(incomplete) > TOP_N else "")
    detail = (
        f"Run(s) started at {starts} UTC logged no `bot_run_complete`/`bot_run_finished` and no `bot_run_failed`. "
        "Usually a manual stop (Ctrl-C) or a killed process; check whether orders from that run are missing."
    )
    return [Finding(Severity.RED, f"{len(incomplete)} incomplete run(s)", detail)]


def finding_failed_runs(report: LogReport) -> list[Finding]:
    failed = [run for run in report.runs if run.failed]
    if not failed:
        return []
    starts = ", ".join(run.start[TIME_SLICE] for run in failed[:TOP_N]) + (", ..." if len(failed) > TOP_N else "")
    detail = f"Run(s) started at {starts} UTC logged `bot_run_failed`; see Errors and Warnings for the traceback message."
    return [Finding(Severity.RED, f"{len(failed)} failed run(s)", detail)]


def finding_errors(report: LogReport) -> list[Finding]:
    def to_finding(key: tuple[str, str, str], group: list[LogEvent]) -> Finding:
        _level, msg, symbol = key
        message = error_text(group[-1])
        hint = next((text for pattern, text in ERROR_HINTS.items() if pattern in message), "")
        span = f"{hhmmss(group[0])}-{hhmmss(group[-1])} UTC"
        return Finding(Severity.RED, f"{symbol or 'n/a'}: `{msg}` x{len(group)}", f"`{message}` ({span}). {hint}".strip())

    errors = {key: group for key, group in errors_by_symbol(report.events).items() if key[0] != "warning"}
    return [to_finding(key, group) for key, group in errors.items()]


def finding_healthy_runs(report: LogReport) -> list[Finding]:
    complete = sum(run.complete for run in report.runs)
    if complete != len(report.runs):
        return []
    return [Finding(Severity.GREEN, f"All {len(report.runs)} runs completed", "Every `bot_starting` has a matching `bot_run_complete` or `bot_run_finished`.")]


def finding_position_cap(report: LogReport) -> list[Finding]:
    blocks = select(report.events, "entry_blocked", reason="max_positions")
    signals = len(select(report.events, "entry_signal_new"))
    if not blocks or len(blocks) / max(signals, 1) < POSITION_CAP_BINDING_SHARE:
        return []
    last = blocks[-1]
    top = ", ".join(f"{symbol} ({count})" for symbol, count in Counter(event.get("symbol", "") for event in blocks).most_common(TOP_N // 2))
    detail = (
        f"{len(blocks)} of {signals} entry signals ({pct(len(blocks), signals)}) were blocked at "
        f"{last.get('positions', '?')}/{last.get('max_positions', '?')} positions. Most blocked: {top}. "
        "Consider freeing slots (unmanaged positions) or raising `max_positions`."
    )
    return [Finding(Severity.YELLOW, "Position cap is binding (`max_positions`)", detail)]


def finding_correlation(report: LogReport) -> list[Finding]:
    blocks = select(report.events, "entry_blocked", reason="correlation_limit")
    hidden = hidden_correlation_blocks(report.events, report.max_correlated)
    findings = []
    if blocks:
        names = ", ".join(sorted({f"{event.get('symbol', '')} (held: {event.get('corr_held', '')})" for event in blocks}))
        findings.append(Finding(Severity.YELLOW, f"{len(blocks)} entry blocked by `correlation_limit`", names))
    if hidden:
        symbols = ", ".join(sorted({event.get("symbol", "") for event in hidden}))
        detail = (
            f"Blocks logged for another reason that also had >= {report.max_correlated} correlated positions held: {len(hidden)} ({symbols}). "
            "They stay blocked by correlation when the other limit frees up."
        )
        findings.append(Finding(Severity.YELLOW, "Hidden correlation blocks", detail))
    return findings


def finding_order_budget(report: LogReport) -> list[Finding]:
    reached = select(report.events, "max_order_requests_reached")
    if not reached:
        return []
    signals = sum(int(event.get("signals_total", "0") or 0) for event in reached)
    detail = f"Hit {len(reached)} time(s); those phases had {signals} ranked signals in total. Lower-ranked signals were not acted on (`max_order_req`)."
    return [Finding(Severity.YELLOW, "Per-run order budget reached", detail)]


def finding_unhandled_positions(report: LogReport) -> list[Finding]:
    unhandled = select(report.events, "positions_unhandled")
    if not unhandled:
        return []
    last = unhandled[-1]
    names = POSITION_NAME.findall(last.get("positions", ""))
    shown = ", ".join(names[:TOP_N]) + (", ..." if len(names) > TOP_N else "")
    detail = f"{last.get('count', len(names))} open positions are not in the setup list, so their exits are not managed: {shown}."
    return [Finding(Severity.YELLOW, "Unmanaged positions", detail)]


def finding_context_age(report: LogReport) -> list[Finding]:
    ages = [(to_float(event.get("age_sec", "")), to_float(event.get("max_age_sec", ""))) for event in select(report.events, "context_age")]
    valid = [(age, limit) for age, limit in ages if age is not None and limit]
    if not valid:
        return []
    age, limit = max(valid)
    if age < CONTEXT_AGE_WARN_SHARE * limit:
        return [Finding(Severity.GREEN, "Broker data stays fresh", f"Max context age {age:.0f}s of {limit:.0f}s allowed.")]
    return [Finding(Severity.YELLOW, "Broker data close to stale", f"Max context age {age:.0f}s of {limit:.0f}s allowed; runs are getting slow.")]


def finding_funnel(report: LogReport) -> list[Finding]:
    signals = len(select(report.events, "entry_signal_new"))
    requests = len(select(report.events, "entry_order_requests_created"))
    rejected = select(report.events, "entry_rejected")
    trend = len([event for event in rejected if event.get("reason") == "daily_trend_blocks_entry"])
    conversion = f"{signals} entry signals led to {requests} order requests ({pct(requests, signals)})."
    # Only the multi-timeframe setup has the daily trend filter
    trend_text = f" The daily trend filter rejected {trend} of {len(rejected)} setup decisions ({pct(trend, len(rejected))})." if trend else ""
    detail = conversion + trend_text
    return [Finding(Severity.BLUE, "Signal conversion", detail)]


FINDING_RULES: Sequence[Callable[[LogReport], list[Finding]]] = (
    finding_incomplete_runs,
    finding_failed_runs,
    finding_errors,
    finding_position_cap,
    finding_correlation,
    finding_order_budget,
    finding_unhandled_positions,
    finding_context_age,
    finding_funnel,
    finding_healthy_runs,
)


def build_findings(report: LogReport) -> list[Finding]:
    """All findings of the report, most severe first."""
    findings = [finding for rule in FINDING_RULES for finding in rule(report)]
    return sorted(findings, key=lambda finding: SEVERITY_ORDER[finding.severity])


# --- Markdown rendering ---


def md_table(headers: Sequence[str], rows: Sequence[Sequence[object]], max_rows: int = MAX_TABLE_ROWS) -> str:
    """GitHub-flavored markdown table, cut at max_rows with a note."""
    if not rows:
        return "_None._"

    def cell(value: object) -> str:
        return str(value).replace("|", "\\|").replace("\n", " ")

    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
        *("| " + " | ".join(map(cell, row)) + " |" for row in rows[:max_rows]),
    ]
    note = [f"\n_{len(rows) - max_rows} more rows not shown._"] if len(rows) > max_rows else []
    return "\n".join(lines + note)


def section_header(report: LogReport) -> str:
    start = next(iter(select(report.events, "bot_starting")), {})
    bot = start.get("bot", "bot")
    label, timeframe = BOT_LABELS.get(bot, bot), start.get("timeframe", "")
    first, last = report.events[0].get("time", ""), report.events[-1].get("time", "")
    complete = sum(run.complete for run in report.runs)
    return "\n".join(
        [
            f"# 📈 {label} {timeframe} Bot Report: {first[DATE_SLICE]}",
            "",
            f"> **Log:** `{report.log_name}`  ",
            f"> **Bot:** `{bot}` · **Broker:** `{start.get('broker', '?')}` · **Timeframe:** `{timeframe}`  ",
            f"> **Period:** {first[TIME_SLICE]} to {last[TIME_SLICE]} UTC · **Runs:** {complete}/{len(report.runs)} complete",
        ]
    )


def section_findings(findings: Sequence[Finding]) -> str:
    items = [f"- {finding.severity.value} **{finding.title}**  \n  {finding.detail}" for finding in findings]
    legend = "_🔴 action needed · 🟡 review · 🔵 info · 🟢 healthy_"
    return "\n".join(["## 🧭 Findings", "", legend, "", *items])


def section_overview(report: LogReport) -> str:
    events = report.events
    durations = [run.duration_sec for run in report.runs if run.duration_sec is not None and run.complete]
    orders = select(events, "order_placed")
    rows = [
        ("✅ Runs complete", f"{sum(run.complete for run in report.runs)} / {len(report.runs)}"),
        ("⏱️ Avg / max run duration", f"{sum(durations) / len(durations):.0f}s / {max(durations):.0f}s" if durations else "-"),
        ("🚀 Entry signals", len(select(events, "entry_signal_new"))),
        ("🟡 Entries blocked", len(select(events, "entry_blocked"))),
        ("📝 Entry order requests", len(select(events, "entry_order_requests_created"))),
        ("🟢 BUY orders placed", len([order for order in orders if order.get("action") == "BUY"])),
        ("🔴 SELL orders placed", len([order for order in orders if order.get("action") == "SELL"])),
        ("🎯 Exit signals", len(select(events, "exit_signal_hit"))),
        ("🚨 Errors", sum(run.errors for run in report.runs)),
        ("⚠️ Warnings", len([event for event in events if event.get("level") == "warning"])),
    ]
    return "## 📊 Overview\n\n" + md_table(("Metric", "Value"), rows)


def section_funnel(report: LogReport) -> str:
    events = report.events
    signals = len(select(events, "entry_signal_new"))
    budget = sum(int(event.get("signals_total", "0") or 0) for event in select(events, "max_order_requests_reached"))
    stages = [
        ("🔍 Setup decisions rejected", len(select(events, "entry_rejected")), "-"),
        ("🚀 Entry signals", signals, "100%"),
        ("🟡 Blocked by risk rules", len(select(events, "entry_blocked")), pct(len(select(events, "entry_blocked")), signals)),
        ("⛔ In phases that hit the order budget", budget, pct(budget, signals)),
        ("📝 Order requests created", len(select(events, "entry_order_requests_created")), pct(len(select(events, "entry_order_requests_created")), signals)),
    ]
    by_timeframe = Counter(event.get("timeframe", "?") for event in select(events, "entry_signal_new"))
    timeframe_rows = [(timeframe, by_timeframe[timeframe], pct(by_timeframe[timeframe], signals)) for timeframe in sorted(by_timeframe, key=timeframe_key)]
    return "\n\n".join(
        [
            "## 🔻 Entry Signal Funnel",
            md_table(("Stage", "Count", "% of signals"), stages),
            "### Entry signals by timeframe",
            md_table(("Timeframe", "Signals", "Share"), timeframe_rows),
        ]
    )


def section_blocked(report: LogReport) -> str:
    blocks = select(report.events, "entry_blocked")
    by_reason = Counter(event.get("reason", "?") for event in blocks)
    reason_rows = [(f"`{reason}`", BLOCK_REASON_MEANINGS.get(reason, ""), count, pct(count, len(blocks))) for reason, count in by_reason.most_common()]

    by_symbol = Counter(event.get("symbol", "?") for event in blocks)

    def symbol_row(symbol: str, count: int) -> tuple[object, ...]:
        events = [event for event in blocks if event.get("symbol") == symbol]
        reasons = ", ".join(sorted({event.get("reason", "?") for event in events}))
        timeframes = ", ".join(sorted({event.get("timeframe", "?") for event in events}, key=timeframe_key))
        value = to_float(events[-1].get("estimated_value", ""))
        return (symbol, count, reasons, timeframes, f"{value:,.0f}" if value is not None else "-")

    symbol_rows = [symbol_row(symbol, count) for symbol, count in by_symbol.most_common(TOP_N)]
    return "\n\n".join(
        [
            "## 🟡 Blocked Entries",
            md_table(("Reason", "Meaning", "Count", "Share"), reason_rows),
            "### Most blocked symbols",
            md_table(("Symbol", "Blocks", "Reasons", "Timeframes", "Est. value"), symbol_rows),
        ]
    )


def section_correlation(report: LogReport) -> str:
    blocks = select(report.events, "entry_blocked")
    corr_rows = [
        (
            hhmmss(event),
            event.get("symbol", ""),
            event.get("timeframe", ""),
            f"{event.get('correlated_positions', '?')}/{event.get('max_correlated_positions', '?')}",
            event.get("corr_held", ""),
        )
        for event in select(blocks, "entry_blocked", reason="correlation_limit")
    ]
    hidden_rows = [
        (hhmmss(event), event.get("symbol", ""), event.get("timeframe", ""), f"`{event.get('reason', '')}`", event.get("corr_held", ""))
        for event in hidden_correlation_blocks(blocks, report.max_correlated)
    ]
    crowding = Counter(symbol for event in blocks for symbol in split_list(event.get("corr_held", "")))
    crowding_rows = [(symbol, count) for symbol, count in crowding.most_common(TOP_N)]
    return "\n\n".join(
        [
            f"## 🔗 Correlation (max {report.max_correlated} correlated positions)",
            "### Blocked by `correlation_limit`",
            md_table(("Time", "Symbol", "TF", "Correlated/max", "Correlated held"), corr_rows),
            "### Hidden correlation blocks",
            "_Blocked for another reason first, but would also hit the correlation limit._",
            md_table(("Time", "Symbol", "TF", "Logged reason", "Correlated held"), hidden_rows),
            "### Held positions crowding out new entries",
            "_How often a held position is in the correlated list of a blocked entry._",
            md_table(("Held symbol", "Appearances"), crowding_rows),
        ]
    )


def section_order_budget(report: LogReport) -> str:
    rows = [
        (hhmmss(event), event.get("side", ""), event.get("max_order_req", ""), event.get("signals_total", event.get("requests_total", "")))
        for event in select(report.events, "max_order_requests_reached")
    ]
    ranked = [
        (hhmmss(event), event.get("count", ""), event.get("ranking", ""))
        for event in select(report.events, "signals_ranked")
        if event.get("logger") == "bot.setup_utils" and event.get("count", "0") != "0"
    ]
    return "\n\n".join(
        [
            "## ⛔ Order Budget and Ranking",
            "### `max_order_requests_reached`",
            md_table(("Time", "Side", "Budget left", "Signals"), rows),
            "### Ranked signals",
            md_table(("Time", "Count", "Ranking (rank, score)"), ranked),
        ]
    )


def section_decisions(report: LogReport) -> str:
    rejected = select(report.events, "entry_rejected")
    pivot = Counter((event.get("reason", "?"), event.get("timeframe", "?")) for event in rejected)
    timeframes = sorted({timeframe for _, timeframe in pivot}, key=timeframe_key)
    reasons = [reason for reason, _ in Counter(event.get("reason", "?") for event in rejected).most_common()]
    pivot_rows = [(f"`{reason}`", *(pivot[(reason, timeframe)] for timeframe in timeframes), sum(pivot[(reason, timeframe)] for timeframe in timeframes)) for reason in reasons]

    entry_near = near_miss_conditions(report.events, "entry_rejected", ENTRY_GATE_CONDS)
    exit_near = near_miss_conditions(report.events, "exit_hold", EXIT_GATE_CONDS)
    return "\n\n".join(
        [
            "## 🎯 Setup Decisions",
            "### Entry rejections by reason and timeframe",
            md_table(("Reason", *timeframes, "Total"), pivot_rows),
            "### Near misses",
            "_Decisions that failed on exactly one gate condition: the condition that most often stands between a bar and a signal._",
            md_table(("Entry gate failed alone", "Count"), [(f"`{cond}`", count) for cond, count in entry_near.most_common()]),
            md_table(("Exit gate failed alone", "Count"), [(f"`{cond}`", count) for cond, count in exit_near.most_common()]),
        ]
    )


def section_orders(report: LogReport) -> str:
    icons = {"BUY": "🟢", "SELL": "🔴"}
    order_rows = [
        (
            hhmmss(event),
            event.get("symbol", ""),
            f"{icons.get(event.get('action', ''), '')} {event.get('action', '')}",
            event.get("type", ""),
            event.get("qty", ""),
            event.get("lmt", ""),
        )
        for event in select(report.events, "order_placed")
    ]
    exits = [
        ("🎯 Exit signals", len(select(report.events, "exit_signal_hit"))),
        ("☑️ Close orders sent", len(select(report.events, "close_order_sent"))),
        ("🟡 Exits blocked (close order already open)", len(select(report.events, "exit_blocked"))),
        ("💤 Exit holds", len(select(report.events, "exit_hold"))),
    ]
    return "\n\n".join(["## 🧾 Orders and Exits", md_table(("Time", "Symbol", "Action", "Type", "Qty", "Limit"), order_rows), md_table(("Exit metric", "Count"), exits)])


def section_errors(report: LogReport) -> str:
    groups = errors_by_symbol(report.events)
    rows = [
        (f"{LEVEL_ICONS.get(level, '')} {level}", f"`{msg}`", symbol or "-", len(group), hhmmss(group[0]), hhmmss(group[-1]), error_text(group[-1]) or "-")
        for (level, msg, symbol), group in sorted(groups.items(), key=lambda item: (item[0][0] == "warning", -len(item[1])))
    ]
    return "## 🚨 Errors and Warnings\n\n" + md_table(("Level", "Event", "Symbol", "Count", "First", "Last", "Message"), rows)


def section_runs(report: LogReport) -> str:
    rows = [
        (
            run.start[TIME_SLICE],
            f"{run.duration_sec:.0f}s" if run.duration_sec is not None else "-",
            run.host or "-",
            run.entry_signals,
            run.blocked,
            run.orders,
            f"🚨 {run.errors}" if run.errors else 0,
            "✅" if run.complete else "🚨 failed" if run.failed else "❌ incomplete",
        )
        for run in report.runs
    ]
    return "## ⏱️ Runs\n\n" + md_table(("Start (UTC)", "Duration", "Host", "Signals", "Blocked", "Orders", "Errors", "Status"), rows)


def render_markdown(report: LogReport) -> str:
    sections = [
        section_header(report),
        section_findings(build_findings(report)),
        section_overview(report),
        section_funnel(report),
        section_blocked(report),
        section_correlation(report),
        section_order_budget(report),
        section_decisions(report),
        section_orders(report),
        section_errors(report),
        section_runs(report),
        "---\n\n_Generated by the `daily-trading-bot-report` skill. Event reference: `docs/runbooks/runbook-log-events.md`._",
    ]
    return "\n\n".join(sections) + "\n"


def log_date(path: Path) -> str:
    """Date in a debug log's file name, e.g. 'debug_..._15min_2026-12-04.log' -> '2026-12-04', '' when it has none."""
    match = LOG_FILE_DATE.search(path.name)
    return match.group(1) if match else ""


def find_logs(logs_dir: Path, date: str = "") -> tuple[str, list[Path]]:
    """Debug logs of date (default today), with the date they belong to.

    Without an explicit date and no logs for today (e.g. a weekend), the logs of the latest date that has any are returned instead.
    """
    logs = sorted(islice(logs_dir.glob(DEBUG_LOG_GLOB), MAX_LOG_FILES))
    wanted = date or datetime.now().date().isoformat()
    matching = [path for path in logs if log_date(path) == wanted]
    if matching or date:
        return wanted, matching
    latest = max(map(log_date, logs), default="")
    return latest, [path for path in logs if log_date(path) == latest]


def candidates(logs_dir: str = "logs", date: str = "") -> None:
    """List the debug logs a daily report can be made for: today's (or date's), else those of the latest date with logs."""
    today = datetime.now().date().isoformat()
    found_date, logs = find_logs(Path(logs_dir), date)
    console = Console(soft_wrap=True)
    if not logs:
        console.print(f"No debug logs for {date or today} in {logs_dir}/")
        return
    if found_date != (date or today):
        console.print(f"No debug logs for today ({today}); showing the latest date with logs: {found_date}")
    for index, path in enumerate(logs, start=1):
        stat = path.stat()
        modified = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
        console.print(f"{index}. {path}  ({stat.st_size / BYTES_PER_MB:.1f} MB, modified {modified})", highlight=False)


def report(log_file: str, output: str = "", show: bool = True) -> None:
    """Write the markdown report for log_file (default: next to the log, see report_filename) and show it in the terminal."""
    path = Path(log_file)
    events = read_events(path)
    if not events:
        raise SystemExit(f"No logfmt events found in {path}")
    markdown = render_markdown(build_report(events, path.name))
    out = Path(output) if output else path.parent / report_filename(events)
    out.write_text(markdown, encoding="utf-8")
    console = Console()
    if show:
        console.print(Markdown(markdown))
    console.print(f"[green]Report written to {out}[/green]")


if __name__ == "__main__":
    fire.Fire({"candidates": candidates, "report": report})
