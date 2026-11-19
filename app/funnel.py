"""Read-only daily evidence report. Missing instrumentation is never a zero."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3

from .quality import IST
from .calendar import MarketCalendar
from .journal import decision_session


def parse_date(value: str) -> date:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("date must be YYYY-MM-DD")
    return date.fromisoformat(value)


def missing(logging_needed: str) -> dict:
    return {"status": "NOT RECORDED", "count": None, "logging_needed": logging_needed}


def recorded(count: int, source: str, **details) -> dict:
    return {"status": "RECORDED", "count": count, "source": source, **details}


def report(db: sqlite3.Connection, day: date, *, today: date | None = None) -> dict:
    """Caller supplies a read snapshot; only SELECTs, no schema creation or recovery."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    errors = []

    def parsed(raw, expected, field, ref):
        try:
            value = json.loads(raw)
            if not isinstance(value, expected):
                raise ValueError()
            return value
        except (ValueError, TypeError):
            errors.append({"record": ref, "field": field, "problem": "Malformed or missing JSON"})
            return expected()

    def rows(table, where="1=1", args=(), columns="*"):
        if table not in tables:
            return []
        cur = db.execute(f"SELECT {columns} FROM {table} WHERE {where}", args)  # internal SQL only
        names = [c[0] for c in cur.description]
        return [dict(zip(names, r)) for r in cur]

    start = datetime.combine(day, datetime.min.time(), IST).astimezone(timezone.utc)
    # Adjacent days cover delayed storage and morning signals built on the prior close.
    lower, upper = (start - timedelta(days=1)).isoformat(), (start + timedelta(days=2)).isoformat()
    signals = rows("signals", "(stored_utc >= ? AND stored_utc < ?) OR (created_utc >= ? AND created_utc < ?)",
                   (lower, upper, lower, upper),
                   "signal_id, strategy_id, status, stored_utc, decision_json, card_json")
    shortlist = rows("shortlist", "session_date=?", (day.isoformat(),))
    grouped = {}
    unassigned = 0
    for row in signals:
        decision = parsed(row["decision_json"], dict, "decision_json", row["signal_id"])
        if not isinstance(decision.get("facts", {}), dict):
            errors.append({"record": row["signal_id"], "field": "decision_json.facts", "problem": "Not an object"})
            decision["facts"] = {}
        session = decision_session({**row, "decision": decision})
        if session is None:
            unassigned += 1
        if session == day:
            grouped.setdefault(row["strategy_id"], []).append((row, decision))
    if shortlist:
        grouped.setdefault("stock_option_selling", [])
    # Primary-key lookups only for this cohort: never load all alert/paper history.
    alerts, paper = {}, {}
    for cohort in grouped.values():
        for row, _ in cohort:
            key = row["signal_id"]
            for a in rows("alert_log", "key=? AND kind='SIGNAL'", ("signal:" + key,), "key, status, error"):
                alerts[a["key"]] = a
            for p in rows("paper_trades", "signal_id=?", (key,), "signal_id, status, entry_utc, exit_reason"):
                paper[key] = p
    strategies = []
    for sid, cohort in sorted(grouped.items()):
        blocks = Counter()
        statuses = Counter(r["status"] for r, _ in cohort)
        for row, decision in cohort:
            if row["status"] == "NO_TRADE":
                codes = decision.get("reason_codes")
                if isinstance(codes, list) and codes and all(isinstance(c, str) for c in codes):
                    blocks.update(set(codes))
                else:
                    blocks["REASON_NOT_RECORDED"] += 1
        suppression = Counter()
        cards_known = 0
        for row, _ in cohort:
            if row["status"] != "APPROVED":
                continue  # NO_TRADE alone also makes card.alert.allowed false.
            card = parsed(row["card_json"], dict, "card_json", row["signal_id"])
            alert = card.get("alert")
            if isinstance(alert, dict) and isinstance(alert.get("allowed"), bool):
                cards_known += 1
                if not alert["allowed"]:
                    why = alert.get("why")
                    suppression[why if isinstance(why, str) and why else "REASON_NOT_RECORDED"] += 1
        deliveries = Counter(alerts["signal:" + r["signal_id"]]["status"] for r, _ in cohort
                              if "signal:" + r["signal_id"] in alerts)
        trades = [paper[r["signal_id"]] for r, _ in cohort if r["signal_id"] in paper]
        paper_by_risk = {}
        for status in sorted(statuses):
            members = [r for r, _ in cohort if r["status"] == status]
            outcomes = [paper[r["signal_id"]] for r in members if r["signal_id"] in paper]
            paper_by_risk[status] = {
                "paper_rows": len(outcomes), "actual_entries": sum(bool(t["entry_utc"]) for t in outcomes),
                "status_counts": dict(sorted(Counter(t["status"] for t in outcomes).items())),
                "exit_reason_counts": dict(sorted(Counter(t["exit_reason"] for t in outcomes if t["exit_reason"]).items())),
                "signals_without_paper_row": len(members) - len(outcomes)}
        cohort_alerts = [alerts["signal:" + r["signal_id"]] for r, _ in cohort if "signal:" + r["signal_id"] in alerts]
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
            "alert_limit_drops": {
                **missing("Persist TOP_PER_BAR (including rank), DAILY_CAP and expiry before enqueue. "
                          "Card suppression and queued failures are not cap drops; missing rows prove neither."),
                "status": "PARTIAL" if "signals" in tables else "NOT RECORDED",
                "source": "signals.card_json.alert and alert_log",
                "approved_cards_with_alert_outcome": cards_known,
                "approved_card_suppression_reason_counts": dict(sorted(suppression.items())),
                "approved_cards_without_alert_outcome": statuses["APPROVED"] - cards_known,
                "queued_not_delivered_error_counts": dict(sorted(Counter(
                    a["error"] or "REASON_NOT_RECORDED" for a in cohort_alerts if a["status"] == "NOT_DELIVERED").items())),
                "meaning": "Stored card outcomes and current queued failures only; no reconstructed selection history."},
            "paper_fills_possible": {
                **missing("Persist explicit eligibility/rejection reasons for signals without a paper row. "
                          "PENDING does not prove a fill was possible; missing rows do not prove ineligibility."),
                "status": "PARTIAL" if {"signals", "paper_trades"} <= tables else "NOT RECORDED",
                "source": "paper_trades.status / entry_utc / exit_reason",
                "recorded_outcomes_by_signal_status": paper_by_risk},
        }
        evidence = {
            "stored_setups": recorded(len(cohort), "signals (unique signal_id after deduplication)")
                             if "signals" in tables else missing("Persist signals."),
            "paper": recorded(sum(bool(t["entry_utc"]) for t in trades), "paper_trades.entry_utc",
                              meaning="Actual recorded entries for this decision-day cohort, as of query time",
                              status_counts=dict(sorted(Counter(t["status"] for t in trades).items())),
                              by_signal_status=paper_by_risk,
                              signals_without_paper_row=len(cohort) - len(trades))
                     if "paper_trades" in tables and "signals" in tables else missing("Persist paper trade entries."),
        }
        if sid == "stock_option_selling":
            reasons = Counter()
            for row in shortlist:
                reasons.update(set(reason.split(":", 1)[0] for reason in parsed(
                    row["reasons_json"], list, "shortlist.reasons_json", row["stock"])
                    if isinstance(reason, str) and ":" in reason))
            evidence["shortlist_snapshot"] = recorded(
                len(shortlist), "shortlist.session_date / reasons_json",
                meaning="Latest saved research snapshot for this session, not live evaluation outcomes; "
                        "rows are stock/expiry/side, not unique symbols. Reasons use explicit colon prefixes only.",
                reason_counts=dict(sorted(reasons.items())),
                status_counts=dict(sorted(Counter(r["status"] for r in shortlist).items()))) if "shortlist" in tables else missing(
                    "Persist daily research shortlist snapshots.")
        strategies.append({"strategy_id": sid, "stages": stages, "evidence": evidence})
    holidays = {}
    for row in rows("holidays"):
        try:
            holidays[date.fromisoformat(row["date"])] = row["note"]
        except (TypeError, ValueError):
            errors.append({"record": row["date"], "field": "holidays.date", "problem": "Invalid date"})
    calendar = MarketCalendar(holidays)
    trading_day = calendar.is_trading_day(day)
    future = day > (today if today is not None else datetime.now(IST).date())
    no_data = not strategies
    notices = []
    if not trading_day:
        notices.append("Non-trading day: " + (calendar.holiday_name(day) or
                                             ("weekend" if day.weekday() >= 5 else "recorded holiday")) + ".")
    if future:
        notices.append("Future date; this is not a completed trading session.")
    if no_data:
        notices.append("No recorded signal or shortlist evidence for this day in the query window; this does not prove the engine ran.")
    if not calendar.covers(day, day):
        notices.append("Holiday-calendar coverage is not verified for this date.")
    return {"date": day.isoformat(), "timezone": "Asia/Kolkata", "trading_day": trading_day,
            "calendar_coverage_verified": calendar.covers(day, day), "future_date": future,
            "no_data": no_data, "message": " ".join(notices), "data_errors": errors,
            "missing_tables": sorted({"signals", "alert_log", "paper_trades", "shortlist", "holidays"} - tables),
            "query_window": {"from_utc": lower, "until_utc_exclusive": upper, "candidate_signals": len(signals)},
            "basis": "Decision-day cohort: decision_json.facts.decision_session, otherwise stored_utc in IST. "
                     "Counts are signal records, except where stated. Delivery and paper states are current, "
                     "not reconstructed at day end. Only strategies with recorded evidence are shown.",
            "coverage": "Recorded evidence only. Candidates have stored_utc or created_utc inside the selected "
                        "IST day plus one adjacent day on each side. Imported records with both timestamps outside "
                        "that window are not included, even if their explicit decision session matches. "
                        "Paper trading does not require alert delivery and can include NO_TRADE signals blocked "
                        "only by real-book rules; paper outcomes are split by signal risk status. Block reasons may overlap.",
            "signals_with_unrecorded_day": unassigned, "strategies": strategies}


def report_path(path: str | Path, day: date, *, today: date | None = None) -> dict:
    # mode=ro prevents creation/migration and avoids Store/Journal startup writes.
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        db.execute("BEGIN")
        return report(db, day, today=today)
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
        result = report_path(args.db or settings.db_path(), args.date)
    except sqlite3.Error as exc:
        parser.exit(1, f"Cannot read funnel database: {exc}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
