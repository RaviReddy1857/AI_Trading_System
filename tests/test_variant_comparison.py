"""The pre-registered 2023-2024 comparison (app/options/variant_comparison.py): the measures, the decision
rule exactly as registered in 6fa73df, the best-cycle removal, the per-year split, the period check, and
the wiring of each variant (which streams, which rules, whether the portfolio gate is used)."""
from collections import Counter
from datetime import date

import pytest

from app.options import variant_comparison as vc
from app.options.backtest import OPEN_AT_CUTOFF, OptionTrade
from app.options.option_history import OptionHistory
from tests.test_phase9_core import BT_FIRST, engine_for, stock_world


def tr(net, expiry="2023-03-30", entry="2023-03-01T04:00:00+00:00", exit_="2023-03-10T09:00:00+00:00",
       reason="TARGET", cost=100.0, marks=None):
    return OptionTrade(strategy_id="stock_option_selling", strategy_version="1", variant="strategy", symbol="X",
                       structure="CREDIT_SPREAD", expiry=expiry, legs=[], lot_size=1, lots=1, signal_id=f"s{net}{entry}",
                       signal_time=entry, regime="", entry_time=entry, entry_net=0.0, exit_time=exit_, exit_net=0.0,
                       exit_reason=reason, gross_pnl=net + cost, costs={"total": cost}, net_pnl=net,
                       price_source="option_history", marks=marks or [])


def row(net, dd, n):
    return {"net_incl_open_inr": net, "max_drawdown_incl_open_inr": dd, "trades": n}


def test_decision_rule_needs_all_three_conditions():
    base = row(-10_000, 50_000, 200)
    assert vc.qualifies(row(-9_999, 49_999, 50), base)["qualifies"]
    assert not vc.qualifies(row(-10_000, 40_000, 80), base)["qualifies"]       # equal net is not above
    assert not vc.qualifies(row(5_000, 50_000, 80), base)["qualifies"]         # equal drawdown is not below
    assert not vc.qualifies(row(5_000, 10_000, 49), base)["qualifies"]         # 49 closed trades


def test_preference_is_the_simplest_qualifying_variant_in_order_B_C_D_A():
    base = row(0, 100, 100)
    good, bad = row(10, 50, 60), row(-10, 50, 60)
    assert vc.decide({"baseline": base, "A": good, "B": bad, "C": good, "D": good})["preferred"] == "C"
    assert vc.decide({"baseline": base, "A": good, "B": bad, "C": bad, "D": bad})["preferred"] == "A"
    d = vc.decide({"baseline": base, "A": bad, "B": bad, "C": bad, "D": bad})
    assert d["preferred"] is None and "nothing is changed" in d["verdict"]


def test_measures_keep_open_positions_out_of_counts_but_in_equity():
    ts = [tr(1000), tr(-400, exit_="2023-03-20T09:00:00+00:00", reason="STOP"),
          tr(300, expiry="2023-04-27", exit_="2023-03-31T10:00:00+00:00", reason=OPEN_AT_CUTOFF)]
    m = vc.measures(ts, Counter({"DATA_INCOMPLETE_CAMPAIGNS": 1, "NO_SIGNAL:MARKET_WEAK": 4}), 1_000_000, 30)
    assert m["trades"] == 2 and m["net_pnl_inr"] == 600 and m["per_trade_inr"] == 300 and m["stops"] == 1
    assert m["open_at_cutoff"] == 1 and m["net_incl_open_inr"] == 900
    assert m["costs_inr"] == 200 and m["max_drawdown_closed_inr"] == 400 and m["profit_factor"] == 2.5
    assert m["data_incomplete_campaigns"] == 1 and m["data_incomplete_share_pct"] == 25.0
    assert m["blocked"] == {"MARKET_WEAK": 4} and m["low_sample"]


def test_without_best_cycle_removes_every_trade_of_the_best_expiry():
    ts = [tr(500, expiry="2023-03-30"), tr(400, expiry="2023-03-30"), tr(800, expiry="2023-04-27"),
          tr(-200, expiry="2023-05-25")]
    w = vc.without_best_cycle(ts, 1_000_000, 30)
    assert w["removed_expiry"] == "2023-03-30" and w["removed_trades"] == 2 and w["removed_net_inr"] == 900
    assert w["trades"] == 2 and w["net_pnl_inr"] == 600
    tie = vc.without_best_cycle([tr(100, expiry="2023-04-27"), tr(100, expiry="2023-03-30")], 1_000_000, 30)
    assert tie["removed_expiry"] == "2023-03-30"                                 # tie: the earlier expiry


def test_per_year_is_by_entry_year():
    ts = [tr(100, entry="2023-12-27T04:00:00+00:00", exit_="2024-01-05T09:00:00+00:00", expiry="2024-01-25"),
          tr(-50, entry="2024-02-01T04:00:00+00:00", exit_="2024-02-10T09:00:00+00:00", expiry="2024-02-29")]
    y = vc.per_year(ts, 1_000_000, 30)
    assert y["2023"]["trades"] == 1 and y["2023"]["net_pnl_inr"] == 100
    assert y["2024"]["trades"] == 1 and y["2024"]["net_pnl_inr"] == -50


def test_period_check_flags_anything_after_the_cutoff_or_before_the_start():
    last = date(2024, 12, 31)
    assert vc.check_period([tr(1, exit_="2024-12-31T09:00:00+00:00")], last) == []
    assert vc.check_period([tr(1, exit_="2025-01-01T09:00:00+00:00")], last)
    assert vc.check_period([tr(1, marks=[["2025-01-02", 5.0]])], last)
    assert vc.check_period([tr(1, entry="2022-12-30T04:00:00+00:00")], last)


@pytest.fixture(scope="module")
def world():
    return stock_world()


@pytest.mark.parametrize("name,streams,gated", [("baseline", {"baseline:PE", "baseline:CE"}, False),
                                                ("A", {"strategy"}, True), ("B", {"baseline:PE", "baseline:CE"}, False),
                                                ("C", {"baseline:PE", "baseline:CE"}, True), ("D", {"strategy"}, True)])
def test_each_variant_runs_its_registered_streams_and_gate(world, monkeypatch, name, streams, gated):
    cfg, store, base, _ = world
    eng = engine_for(cfg, store, base, OptionHistory(store, "sim"))
    eng.set_expiry_floor(BT_FIRST)
    seen = {"gate": False, "rules": None, "off": None}
    real_portfolio, real_stream = eng.run_portfolio, eng.run_stream

    def portfolio(st, keys, *a, **k):
        seen["gate"], seen["keys"], seen["st"] = True, {v for _, v in keys}, st
        return real_portfolio(st, keys, *a, **k)

    def stream(st, sym, sessions, v, *a, **k):
        seen.setdefault("keys", set()).add(v)
        seen["st"] = st
        return real_stream(st, sym, sessions, v, *a, **k)

    monkeypatch.setattr(eng, "run_portfolio", portfolio)
    monkeypatch.setattr(eng, "run_stream", stream)
    dev = [d for d in base.session_dates() if date(2025, 6, 2) <= d < date(2025, 10, 1)]
    trades, sk, gi = vc.run_variant(name, cfg, eng, ["RELIANCE"], dev)
    assert seen["gate"] is gated and seen["keys"] == streams and (gi is not None) is gated
    st = seen["st"]
    assert st.exit_policy == "stop"
    assert st.baseline_rules == (frozenset({"trend_block", "min_credit"}) if name in ("B", "C") else frozenset())
    assert st.params.market_block.enabled is (name != "D")
    assert st.params.trend_block.enabled and st.params.min_credit_to_max_loss == cfg.stock_option_selling.min_credit_to_max_loss
    assert all(t.exit_check == "intraday" for t in trades)


def test_variant_B_blocks_what_its_rules_block_and_the_baseline_does_not(world):
    """B is the baseline plus the trend block and the minimum credit: on the same streams it never takes a trade
    the baseline did not take, and every baseline trade it lacks was refused by one of its two rules or follows
    from an earlier refusal."""
    cfg, store, base, _ = world
    dev = [d for d in base.session_dates() if date(2025, 6, 2) <= d < date(2025, 10, 1)]
    out = {}
    for name in ("baseline", "B"):
        eng = engine_for(cfg, store, base, OptionHistory(store, "sim"))
        eng.set_expiry_floor(BT_FIRST)
        out[name] = vc.run_variant(name, cfg, eng, ["RELIANCE"], dev)
    b_keys = {(t.variant, t.expiry) for t in out["baseline"][0]}
    assert {(t.variant, t.expiry) for t in out["B"][0]} <= b_keys
    refused = {k.split(":", 1)[1] for k in out["B"][1] if k.startswith("NO_SIGNAL:")} - \
              {k.split(":", 1)[1] for k in out["baseline"][1] if k.startswith("NO_SIGNAL:")}
    assert refused <= {"DOWNTREND_BLOCK", "UPTREND_BLOCK", "CREDIT_TOO_SMALL"}


def test_main_refuses_the_live_database_file(tmp_path):
    from app.config import ROOT
    with pytest.raises(SystemExit):
        vc.main(["--db", str(ROOT / "data" / "market_live.db"), "--out", str(tmp_path)])


def test_render_shows_the_universe_lot_basis_costs_read_bound_and_audit():
    m = {**vc.measures([tr(100)], Counter(), 1_000_000, 30)}
    m.update(per_year=vc.per_year([tr(100)], 1_000_000, 30), without_best_expiry_cycle=vc.without_best_cycle([tr(100)], 1_000_000, 30),
             contracts_wanted_but_not_stored=0, incomplete=False, contracts_not_stored=[],
             volume_flags=vc.volume_flag_summary([tr(100)]), excluded_campaigns_listed=2)
    rows = {k: m for k in ("baseline", "A", "B", "C", "D")}
    rep = {"what": "x", "preregistration_commit": "6fa73df", "period": {"from": "2023-01-02", "to": "2024-12-31", "sessions": 1},
           "holdout_start": "2026-06-08", "capital_inr": 1e6, "exit_check": "intraday", "exit_policy": "stop", "stocks": ["X"],
           "data_quality_excluded_stock_years": [], "read_until": "2024-12-31",
           "universe": {"basis": "point_in_time", "ranked_on_sessions_before": "2023-01-02", "f_and_o_membership": "lot history"},
           "lot_size_coverage": {"basis": "historical", "label": "historical lot sizes", "stock_months_missing": 3},
           "costs": {"option_statutory_charges": "by date", "option_brokerage": "plan", "decision_days_without_a_known_rate": 0},
           "rows": rows, "portfolio_gate": {}, "sensitivity": {}, "decision": vc.decide(rows), "runtime_seconds": {}}
    text = vc.render(rep)
    assert "universe: point_in_time (ranked before 2023-01-02" in text and "stock-months without a lot size: 3" in text
    assert "nothing dated after 2024-12-31 was readable" in text and "excluded campaigns listed 2" in text
