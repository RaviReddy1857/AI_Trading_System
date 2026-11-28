"""Phase 9: the PRE-REGISTERED comparison of variants A-D against the no-filter baseline on 2023-2024
(docs/STATUS.md, "Phase 9 PRE-REGISTRATION of four variants and the decision rule", commit 6fa73df).

Nothing here is a parameter: the variants, the period, the execution, the measures and the decision
rule are the pre-registered ones.

  baseline  the no-filter baseline (baseline:PE and baseline:CE per stock), no portfolio limits
  A         the strategy (every rule), stocks side by side under the portfolio limits
  B         the baseline + trend block (both directions) + minimum credit, no portfolio limits
  C         B under the portfolio limits (every baseline stream side by side)
  D         A without the market block (MARKET_WEAK), under the portfolio limits

Execution: synchronized 5-minute bars ("intraday"), exit policy "stop", brokerage, taxes and slippage,
entry at the bar after the signal. Signals from the first 2023 session to the last 2024 session;
positions open at the last 2024 session are marked there (OPEN_AT_CUTOFF). Nothing later is used.

Decision (pre-registered): a variant qualifies when net_incl_open_inr is above the baseline's,
max_drawdown_incl_open_inr is below the baseline's and it has at least 50 closed trades. The simplest
qualifying variant is preferred, in the order B, C, D, A; none qualifying means nothing is changed.

Harness (review fixes 2026-11-28, after the b5914b5 run): the store is read-bounded at the period's last
session (no later row can be read); the universe is ranked point in time on the sessions before the period
(--universe current_2026 keeps the downloaded 2026 list, labelled); lot sizes are those of each contract's
expiry month (--lot-sizes current = today's list, labelled); statutory charges are priced by date; every
data-incomplete campaign is listed with its reason; fill and decision bars with zero or no volume are flagged.

Run (read-only: pass a COPY of the live database):
    python -m app.options.variant_comparison --db <snapshot.db> --out <dir>
"""
from __future__ import annotations

import argparse
import json
import time
from collections import Counter
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path

from ..quality import IST
from .backtest import OPEN_AT_CUTOFF, baseline_variants, option_stats, volume_flag_summary

PERIOD_YEARS = (2023, 2024)                       # pre-registered: first 2023 session to the last 2024 session
PERIOD = (date(PERIOD_YEARS[0], 1, 1), date(PERIOD_YEARS[1], 12, 31))
EXIT_CHECK = "intraday"
EXIT_POLICY = "stop"
MIN_CLOSED_TRADES = 50
PREFERENCE = ("B", "C", "D", "A")
SENSITIVITY_SHARE_PCT = 30.0
PREREGISTRATION = "6fa73df"
VARIANTS = {
    "baseline": "no-filter baseline: both sides on the fixed schedule, no portfolio limits",
    "A": "strategy, every rule, portfolio limits",
    "B": "baseline + trend block (both directions) + minimum credit 0.10; hedge, sizing, liquidity as the baseline",
    "C": "B + portfolio limits (all stocks side by side)",
    "D": "A without the market block (MARKET_WEAK)",
}


def _day(ts: str) -> date:
    return datetime.fromisoformat(ts).astimezone(IST).date()


def entry_year(t) -> int:
    return _day(t.entry_time).year


def measures(trades: list, skipped: Counter, capital: float, min_trades: int) -> dict:
    """The pre-registered measures plus the ones asked for in the run instruction. Closed trades give the
    count, win rate, net, per trade, costs, closed-trade drawdown and profit factor; the decision figures
    include positions open at the cutoff, marked there (net_incl_open_inr, max_drawdown_incl_open_inr)."""
    s = option_stats(trades, capital, min_trades)
    closed = [t for t in trades if t.exit_reason != OPEN_AT_CUTOFF]
    kept = len(trades)
    excluded = skipped.get("DATA_INCOMPLETE_CAMPAIGNS", 0)
    return {
        "trades": s["trades"], "win_rate_pct": s["win_rate_pct"], "net_pnl_inr": s["net_pnl_inr"],
        "per_trade_inr": round(s["net_pnl_inr"] / s["trades"], 2) if s["trades"] else None,
        "costs_inr": s["costs_inr"],
        "max_drawdown_closed_inr": s["max_drawdown_inr"],
        "profit_factor": s["profit_factor"], "low_sample": s["low_sample"],
        "open_at_cutoff": s["open_at_cutoff"]["positions"],
        "open_at_cutoff_unrealised_inr": s["open_at_cutoff"].get("unrealised_inr", 0.0),
        "net_incl_open_inr": s["net_incl_open_inr"],
        "max_drawdown_incl_open_inr": s["max_drawdown_incl_open_inr"],
        "stops": sum(1 for t in closed if t.exit_reason == "STOP"),
        "exits": dict(sorted(Counter(t.exit_reason for t in trades).items())),
        "data_incomplete_campaigns": excluded,
        "data_incomplete_share_pct": round(excluded / (kept + excluded) * 100, 1) if kept + excluded else None,
        "valuation_unknown_at_cutoff": skipped.get("OPEN_AT_CUTOFF_VALUATION_UNKNOWN", 0),
        "blocked": {k.split(":", 1)[1]: v for k, v in sorted(skipped.items()) if k.startswith("NO_SIGNAL:")},
    }


def per_year(trades: list, capital: float, min_trades: int) -> dict:
    """By the year of the entry (a trade entered in 2023 and closed in 2024 counts in 2023)."""
    out = {}
    for y in range(PERIOD[0].year, PERIOD[1].year + 1):
        ts = [t for t in trades if entry_year(t) == y]
        out[str(y)] = measures(ts, Counter(), capital, min_trades)
        for k in ("data_incomplete_campaigns", "data_incomplete_share_pct", "valuation_unknown_at_cutoff", "blocked"):
            out[str(y)].pop(k)
    return out


def without_best_cycle(trades: list, capital: float, min_trades: int) -> dict:
    """The result with the single best expiry cycle removed: every trade (closed or open at the cutoff) on
    the expiry whose trades together have the highest net P&L (open positions at their cutoff mark) is
    taken out; ties go to the earlier expiry."""
    by: dict[str, float] = {}
    for t in trades:
        by[t.expiry] = by.get(t.expiry, 0.0) + t.net_pnl
    if not by:
        return {"removed_expiry": None, "removed_net_inr": None, **measures([], Counter(), capital, min_trades)}
    best = max(sorted(by), key=lambda e: by[e])
    rest = [t for t in trades if t.expiry != best]
    m = measures(rest, Counter(), capital, min_trades)
    for k in ("data_incomplete_campaigns", "data_incomplete_share_pct", "valuation_unknown_at_cutoff", "blocked"):
        m.pop(k)
    return {"removed_expiry": best, "removed_trades": len(trades) - len(rest), "removed_net_inr": round(by[best], 2), **m}


def qualifies(row: dict, base: dict) -> dict:
    """The pre-registered test, all three conditions."""
    net = row["net_incl_open_inr"] > base["net_incl_open_inr"]
    dd = row["max_drawdown_incl_open_inr"] < base["max_drawdown_incl_open_inr"]
    n = row["trades"] >= MIN_CLOSED_TRADES
    return {"net_above_baseline": net, "drawdown_below_baseline": dd, "at_least_50_closed_trades": n,
            "qualifies": net and dd and n}


def decide(rows: dict) -> dict:
    """{variant: measures} with "baseline" -> the verdict of the pre-registered rule."""
    base = rows["baseline"]
    tests = {v: qualifies(rows[v], base) for v in PREFERENCE}
    preferred = next((v for v in PREFERENCE if tests[v]["qualifies"]), None)
    return {"tests": tests, "preferred": preferred,
            "verdict": (f"variant {preferred} is preferred (simplest qualifying, order B, C, D, A); adopting it is a change "
                        f"of the specification and needs the user's approval") if preferred else
                       "no variant qualifies: no variant is preferred and nothing is changed"}


def check_period(trades: list, last: date) -> list[str]:
    """Every entry, exit and mark lies inside the pre-registered period."""
    bad = []
    for t in trades:
        days = [_day(t.signal_time), _day(t.entry_time), _day(t.exit_time)]
        days += [m[0] if isinstance(m[0], date) else date.fromisoformat(m[0]) for m in (t.marks or [])]
        if min(days) < PERIOD[0] or max(days) > last:
            bad.append(f"{t.symbol} {t.expiry} {t.entry_time} -> {t.exit_time}")
    return bad


# ---------------- the run ----------------
def run_variant(name: str, settings, eng, syms: list[str], sessions: list[date]) -> tuple[list, Counter, dict]:
    """The variant's trades, skipped counts and portfolio gate summary. eng.exclusion_log holds this run's
    excluded campaigns and entries not made afterwards (it is reset here)."""
    from .portfolio import PortfolioGate
    from .stock_backtest import variant
    eng.exclusion_log = []
    sk = Counter()
    gate_info = None
    if name == "baseline":
        st, streams, gated = variant(settings), "baseline", False
    elif name == "A":
        st, streams, gated = variant(settings), "strategy", True
    elif name == "B":
        st, streams, gated = variant(settings, baseline_rules=("trend_block", "min_credit")), "baseline", False
    elif name == "C":
        st, streams, gated = variant(settings, baseline_rules=("trend_block", "min_credit")), "baseline", True
    elif name == "D":
        st, streams, gated = variant(settings, off=("market_block",)), "strategy", True
    else:
        raise ValueError(name)
    assert st.exit_policy == EXIT_POLICY
    keys = [(s, v) for s in syms for v in (baseline_variants(st) if streams == "baseline" else ["strategy"])]
    if gated:
        gate = PortfolioGate(settings, eng)
        trades = eng.run_portfolio(st, keys, sessions, sk, gate, EXIT_CHECK)
        gate_info = gate.summary()
    else:
        trades = []
        for sym, v in keys:
            trades += eng.run_stream(st, sym, sessions, v, sk, exit_check=EXIT_CHECK)
        trades.sort(key=lambda t: (t.exit_time, t.symbol, t.variant))
    return trades, sk, gate_info


def main(argv: list[str] | None = None) -> int:
    from ..backtest import Engine, load_calendar
    from ..config import ROOT, load_settings
    from ..data_quality import RULE, excluded_sessions
    from ..store import Store
    from .option_history import OptionHistory, OptionIntraday
    from .stock_backtest import point_in_time_universe, read_status
    from .backtest import OptionEngine
    from .stock_selling import phase9_settings

    ap = argparse.ArgumentParser(description="Pre-registered 2023-2024 comparison of variants A-D (read-only)")
    ap.add_argument("--db", required=True, help="a COPY of the live database (never the live file)")
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--universe", choices=["point_in_time", "current_2026"],
                    help="default stock_option_selling.backtest.universe")
    ap.add_argument("--lot-sizes", choices=["historical", "current"], help="default options.backtest.lot_size_basis")
    args = ap.parse_args(argv)
    db = Path(args.db).resolve()
    live = (ROOT / "data" / "market_live.db").resolve()
    if db == live:
        ap.error("pass a copy of the live database, not the live file")
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()

    settings = phase9_settings(load_settings(ROOT / "config.yaml"))      # committed config only (no local overrides)
    sos = settings.stock_option_selling
    assert settings.account.capital_inr == 1_000_000, settings.account.capital_inr
    assert sos.portfolio.enabled and sos.min_credit_to_max_loss == 0.10 and sos.max_risk_per_position_pct == 2.5
    # read bound: no row dated after the period's last day can be read at all (bars, option bars, flows,
    # corrections, corporate actions); the holdout is far later still
    store = Store(db, live=True, read_until=PERIOD[1])
    base = Engine(settings, store, "breeze", calendar=load_calendar(settings, store))
    hist = OptionHistory(store, "breeze", None)                          # stored prices only: nothing is fetched
    eng = OptionEngine(settings, store, "breeze", hist, base, intraday=OptionIntraday(hist), lot_basis=args.lot_sizes)
    all_sessions = base.session_dates()
    sessions = [d for d in all_sessions if PERIOD[0] <= d <= PERIOD[1]]
    hold = settings.backtest.holdout_start["1day"]
    assert sessions and sessions[-1] < hold and all_sessions[-1] <= PERIOD[1]

    status = read_status(settings)
    basis = args.universe or sos.backtest.universe
    if basis == "point_in_time":
        syms, universe = point_in_time_universe(settings, eng, sessions[0])
    else:
        syms = list(status["stocks"])
        universe = {"basis": "current_2026", "note": "the 30 priority stocks as downloaded (ranked before the 2026 holdout "
                                                    "start): NOT point in time for 2023-2024"}
    missing = [s for s in syms if not set(PERIOD_YEARS) <= set(status["complete"].get(s, ()))]
    if missing:
        print(f"{PERIOD_YEARS[0]}-{PERIOD_YEARS[1]} option history not complete for: " + ", ".join(missing)
              + " (download them first; nothing was run)")
        return 1
    verdicts = store.quality_years()
    assert verdicts and all(v["rule"] == RULE for v in verdicts)
    eng.no_entry = excluded_sessions(verdicts, all_sessions)
    dq = [f"{v['symbol']} {v['year']}" for v in verdicts if v["excluded"] and v["symbol"] in syms
          and PERIOD[0].year <= v["year"] <= PERIOD[1].year]
    eng.last_session = sessions[-1]
    eng._iv.clear()
    eng.set_expiry_floor(date(PERIOD[0].year - 1, 1, 1))     # as downloaded: one earlier year for the IV rank

    cap, min_n = settings.account.capital_inr, settings.backtest.min_trades
    rows, all_trades, timing, wanted, gates, sens, audit = {}, {}, {}, {}, {}, {}, {}
    for name in ("baseline", "A", "B", "C", "D"):
        t1 = time.monotonic()
        m0 = hist.misses + eng.intraday.misses
        n0 = {("daily",) + k for k in hist.not_stored} | {("5minute",) + k for k in eng.intraday.not_stored}
        trades, sk, gi = run_variant(name, settings, eng, syms, sessions)
        audit[name] = [{"comparison_variant": name, **x} for x in eng.exclusion_log]
        wanted[name] = hist.misses + eng.intraday.misses - m0
        n1 = {("daily",) + k for k in hist.not_stored} | {("5minute",) + k for k in eng.intraday.not_stored}
        timing[name] = round(time.monotonic() - t1, 1)
        bad = check_period(trades, sessions[-1])
        assert not bad, bad[:5]
        r = measures(trades, sk, cap, min_n)
        r["per_year"] = per_year(trades, cap, min_n)
        r["without_best_expiry_cycle"] = without_best_cycle(trades, cap, min_n)
        r["contracts_wanted_but_not_stored"] = wanted[name]
        r["incomplete"] = wanted[name] > 0
        r["contracts_not_stored"] = sorted(" ".join(str(x) for x in k) for k in n1 - n0)   # new to this variant
        r["volume_flags"] = volume_flag_summary(trades)
        r["excluded_campaigns_listed"] = sum(1 for x in audit[name] if x["kind"] == "campaign_excluded")
        rows[name], all_trades[name], gates[name] = r, trades, gi
        print(f"{name:8s} done in {timing[name]} s: {r['trades']} closed trades, net incl open {r['net_incl_open_inr']}",
              flush=True)
        if (r["data_incomplete_share_pct"] or 0) > SENSITIVITY_SHARE_PCT:
            eng.sync_missing_at_daily_close = True
            try:
                st_tr, st_sk, _ = run_variant(name, settings, eng, syms, sessions)
            finally:
                eng.sync_missing_at_daily_close = False
            s = measures(st_tr, st_sk, cap, min_n)
            s["label"] = ("SENSITIVITY, not the primary result: a session of an open spread without a synchronized "
                          "5-minute bar is judged on the legs' daily closes instead of excluding the campaign")
            sens[name] = s
    decision = decide(rows)
    report = {
        "what": "pre-registered comparison of variants A-D against the no-filter baseline, 2023-2024",
        "preregistration_commit": PREREGISTRATION, "variants": VARIANTS,
        "period": {"from": sessions[0].isoformat(), "to": sessions[-1].isoformat(), "sessions": len(sessions)},
        "holdout_start": hold.isoformat(), "capital_inr": cap, "exit_check": EXIT_CHECK, "exit_policy": EXIT_POLICY,
        "stocks": syms, "universe": universe, "data_quality_excluded_stock_years": dq,
        "read_until": PERIOD[1].isoformat(),
        "lot_size_coverage": eng.lot_size_coverage(syms, sessions),
        "costs": {**eng.costs.info(), "dated": eng.dated_costs,
                  "decision_days_without_a_known_rate": len(eng.costs_unknown_days)},
        "events": "not available historically (BYPASSED_CHECKS): applies to no variant and not to the baseline",
        "per_year_basis": "by the year of the entry", "drawdown_basis": {
            "max_drawdown_closed_inr": "closed trades in exit order",
            "max_drawdown_incl_open_inr": "daily mark-to-market equity incl. positions open at the cutoff (decision figure)"},
        "best_cycle_basis": "the expiry whose trades (closed and open-at-cutoff marks) have the highest net is removed",
        "rows": rows, "portfolio_gate": gates, "sensitivity": sens, "decision": decision,
        "exclusion_audit": audit,
        "runtime_seconds": {**timing, "total": round(time.monotonic() - t0, 1)},
        "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    (out_dir / "variant_comparison_2023_2024.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    (out_dir / "variant_comparison_2023_2024_trades.json").write_text(
        json.dumps({k: [asdict(t) for t in v] for k, v in all_trades.items()}, default=str), encoding="utf-8")
    text = render(report)
    (out_dir / "variant_comparison_2023_2024.txt").write_text(text, encoding="utf-8")
    print(text)
    return 0


def _f(x, nd=0) -> str:
    if x is None:
        return "-"
    return f"{x:,.{nd}f}"


def render(rep: dict) -> str:
    L = [f"{rep['what']} (pre-registration {rep['preregistration_commit']})",
         f"period {rep['period']['from']} .. {rep['period']['to']} ({rep['period']['sessions']} sessions); holdout from "
         f"{rep['holdout_start']} untouched; capital Rs {rep['capital_inr']:,.0f}; {rep['exit_check']} execution, exit "
         f"policy {rep['exit_policy']}; {len(rep['stocks'])} stocks",
         f"data-quality exclusions (no entries): {', '.join(rep['data_quality_excluded_stock_years']) or 'none'}",
         f"universe: {rep['universe']['basis']}" + (f" (ranked before {rep['universe'].get('ranked_on_sessions_before')}; "
                                                    f"{rep['universe'].get('f_and_o_membership')})"
                                                    if rep['universe']['basis'] == 'point_in_time' else
                                                    f" ({rep['universe'].get('note')})"),
         f"lot sizes: {rep['lot_size_coverage']['label']}"
         + (f"; stock-months without a lot size: {rep['lot_size_coverage'].get('stock_months_missing', 0)}"
            if rep['lot_size_coverage']['basis'] == 'historical' else ""),
         f"costs: statutory {rep['costs']['option_statutory_charges']}; brokerage {rep['costs']['option_brokerage']}; "
         f"decision days without a known rate {rep['costs']['decision_days_without_a_known_rate']}",
         f"read bound: nothing dated after {rep['read_until']} was readable", ""]
    hdr = (f"{'':9s}{'trades':>7s}{'win%':>7s}{'net Rs':>12s}{'/trade':>9s}{'costs Rs':>11s}{'DD closed':>11s}"
           f"{'PF':>6s}{'open':>5s}{'net incl open':>15s}{'DD incl open':>14s}{'incompl':>8s}  flags")
    L.append(hdr)
    for k, r in rep["rows"].items():
        flags = (["LOW SAMPLE"] if r["low_sample"] else []) + (["INCOMPLETE"] if r["incomplete"] else [])
        L.append(f"{k:9s}{r['trades']:7d}{_f(r['win_rate_pct'], 1):>7s}{_f(r['net_pnl_inr']):>12s}"
                 f"{_f(r['per_trade_inr']):>9s}{_f(r['costs_inr']):>11s}{_f(r['max_drawdown_closed_inr']):>11s}"
                 f"{_f(r['profit_factor'], 2):>6s}{r['open_at_cutoff']:5d}{_f(r['net_incl_open_inr']):>15s}"
                 f"{_f(r['max_drawdown_incl_open_inr']):>14s}"
                 f"{r['data_incomplete_campaigns']:>4d}/{_f(r['data_incomplete_share_pct'], 1)}%  {' '.join(flags)}")
    L.append("")
    L.append("per year (by entry year): trades / win% / net Rs closed / net incl open / DD closed / PF")
    for k, r in rep["rows"].items():
        L.append(f"  {k:9s}" + "   ".join(
            f"{y}: {x['trades']} / {_f(x['win_rate_pct'], 1)} / {_f(x['net_pnl_inr'])} / {_f(x['net_incl_open_inr'])} / "
            f"{_f(x['max_drawdown_closed_inr'])} / {_f(x['profit_factor'], 2)}" + (" LOW SAMPLE" if x["low_sample"] else "")
            for y, x in r["per_year"].items()))
    L.append("")
    L.append("without the single best expiry cycle: removed expiry (its net) -> trades / net closed / net incl open / PF")
    for k, r in rep["rows"].items():
        w = r["without_best_expiry_cycle"]
        L.append(f"  {k:9s}{w['removed_expiry']} ({_f(w['removed_net_inr'])}, {w.get('removed_trades')} trades) -> "
                 f"{w['trades']} / {_f(w['net_pnl_inr'])} / {_f(w['net_incl_open_inr'])} / {_f(w['profit_factor'], 2)}"
                 + (" LOW SAMPLE" if w["low_sample"] else ""))
    L.append("")
    L.append("blocked signals / exits:")
    for k, r in rep["rows"].items():
        L.append(f"  {k:9s}blocked {r['blocked']}")
        L.append(f"  {'':9s}exits {r['exits']}; valuation unknown at cutoff {r['valuation_unknown_at_cutoff']}; "
                 f"contracts wanted but not stored {r['contracts_wanted_but_not_stored']}"
                 + (f" ({'; '.join(r['contracts_not_stored'])})" if r["contracts_not_stored"] else ""))
    for k, r in rep["rows"].items():
        v = r["volume_flags"]
        L.append(f"  {k:9s}excluded campaigns listed {r['excluded_campaigns_listed']} (audit in the json); trades with a "
                 f"zero/absent-volume leg: entry {v['entry_bar_zero_volume']}/{v['entry_bar_absent_volume']}, exit "
                 f"{v['exit_bar_zero_volume']}/{v['exit_bar_absent_volume']}, deciding bar "
                 f"{v['decision_bar_zero_volume']}/{v['decision_bar_absent_volume']}")
    for k, g in rep["portfolio_gate"].items():
        if g:
            L.append(f"  portfolio gate {k}: {g}")
    for k, s in rep["sensitivity"].items():
        L.append(f"  {s['label']} - {k}: trades {s['trades']}, net incl open {_f(s['net_incl_open_inr'])}, "
                 f"DD incl open {_f(s['max_drawdown_incl_open_inr'])}, still excluded {s['data_incomplete_campaigns']}")
    L.append("")
    L.append("decision rule (pre-registered): net incl open > baseline, DD incl open < baseline, >= 50 closed trades; "
             "preference B, C, D, A")
    for v, t in rep["decision"]["tests"].items():
        L.append(f"  {v}: net above {t['net_above_baseline']}, DD below {t['drawdown_below_baseline']}, "
                 f">= 50 trades {t['at_least_50_closed_trades']} -> {'QUALIFIES' if t['qualifies'] else 'does not qualify'}")
    L.append(f"VERDICT: {rep['decision']['verdict']}")
    L.append(f"runtime (s): {rep['runtime_seconds']}")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
