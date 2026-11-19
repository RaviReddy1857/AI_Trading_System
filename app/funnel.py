"""Read-only daily evidence report. Missing instrumentation is never a zero."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime
import json
from pathlib import Path
import re
import sqlite3

from .quality import IST


def parse_date(value: str) -> date:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("date must be YYYY-MM-DD")
    return date.fromisoformat(value)


def missing(logging_needed: str) -> dict:
    return {"status": "NOT RECORDED", "count": None, "logging_needed": logging_needed}


def recorded(count: int, source: str, **details) -> dict:
    return {"status": "RECORDED", "count": count, "source": source, **details}


def strategy_ids(settings) -> list[str]:
    from .strategies import CLASSES
    return sorted(set(CLASSES) | set(settings.strategies.status) |
                  {"long_option", "credit_spread", "iron_condor", "stock_option_selling",
                   "reversal_put_spread", "reversal_bull_call_spread"})


def _session(row: dict, decision: dict) -> str | None:
    explicit = (decision.get("facts") or {}).get("decision_session")
    try:
        if explicit:
            return parse_date(explicit).isoformat()
        at = datetime.fromisoformat(row["stored_utc"])
        return at.astimezone(IST).date().isoformat() if at.tzinfo else None
    except (ValueError, TypeError, KeyError):
        return None


def report(db: sqlite3.Connection, day: date, ids=()) -> dict:
    """Caller supplies a read snapshot; only SELECTs, no schema creation or recovery."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def rows(table):
        if table not in tables:
            return []
        cur = db.execute(f"SELECT * FROM {table}")  # table names are internal constants
        names = [c[0] for c in cur.description]
        return [dict(zip(names, r)) for r in cur]

    signals = rows("signals")
    alerts = {r["key"]: r for r in rows("alert_log") if r["kind"] == "SIGNAL"}
    paper = {r["signal_id"]: r for r in rows("paper_trades")}
    shortlist = [r for r in rows("shortlist") if r["session_date"] == day.isoformat()]
    grouped = {sid: [] for sid in sorted(set(ids) | {r["strategy_id"] for r in signals})}
    unassigned = 0
    for row in signals:
        decision = json.loads(row["decision_json"])
        session = _session(row, decision)
        if session is None:
            unassigned += 1
        if session == day.isoformat():
            grouped[row["strategy_id"]].append((row, decision))
    strategies = []
    for sid, cohort in grouped.items():
        blocks = Counter()
        statuses = Counter(r["status"] for r, _ in cohort)
        for row, decision in cohort:
            if row["status"] == "NO_TRADE":
                blocks.update(set(decision.get("reason_codes") or ["REASON_NOT_RECORDED"]))
        deliveries = Counter(alerts["signal:" + r["signal_id"]]["status"] for r, _ in cohort
                              if "signal:" + r["signal_id"] in alerts)
        trades = [paper[r["signal_id"]] for r, _ in cohort if r["signal_id"] in paper]
        stages = {
            "symbols_scheduled": missing("Persist strategy, session, evaluation/bar ID and scheduled symbol list."),
            "usable_data": missing("Persist each scheduled evaluation's data-gate pass/fail and all reason codes "
                                   "(NO_CHAIN, STALE, EVENT_COVERAGE_UNKNOWN, etc.). Current snapshots and "
                                   "symbol quality events do not record per-strategy evaluations."),
            "setups_found": missing("Persist every strategy evaluation outcome and setup ID before deduplication "
                                    "and risk evaluation, including exceptions. Stored signals omit these losses."),
            "risk_approved": recorded(statuses["APPROVED"], "signals.status / decision_json",
                                      blocked_count=statuses["NO_TRADE"], block_reason_counts=dict(sorted(blocks.items())),
                                      status_counts=dict(sorted(statuses.items()))) if "signals" in tables else
                             missing("The signals table with persisted risk decisions is required."),
            "alerts_delivered": recorded(deliveries["SENT"], "alert_log joined by signal:<signal_id>",
                                         status_counts=dict(sorted(deliveries.items())),
                                         signals_without_alert_row=len(cohort) - sum(deliveries.values()))
                                if "alert_log" in tables and "signals" in tables else
                                missing("Persist signal-linked alert delivery status."),
            "alert_limit_drops": missing("Persist each signal's alert selection outcome, including TOP_PER_BAR "
                                         "(e.g. 3-per-bar cap), DAILY_CAP, switches, expiry and rank. Missing "
                                         "alert rows do not establish a cap drop."),
            "paper_fills_possible": missing("Persist each signal's fill eligibility outcome and timestamp, "
                                            "including rejected or missing quotes. Actual fills are evidence "
                                            "below, not a count of all possible fills."),
        }
        evidence = {
            "stored_setups": recorded(len(cohort), "signals (unique signal_id after deduplication)")
                             if "signals" in tables else missing("Persist signals."),
            "paper": recorded(sum(bool(t["entry_utc"]) for t in trades), "paper_trades.entry_utc",
                              meaning="Actual recorded entries for this decision-day cohort, as of query time",
                              status_counts=dict(sorted(Counter(t["status"] for t in trades).items())),
                              signals_without_paper_row=len(cohort) - len(trades))
                     if "paper_trades" in tables and "signals" in tables else missing("Persist paper trade entries."),
        }
        if sid == "stock_option_selling":
            reasons = Counter()
            for row in shortlist:
                reasons.update(set(reason.split(":", 1)[0] for reason in json.loads(row["reasons_json"])
                                   if ":" in reason))
            evidence["shortlist_snapshot"] = recorded(
                len(shortlist), "shortlist.session_date / reasons_json",
                meaning="Latest saved research snapshot for this session, not live evaluation outcomes; "
                        "rows are stock/expiry/side, not unique symbols. Reasons use explicit colon prefixes only.",
                reason_counts=dict(sorted(reasons.items())),
                status_counts=dict(sorted(Counter(r["status"] for r in shortlist).items()))) if "shortlist" in tables else missing(
                    "Persist daily research shortlist snapshots.")
        strategies.append({"strategy_id": sid, "stages": stages, "evidence": evidence})
    return {"date": day.isoformat(), "timezone": "Asia/Kolkata",
            "basis": "Decision-day cohort: decision_json.facts.decision_session, otherwise stored_utc in IST. "
                     "Counts are signal records, except where stated. Delivery and paper states are current, "
                     "not reconstructed at day end. No trading-calendar or historical scheduling claim.",
            "coverage": "Recorded evidence only; zero rows do not prove the engine ran. Strategy labels include "
                        "the current catalog and historical signal IDs, not a historical enabled list. "
                        "Paper trading does not require alert delivery. Block reasons may overlap.",
            "signals_with_unrecorded_day": unassigned, "strategies": strategies}


def report_path(path: str | Path, day: date, ids=()) -> dict:
    # mode=ro prevents creation/migration and avoids Store/Journal startup writes.
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        db.execute("BEGIN")
        return report(db, day, ids)
    finally:
        db.rollback()
        db.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, type=parse_date)
    parser.add_argument("--db", type=Path, help="Existing SQLite database; defaults to the configured feed database")
    args = parser.parse_args(argv)
    from .config import load_settings
    settings = load_settings()
    try:
        result = report_path(args.db or settings.db_path(), args.date, strategy_ids(settings))
    except sqlite3.Error as exc:
        parser.exit(1, f"Cannot read funnel database: {exc}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
