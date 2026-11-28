"""Backtest harness fixes after the 2023-2024 variant comparison (b5914b5), audit of 2026-11-28:
1 point-in-time universe, 2 historical lot sizes per expiry, 3 statutory charges by date, 4 an audit of every
excluded campaign, 5 a read bound so a run cannot read holdout rows, 6 no release of a position or reservation
on information known only later in the session, 7 volume kept through synchronisation and flagged."""
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.config import Costs, load_settings
from app.costs import CostModel, MissingCostRates, money
from app.history import daily_start
from app.models import Bar
from app.options.backtest import DECIDE, OptionEngine, session_end, synchronized_bars, volume_flag_summary
from app.options.option_history import INTRADAY, IntradayBar, OptionHistory, OptionIntraday, volume_flag
from app.options.stock_backtest import point_in_time_universe, variant
from app.quality import IST
from app.store import Store
from tests.test_phase9_core import BT_FIRST, LOT_BT, NOW, engine_for, settings, stock_world

UTC = timezone.utc
DEV = (date(2025, 6, 2), date(2025, 10, 1))


def real_costs():
    """The committed config.yaml costs, with the dated schedule (test settings() use fixed TEST_COSTS without one)."""
    return load_settings().costs


def dev_sessions(base):
    return [d for d in base.session_dates() if DEV[0] <= d < DEV[1]]


def at(d, hh, mm):
    return datetime.combine(d, time(hh, mm), IST).astimezone(UTC)


# ======================= 1. point-in-time universe =======================
def bars_for(sym, start, n, value_before, value_after, switch):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            vol = value_before if d < switch else value_after
            out.append(Bar(sym, daily_start(d), 100, 101, 99, 100, vol))
        d += timedelta(days=1)
    return out


def test_point_in_time_universe_ranks_only_on_sessions_before_the_period():
    cfg = settings()
    stocks = [i.symbol for i in cfg.watchlist if i.kind == "stock"][:3]
    a, b, c = stocks
    start = date(2023, 1, 2)
    # a is the most liquid before the period start; c only after it (a later surge must not count)
    daily = {a: bars_for(a, date(2022, 8, 1), 200, 3e6, 1e5, start),
             b: bars_for(b, date(2022, 8, 1), 200, 2e6, 2e6, start),
             c: bars_for(c, date(2022, 8, 1), 200, 1e6, 9e7, start)}
    eng = SimpleNamespace(base=SimpleNamespace(daily=lambda s: daily.get(s, [])), lot_size=lambda s: 100,
                          store=SimpleNamespace(lot_size_history=lambda: {}))
    syms, info = point_in_time_universe(cfg, eng, start, n=3)
    assert syms == [a, b, c] and info["ranked_on_sessions_before"] == "2023-01-02"
    assert "TODAY's instrument list" in info["f_and_o_membership"]
    # with a lot-size history, F&O membership is point in time too: b had no contract around the start
    hist = {(a, "2023-01"): 250, (c, "2023-02"): 100}
    eng.store = SimpleNamespace(lot_size_history=lambda: hist)
    syms, info = point_in_time_universe(cfg, eng, start, n=3)
    assert syms == [a, c] and "lot-size history" in info["f_and_o_membership"]


def test_the_portfolio_tie_order_is_the_ranking_order(monkeypatch):
    """run_portfolio runs truly simultaneous events in the order the streams are given; the runner gives them in
    the universe's ranking order (variant_comparison.run_variant builds the streams from syms in order)."""
    from app.options import variant_comparison as vc
    seen = {}

    class Eng:
        exclusion_log = []

        def run_portfolio(self, st, keys, *a, **k):
            seen["keys"] = keys
            return []

    import app.options.portfolio as portfolio
    monkeypatch.setattr(portfolio, "PortfolioGate", lambda s, e: SimpleNamespace(summary=lambda: {}))
    vc.run_variant("A", settings(), Eng(), ["SBIN", "INFY", "TCS"], [])
    assert [s for s, _ in seen["keys"]] == ["SBIN", "INFY", "TCS"]


# ======================= 2. historical lot sizes =======================
@pytest.fixture
def fresh_world():
    return stock_world()


def test_historical_lot_size_is_the_lot_of_the_contracts_expiry_month(fresh_world):
    cfg, store, base, _ = fresh_world
    store.replace_lot_sizes([("RELIANCE", "2025-07", 250, "nse_lot_sizes", "t.csv"),
                             ("RELIANCE", "2025-08", 500, "nse_lot_sizes", "t.csv")], NOW)
    hist = OptionHistory(store, "sim")
    eng = OptionEngine(cfg, store, "sim", hist, base, intraday=OptionIntraday(hist), lot_basis="historical")
    eng.set_expiry_floor(BT_FIRST)
    exps = [e for e, k in eng.expiries("RELIANCE") if k == "monthly"]
    jul = next(e for e in exps if e.strftime("%Y-%m") == "2025-07")
    sep = next(e for e in exps if e.strftime("%Y-%m") == "2025-09")
    assert eng.lot_size_on("RELIANCE", jul) == 250 and eng.lot_size_on("RELIANCE", sep) is None
    sk = Counter()
    trades = eng.run_stream(variant(cfg), "RELIANCE", dev_sessions(base), "baseline:PE", sk, exit_check="intraday")
    assert trades and all(t.lot_size == {"2025-07": 250, "2025-08": 500}[t.expiry[:7]] for t in trades)
    assert all(t.lot_size_basis == "historical" for t in trades)
    assert sk["NO_SIGNAL:LOT_SIZE_UNKNOWN"] >= 1                     # September (and later) have no lot: no entry
    cov = eng.lot_size_coverage(["RELIANCE"], dev_sessions(base))
    assert "2025-09" in cov["months_without_lot_size"]["RELIANCE"] and "2025-07" not in cov["months_without_lot_size"]["RELIANCE"]


def test_current_lot_basis_is_labelled_not_historical(fresh_world):
    cfg, store, base, _ = fresh_world
    hist = OptionHistory(store, "sim")
    eng = OptionEngine(cfg, store, "sim", hist, base, lot_basis="current")
    assert "CURRENT LOT SIZES" in eng.lot_size_coverage(["RELIANCE"], dev_sessions(base))["label"]
    assert engine_for(cfg, store, base, hist).lot_basis == "given"


def test_inbox_imports_nse_market_lots_and_rejects_conflicts(tmp_path):
    from app.inbox import Rejected, detect, lot_size_rows, month_of_column
    assert month_of_column("JAN-24") == "2024-01" and month_of_column("Dec-2023") == "2023-12"
    assert month_of_column("SYMBOL") is None
    wide = "UNDERLYING,SYMBOL,JAN-24,FEB-24\nReliance Industries,RELIANCE,250,250\nInfosys,INFY,400,\n"
    assert detect(wide.splitlines()[0].split(",")) == "lot_sizes"
    rows = lot_size_rows(wide, "fo_mktlots.csv")
    assert ("RELIANCE", "2024-02", 250, "nse_lot_sizes", "fo_mktlots.csv") in rows
    assert not any(r[0] == "INFY" and r[1] == "2024-02" for r in rows)          # blank cell: no contract
    long_ = "symbol,expiry_month,lot_size\nSBIN,2023-04,1500\nSBIN,2023-04-27,1500\n"
    assert lot_size_rows(long_, "x.csv") == [("SBIN", "2023-04", 1500, "nse_lot_sizes", "x.csv")]
    with pytest.raises(Rejected):
        lot_size_rows("symbol,expiry_month,lot_size\nSBIN,2023-04,1500\nSBIN,2023-04,750\n", "x.csv")
    with pytest.raises(Rejected):
        lot_size_rows("symbol,expiry_month,lot_size\nSBIN,2023-04,12.5\n", "x.csv")
    store = Store(":memory:")
    store.replace_lot_sizes(rows, NOW)
    assert store.lot_size_history()[("RELIANCE", "2024-01")] == 250


# ======================= 3. statutory charges by date =======================
def test_option_stt_and_exchange_charges_follow_the_dated_schedule():
    cm = CostModel(real_costs())
    v = Decimal("100000")
    stt = lambda d: cm.options(1, 0, v, buy_on=d, sell_on=d).stt
    assert stt(date(2023, 3, 31)) == money(v * Decimal("0.0005"))            # 0.05% before 1 Apr 2023
    assert stt(date(2023, 4, 1)) == money(v * Decimal("0.000625"))           # 0.0625% from 1 Apr 2023
    assert stt(date(2024, 9, 30)) == money(v * Decimal("0.000625"))
    assert stt(date(2024, 10, 1)) == money(v * Decimal("0.001"))             # 0.10% from 1 Oct 2024
    assert cm.options(1, 0, v).stt == money(v * Decimal("0.0015"))           # no date: today's rate (0.15%)
    # each side at its own day: bought before 1 Oct 2024, sold after
    b = cm.options(1, v, v, buy_on=date(2024, 9, 2), sell_on=date(2024, 10, 3))
    assert b.exchange_txn == money(v * Decimal("0.0005")) + money(v * Decimal("0.0003503"))
    assert b.stamp_duty == money(v * Decimal("0.00003"))
    # brokerage is the plan's on every date
    assert cm.options(2, v, v, buy_on=date(2023, 5, 2), sell_on=date(2023, 5, 2)).brokerage == \
        cm.options(2, v, v).brokerage
    assert "current plan" in cm.info()["option_brokerage"]


def test_a_date_before_a_charges_first_rate_is_unknown_never_guessed():
    cm = CostModel(real_costs())
    assert cm.options_missing_on(date(2020, 6, 30)) == ["stamp_duty_buy_pct"]   # no uniform stamp duty yet
    assert cm.options_missing_on(date(2020, 7, 1)) == []
    with pytest.raises(MissingCostRates):
        cm.options(1, 100, 100, buy_on=date(2020, 6, 30), sell_on=date(2020, 7, 1))


def test_the_newest_scheduled_rate_must_equal_the_current_rate():
    raw = real_costs().model_dump(by_alias=True)
    raw["options_schedule"]["stt_sell_premium_pct"][-1]["value"] = 0.2
    with pytest.raises(ValueError):
        Costs.model_validate(raw)


def test_a_backtest_prices_each_legs_sale_at_the_stt_of_its_own_day(fresh_world):
    cfg, store, base, _ = fresh_world
    eng = engine_for(cfg, store, base, OptionHistory(store, "sim"))
    eng.set_expiry_floor(BT_FIRST)
    eng.costs = cm = CostModel(real_costs())
    eng.dated_costs = True                       # the sim source is undated by default
    t = eng.run_stream(variant(cfg), "RELIANCE", dev_sessions(base), "baseline:PE", Counter(), exit_check="intraday")[0]
    entry, exit_ = (datetime.fromisoformat(x).astimezone(IST).date() for x in (t.entry_time, t.exit_time))
    want = Decimal(0)
    for leg in t.legs:
        q = Decimal(leg["lots"] * leg["lot_size"])
        sold_at, sold_on = ((leg["entry_price"], entry) if leg["action"] == "SELL" else (leg["exit_price"], exit_))
        want += money(money(Decimal(str(sold_at)) * q) * cm.option_rate("stt_sell_premium_pct", sold_on))
    assert Decimal(str(t.costs["stt"])) == want
    # 2025 rates (STT 0.10%) are lower than today's 0.15%: the undated run costs more
    eng2 = engine_for(cfg, store, base, OptionHistory(store, "sim"))
    eng2.set_expiry_floor(BT_FIRST)
    eng2.costs = CostModel(real_costs())          # same rates file, undated: today's 0.15% on every date
    same = [x for x in eng2.run_stream(variant(cfg), "RELIANCE", dev_sessions(base), "baseline:PE", Counter(),
                                       exit_check="intraday") if (x.entry_time, x.expiry) == (t.entry_time, t.expiry)]
    assert same and same[0].costs["stt"] > t.costs["stt"]


def test_no_entry_on_a_day_without_a_known_rate(fresh_world, monkeypatch):
    cfg, store, base, _ = fresh_world
    eng = engine_for(cfg, store, base, OptionHistory(store, "sim"))
    eng.set_expiry_floor(BT_FIRST)
    eng.dated_costs = True
    cut = date(2025, 7, 15)
    monkeypatch.setattr(eng.costs, "options_missing_on", lambda d: ["stamp_duty_buy_pct"] if d < cut else [])
    sk = Counter()
    trades = eng.run_stream(variant(cfg), "RELIANCE", dev_sessions(base), "baseline:PE", sk, exit_check="intraday")
    assert sk["NO_SIGNAL:COSTS_UNKNOWN_FOR_DATE"] >= 1 and min(eng.costs_unknown_days) >= DEV[0]
    assert all(datetime.fromisoformat(t.signal_time).astimezone(IST).date() >= cut for t in trades)


# ======================= 4. exclusion audit / 6. timing of the release =======================
def drop_session(store, trade, d, legs="all", only=None):
    for leg in trade.legs if legs == "all" else [trade.legs[legs]]:
        lo, hi = (at(d, *only), at(d, *only)) if only else (at(d, 9, 15), at(d, 15, 25))
        store._db.execute("DELETE FROM option_bars WHERE underlying=? AND expiry=? AND strike=? AND right=? AND interval=?"
                          " AND source='sim' AND start_utc>=? AND start_utc<=?",
                          (trade.symbol, leg["expiry"], float(leg["strike"]), leg["right"], INTRADAY,
                           lo.isoformat(), hi.isoformat()))
    store._db.commit()


def held_trade(cfg, store, base):
    eng = engine_for(cfg, store, base, OptionHistory(store, "sim"))
    eng.set_expiry_floor(BT_FIRST)
    trades = eng.run_stream(variant(cfg), "RELIANCE", dev_sessions(base), "baseline:PE", Counter(), exit_check="intraday")
    for t in trades:
        a, b = (datetime.fromisoformat(x).astimezone(IST).date() for x in (t.entry_time, t.exit_time))
        mid = [d for d in base.session_dates() if a < d < b]
        if mid:
            return t, a, mid[0]
    pytest.skip("no trade held over a full session in the scene")


@pytest.mark.parametrize("how", ["no common bar", "one leg missing a bar"])
def test_every_excluded_campaign_is_listed_with_its_reason(fresh_world, how):
    cfg, store, base, _ = fresh_world
    t, entry_day, day = held_trade(cfg, store, base)
    if how == "no common bar":
        drop_session(store, t, day)
    else:
        drop_session(store, t, day, legs=1, only=(12, 0))
    eng = engine_for(cfg, store, base, OptionHistory(store, "sim"))
    eng.set_expiry_floor(BT_FIRST)
    sk = Counter()
    trades = eng.run_stream(variant(cfg), "RELIANCE", dev_sessions(base), "baseline:PE", sk, exit_check="intraday")
    assert t.campaign_id not in {x.campaign_id for x in trades} and sk["DATA_INCOMPLETE_CAMPAIGNS"] >= 1
    row = next(x for x in eng.exclusion_log if x["kind"] == "campaign_excluded" and x["campaign_id"] == t.campaign_id)
    assert row["symbol"] == "RELIANCE" and row["variant"] == "baseline:PE" and row["expiry"] == t.expiry
    assert row["entry_date"] == entry_day.isoformat() and row["session"] == day.isoformat()
    if how == "no common bar":
        assert row["reason"] == "NO_SYNCHRONIZED_BAR_IN_SESSION"
        assert [x["bars_in_session"] for x in row["legs"]] == [0, 0]
    else:
        assert row["reason"] == "MISSING_LEG_BAR" and row["bar_start_ist"].endswith("12:00")
        assert [x["has_bar"] for x in row["legs"]] == [True, False]       # which leg had no bar


def test_a_session_without_a_common_bar_releases_the_position_only_at_the_close(fresh_world):
    """The open position stays in the portfolio book through the session; it leaves at the close, when the
    missing common bar is known - never at 09:15 (audit item 6)."""
    cfg, store, base, _ = fresh_world
    t, _, day = held_trade(cfg, store, base)
    drop_session(store, t, day)
    eng = engine_for(cfg, store, base, OptionHistory(store, "sim"))
    eng.set_expiry_floor(BT_FIRST)
    eng._book = {}
    key = ("RELIANCE", "baseline:PE")
    g = eng.iter_stream(variant(cfg), "RELIANCE", dev_sessions(base), "baseline:PE", Counter(), exit_check="intraday",
                        key=key)
    steps = []
    try:
        while True:
            moment, phase = next(g)
            steps.append((moment, phase, [s.signal_id for s, _ in eng._book.get(key, [])]))
    except StopIteration:
        pass
    today = [(m, p, held) for m, p, held in steps if m.astimezone(IST).date() == day]
    close = session_end(day)
    # the position's own step is the decision at the close, with the position still in the book
    assert any(m == close and p == DECIDE and t.signal_id in held for m, p, held in today)
    assert all(t.signal_id in held for m, p, held in today if m < close)


def test_an_entry_without_a_common_bar_keeps_its_reservation_to_the_close(fresh_world):
    cfg, store, base, _ = fresh_world
    t, entry_day, _ = held_trade(cfg, store, base)
    drop_session(store, t, entry_day)                     # its entry session: no bar in which both legs traded
    eng = engine_for(cfg, store, base, OptionHistory(store, "sim"))
    eng.set_expiry_floor(BT_FIRST)
    sk, rec = Counter(), []
    eng.run_stream(variant(cfg), "RELIANCE", dev_sessions(base), "baseline:PE", sk, exit_check="intraday", record=rec)
    assert sk["NO_SYNCHRONIZED_BAR_AT_ENTRY"] >= 1
    row = next(x for x in eng.exclusion_log if x["kind"] == "entry_not_made" and x["entry_date"] == entry_day.isoformat())
    assert row["reason"] == "NO_SYNCHRONIZED_BAR_AT_ENTRY" and row["expiry"] == t.expiry
    # the generator of that entry announces its end at the session's close
    sig = next(sg for _, sg in rec if sg.legs[0].expiry.isoformat() == t.expiry)
    gen = eng._sync_entry(sig, "RELIANCE", entry_day, 0, "baseline:PE", Counter(), None)
    assert next(gen) == (session_end(entry_day), DECIDE)


# ======================= 5. read bound =======================
def test_the_store_cannot_read_a_row_after_its_read_bound():
    store = Store(":memory:")
    days = [date(2024, 12, 30), date(2024, 12, 31), date(2025, 1, 1), date(2025, 1, 2)]
    store.save_history_bars("bars_1d", [Bar("RELIANCE", daily_start(d), 1, 2, 0.5, 1.5, 10) for d in days], "breeze")
    exp = date(2025, 1, 30)
    rows = [(daily_start(d).isoformat(), 1, 1, 1, 1, 5.0, 9.0) for d in days]
    five = [(at(d, 15, 25).isoformat(), 1, 1, 1, 1, 5.0, 9.0) for d in days]
    store.save_option_bars("breeze", "RELIANCE", exp, 1000, "PE", "1day", rows, NOW)
    store.save_option_bars("breeze", "RELIANCE", exp, 1000, "PE", INTRADAY, five, NOW)
    store.replace_fii_dii([(d.isoformat(), 1.0, 2.0) for d in days])
    store.replace_price_corrections("RELIANCE", [(d.isoformat(), 1.0, "x") for d in days], "r", NOW)
    store.set_read_until(date(2024, 12, 31))
    last = lambda xs: max(xs)
    assert last(b.start.astimezone(IST).date() for b in store.history_bars("bars_1d", "RELIANCE", "breeze")) == days[1]
    for interval in ("1day", INTRADAY):
        got = store.option_contract_bars("breeze", "RELIANCE", exp, 1000, "PE", interval)
        assert last(r[0].astimezone(IST).date() for r in got) == days[1]
        got = store.option_bars("breeze", "RELIANCE", interval)[(exp, 1000.0, "PE")]
        assert len(got) == 2
    assert last(r["date"] for r in store.fii_dii_all()) == days[1]
    assert store.fii_dii_before(date(2025, 2, 1), 10)[0]["date"] == days[1]
    assert max(store.price_corrections("RELIANCE")) == days[1]
    store.set_read_until(None)
    assert len(store.history_bars("bars_1d", "RELIANCE", "breeze")) == 4


def test_the_bound_also_cuts_freshly_fetched_rows():
    store = Store(":memory:", read_until=date(2024, 12, 31))
    rows = [(at(d, 9, 15), 1, 1, 1, 1, 7.0, 3.0) for d in (date(2024, 12, 31), date(2025, 1, 1))]
    by = OptionIntraday(OptionHistory(store, "breeze"))._by_day(rows)
    assert list(by) == [date(2024, 12, 31)]


def test_a_bounded_engine_has_no_session_after_the_bound(fresh_world):
    cfg, store, base, _ = fresh_world
    store.set_read_until(date(2025, 8, 29))
    try:
        from app.backtest import Engine
        from app.calendar import MarketCalendar
        from tests.test_phase3 import FixedRegime
        b = Engine(cfg, store, "sim", MarketCalendar(), regime=FixedRegime("RANGE"))
        assert b.session_dates()[-1] <= date(2025, 8, 29)
    finally:
        store.set_read_until(None)


# ======================= 7. volume through synchronisation =======================
def test_volume_is_kept_through_synchronisation_and_flagged():
    d = date(2025, 7, 10)
    a = [IntradayBar(at(d, 9, 15), 5, 5, 5, 5, 100.0), IntradayBar(at(d, 9, 20), 5, 5, 5, 5, 0.0)]
    b = [IntradayBar(at(d, 9, 15), 1, 1, 1, 1, None), IntradayBar(at(d, 9, 20), 1, 1, 1, 1, 30.0)]
    sync = synchronized_bars([a, b])
    assert [[x.volume for x in bars] for _, bars in sync] == [[100.0, None], [0.0, 30.0]]
    assert [[volume_flag(x) for x in bars] for _, bars in sync] == [[None, "absent"], ["zero", None]]


def test_stored_5_minute_volume_reaches_the_trade_and_zero_volume_is_flagged(fresh_world):
    cfg, store, base, _ = fresh_world
    eng = engine_for(cfg, store, base, OptionHistory(store, "sim"))
    eng.set_expiry_floor(BT_FIRST)
    t = eng.run_stream(variant(cfg), "RELIANCE", dev_sessions(base), "baseline:PE", Counter(), exit_check="intraday")[0]
    assert t.entry_volume_flags == [None, None] and len(t.exit_volume_flags) == 2       # stored volume 100: traded
    entry = datetime.fromisoformat(t.entry_time)
    leg = t.legs[1]
    store._db.execute("UPDATE option_bars SET volume=0 WHERE underlying='RELIANCE' AND expiry=? AND strike=? AND right=?"
                      " AND interval=? AND start_utc=?", (leg["expiry"], float(leg["strike"]), leg["right"], INTRADAY,
                                                          entry.astimezone(UTC).isoformat()))
    store._db.commit()
    eng = engine_for(cfg, store, base, OptionHistory(store, "sim"))
    eng.set_expiry_floor(BT_FIRST)
    t2 = eng.run_stream(variant(cfg), "RELIANCE", dev_sessions(base), "baseline:PE", Counter(), exit_check="intraday")[0]
    assert t2.entry_time == t.entry_time and t2.entry_volume_flags == [None, "zero"]     # flagged, not changed
    assert t2.net_pnl == t.net_pnl
    assert volume_flag_summary([t2])["entry_bar_zero_volume"] == 1
