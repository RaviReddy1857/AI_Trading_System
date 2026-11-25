import json
import sqlite3
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.alerts import SCHEMA as ALERT_SCHEMA
from app.funnel import main, parse_date, report_path
from app.journal import SCHEMA

pytestmark = pytest.mark.usefixtures("fixed_clock")


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "funnel.db"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA + ALERT_SCHEMA)
    return path


def signal(db, key, status="APPROVED", stored="2026-11-18T18:30:00+00:00", facts=None, codes=(), sid="orb_v2",
           created="2026-11-19T05:00:00+00:00", card=None):
    db.execute("INSERT INTO signals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (key, created, sid, "v1", "TEST", "INTRADAY_STOCKS", "CASH_INDEX",
                status, "2026-11-20T10:00:00+00:00", 1, "{}",
                json.dumps({"facts": facts or {}, "reason_codes": codes}), json.dumps(card or {}), stored))


def strategy(result, sid="orb_v2"):
    return next(r for r in result["strategies"] if r["strategy_id"] == sid)


def test_cohort_counts_boundaries_reasons_and_read_only(database):
    with sqlite3.connect(database) as db:
        signal(db, "before", stored="2026-11-18T18:29:59+00:00")
        signal(db, "start")
        signal(db, "end", stored="2026-11-19T18:29:59+00:00")
        signal(db, "after", stored="2026-11-19T18:30:00+00:00")
        signal(db, "explicit", stored="2026-11-20T00:00:00+00:00", facts={"decision_session": "2026-11-19"})
        signal(db, "blocked", "NO_TRADE", codes=["STALE", "EVENT_COVERAGE_UNKNOWN", "STALE"])
        signal(db, "unknown", stored="invalid")
        signal(db, "old", sid="historical_strategy")
    before = database.read_bytes()
    result = report_path(database, date(2026, 11, 19))
    r = strategy(result)
    assert r["evidence"]["stored_setups"]["count"] == 4
    assert r["stages"]["risk_approved"]["count"] == 3
    assert r["stages"]["risk_approved"]["block_reason_counts"] == {"STALE": 1, "EVENT_COVERAGE_UNKNOWN": 1}
    assert result["signals_with_unrecorded_day"] == 1
    assert strategy(result, "historical_strategy")["evidence"]["stored_setups"]["count"] == 1
    assert "empty" not in {r["strategy_id"] for r in result["strategies"]}
    for key in ("symbols_scheduled", "usable_data", "setups_found"):
        assert r["stages"][key]["count"] is None
        assert r["stages"][key]["status"] == "NOT RECORDED"
        assert r["stages"][key]["logging_needed"]
    for key in ("alert_limit_drops", "paper_fills_possible"):
        assert r["stages"][key]["status"] == "PARTIAL"
        assert r["stages"][key]["count"] is None
    assert database.read_bytes() == before


def test_delivery_is_not_enqueue_and_paper_is_not_eligibility(database):
    with sqlite3.connect(database) as db:
        for i, state in enumerate(["SENT", "OFF", "UNCERTAIN", "PENDING", "NOT_DELIVERED", "SENDING"]):
            signal(db, str(i))
            db.execute("INSERT INTO alert_log VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("signal:" + str(i), "telegram", "SIGNAL", "fixture", "2026-11-19", "2026-11-20",
                        1, None, None, None, None, state))
        signal(db, "no_alert")
        for key, state, entry in [("0", "CLOSED", "2026-11-20T05:00:00+00:00"), ("1", "PENDING", None),
                                  ("2", "NOT_OPENED", None)]:
            db.execute("INSERT INTO paper_trades (signal_id,trade_type,pool,symbol,direction,quantity,status,entry_utc) "
                       "VALUES (?,?,?,?,?,?,?,?)", (key, "INTRADAY_STOCKS", "CASH_INDEX", "TEST", "LONG", 1, state, entry))
    r = strategy(report_path(database, date(2026, 11, 19)))
    assert r["stages"]["alerts_delivered"]["count"] == 1
    assert r["stages"]["alerts_delivered"]["signals_without_alert_row"] == 1
    assert r["stages"]["alert_limit_drops"]["count"] is None
    assert r["evidence"]["paper"]["count"] == 1
    assert r["evidence"]["paper"]["status_counts"] == {"CLOSED": 1, "PENDING": 1, "NOT_OPENED": 1}


def test_no_limit_missing_schema_and_cli(database, tmp_path, capsys):
    with sqlite3.connect(database) as db:
        for i in range(601):
            signal(db, str(i))
    assert main(["--date", "2026-11-19", "--db", str(database)]) == 0
    assert strategy(json.loads(capsys.readouterr().out))["evidence"]["stored_setups"]["count"] == 601
    absent = tmp_path / "absent.db"
    with pytest.raises(sqlite3.OperationalError):
        report_path(absent, date(2026, 11, 19))
    assert not absent.exists()
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    r = report_path(empty, date(2026, 11, 19))
    assert r["no_data"] and r["strategies"] == [] and "signals" in r["missing_tables"]


@pytest.mark.parametrize("bad", ["20261119", "2026-2-01", "2026-02-30", "no", "2026-11-19T00:00:00"])
def test_invalid_dates(bad):
    with pytest.raises(ValueError):
        parse_date(bad)


def test_api_and_sim_page(tmp_path, fixed_clock):
    from app.main import create_app
    from tests.test_step1 import FakeFeed, sim_settings
    settings = sim_settings()
    settings.history.sim_seed_on_start = False
    settings.server.port = 8019
    app = create_app(settings, feed=FakeFeed(), db_path=str(tmp_path / "api.db"), background=False)
    with sqlite3.connect(tmp_path / "api.db") as db:
        signal(db, "api", codes=())
    with TestClient(app, base_url="http://127.0.0.1:8019") as client:
        response = client.get("/api/funnel?date=2026-11-19")
        assert response.status_code == 200
        assert response.json()["date"] == "2026-11-19"
        assert strategy(response.json())["stages"]["usable_data"]["status"] == "NOT RECORDED"
        assert strategy(response.json())["stages"]["risk_approved"]["count"] == 1
        assert client.get("/api/funnel?date=20261119").status_code == 422
        assert client.get("/api/funnel").status_code == 422
        page = client.get("/data-status").text
        assert "Daily opportunity funnel" in page and "/api/funnel?date=" in page
        assert "\nloadFunnel();" not in page
        # A funnel request must complete even while the live writer's lock is held.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=1) as executor:
            with app.state.store._lock:
                pending = executor.submit(client.get, "/api/funnel?date=2026-11-19")
                unlocked_response = pending.result(timeout=5)
            assert unlocked_response.status_code == 200


def test_research_snapshot_reasons_stay_separate(tmp_path):
    from app.store import Store
    path = tmp_path / "shortlist.db"
    store = Store(path)
    from datetime import datetime, timezone
    store.save_shortlist(date(2026, 11, 19), [
        {"stock": "TEST", "status": "EXCLUDED", "reasons": ["NO_CHAIN: unavailable", "EVENT_COVERAGE_UNKNOWN: missing"]}
    ], datetime(2026, 11, 19, 12, tzinfo=timezone.utc))
    store.close()
    r = strategy(report_path(path, date(2026, 11, 19)), "stock_option_selling")
    assert r["evidence"]["shortlist_snapshot"]["reason_counts"] == {"NO_CHAIN": 1, "EVENT_COVERAGE_UNKNOWN": 1}
    assert r["stages"]["usable_data"]["count"] is None
    assert r["stages"]["alert_limit_drops"]["status"] == "NOT RECORDED"


def test_partial_suppression_and_paper_split(database):
    with sqlite3.connect(database) as db:
        signal(db, "approved", card={"alert": {"allowed": False, "why": "switch off"}})
        signal(db, "status_off", card={"alert": {"allowed": False, "why": "strategy status off"}})
        signal(db, "blocked", "NO_TRADE", codes=["SAME_SYMBOL_ALREADY_APPROVED"],
               card={"alert": {"allowed": False, "why": "switch on and the strategy's status allows alerts"}})
        signal(db, "expired", card={"alert": {"allowed": True, "why": "enabled"}})
        db.execute("INSERT INTO alert_log VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   ("signal:expired", "telegram", "SIGNAL", "fixture", "2026-11-19", "2026-11-20",
                    0, None, None, None, "expired before delivery", "NOT_DELIVERED"))
        for key, status, entry, reason in [("approved", "OPEN", "2026-11-19T06:00:00+00:00", None),
                                            ("blocked", "CLOSED", "2026-11-19T06:00:00+00:00", "TARGET"),
                                            ("expired", "NOT_FILLED", None, "no LIVE quote")]:
            db.execute("INSERT INTO paper_trades (signal_id,trade_type,pool,symbol,direction,quantity,status,entry_utc,exit_reason) "
                       "VALUES (?,?,?,?,?,?,?,?,?)", (key, "INTRADAY_STOCKS", "CASH_INDEX", "TEST", "LONG", 1, status, entry, reason))
    result = report_path(database, date(2026, 11, 19))
    r = strategy(result)
    partial = r["stages"]["alert_limit_drops"]
    assert partial["status"] == "PARTIAL" and partial["count"] is None
    assert partial["approved_card_suppression_reason_counts"] == {"switch off": 1, "strategy status off": 1}
    assert partial["queued_not_delivered_error_counts"] == {"expired before delivery": 1}
    split = r["stages"]["paper_fills_possible"]["recorded_outcomes_by_signal_status"]
    assert split["NO_TRADE"]["actual_entries"] == 1
    assert split["APPROVED"]["actual_entries"] == 1
    assert split["APPROVED"]["exit_reason_counts"] == {"no LIVE quote": 1}
    assert split["APPROVED"]["signals_without_paper_row"] == 1
    assert "NO_TRADE" in result["coverage"]


def test_calendar_empty_history_and_future(database):
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE holidays (date TEXT PRIMARY KEY, note TEXT)")
        db.executemany("INSERT INTO holidays VALUES (?,?)", [
            ("2026-01-01", "COVERAGE through 2026-12-31 verified fixture"), ("2026-11-19", "Fixture holiday")])
        signal(db, "past", created="2026-10-01T00:00:00+00:00", stored="2026-10-01T00:00:00+00:00", sid="retired")
    holiday = report_path(database, date(2026, 11, 19), today=date(2026, 11, 20))
    assert holiday["trading_day"] is False and holiday["calendar_coverage_verified"]
    assert holiday["strategies"] == [] and holiday["no_data"]
    assert "Fixture holiday" in holiday["message"]
    weekend = report_path(database, date(2026, 11, 21), today=date(2026, 11, 20))
    assert not weekend["trading_day"] and weekend["future_date"]
    assert "Future date" in weekend["message"] and "weekend" in weekend["message"]
    with sqlite3.connect(database) as db:
        db.execute("UPDATE holidays SET note='' WHERE date='2026-11-19'")
    assert "recorded holiday" in report_path(database, date(2026, 11, 19))["message"]


def test_malformed_json_and_shared_session_rule(database):
    from app.journal import decision_session
    with sqlite3.connect(database) as db:
        signal(db, "bad", "NO_TRADE")
        db.execute("UPDATE signals SET decision_json='broken' WHERE signal_id='bad'")
        signal(db, "facts")
        db.execute("UPDATE signals SET decision_json=?,card_json='broken' WHERE signal_id='facts'",
                   (json.dumps({"facts": ["wrong type"]}),))
        signal(db, "fallback", facts={"decision_session": "not-a-date"})
    result = report_path(database, date(2026, 11, 19))
    assert len(result["data_errors"]) == 3
    assert strategy(result)["evidence"]["stored_setups"]["count"] == 3
    assert strategy(result)["stages"]["risk_approved"]["block_reason_counts"] == {"REASON_NOT_RECORDED": 1}
    assert decision_session({"stored_utc": "2026-11-18T18:30:00+00:00", "decision": {"facts": {"decision_session": "not-a-date"}}}) == date(2026, 11, 19)


def test_history_is_not_deserialized_and_linked_lookups_use_keys(database, monkeypatch):
    from app import funnel
    with sqlite3.connect(database) as db:
        signal(db, "today")
        for i in range(2000):
            signal(db, f"old-{i}", created="2020-01-01T00:00:00+00:00", stored="2020-01-01T00:00:00+00:00",
                   facts={"padding": "x" * 3000})
        signal(db, "late-import", created="2020-01-01T00:00:00+00:00", stored="2020-01-01T00:00:00+00:00",
               facts={"decision_session": "2026-11-19"})
    decoded = []
    original = funnel.json.loads
    def loads(raw):
        decoded.append(len(raw))
        return original(raw)
    monkeypatch.setattr(funnel.json, "loads", loads)
    result = report_path(database, date(2026, 11, 19))
    assert result["query_window"]["candidate_signals"] == 1
    assert len(decoded) == 2 and max(decoded) < 100
    assert "indexed created_utc" in result["coverage"]
    with sqlite3.connect(database) as db:
        for sql in ["SELECT status FROM alert_log WHERE key=?", "SELECT status FROM paper_trades WHERE signal_id=?"]:
            plan = db.execute("EXPLAIN QUERY PLAN " + sql, ("today",)).fetchall()
            assert any("SEARCH" in row[3] and "INDEX" in row[3] for row in plan)


@pytest.mark.parametrize("session,holiday", [("2026-11-16", "2026-11-14"), ("2026-11-17", "2026-11-16")])
def test_friday_close_attributed_to_next_session_across_holiday(database, session, holiday):
    # Friday -> Monday with a weekend holiday; also Friday -> Tuesday with Monday closed.
    # Holidays here are synthetic fixtures, not claims about the exchange's actual calendar.
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE holidays (date TEXT PRIMARY KEY, note TEXT)")
        db.execute("INSERT INTO holidays VALUES (?,?)", (holiday, "Fixture holiday"))
        signal(db, "explicit", created="2026-11-13T10:05:00+00:00", stored="2026-11-18T04:00:00+00:00",
               facts={"decision_session": session})
        signal(db, "storage-fallback", created="2026-11-13T10:05:00+00:00", stored=session + "T04:00:00+00:00")
    result = report_path(database, date.fromisoformat(session))
    assert result["trading_day"]
    assert result["query_window"]["candidate_signals"] == 2
    assert strategy(result)["stages"]["risk_approved"]["count"] == 2
    assert not report_path(database, date.fromisoformat(holiday))["trading_day"]
    assert report_path(database, date(2026, 11, 13))["no_data"]


def test_created_window_boundaries_and_actual_query_uses_index(database):
    from app.funnel import report
    with sqlite3.connect(database) as db:
        for key, created in [("before", "2026-11-08T18:29:59+00:00"),
                             ("lower", "2026-11-08T18:30:00+00:00"),
                             ("last", "2026-11-20T18:29:59+00:00"),
                             ("upper", "2026-11-20T18:30:00+00:00")]:
            signal(db, key, created=created, facts={"decision_session": "2026-11-19"})
        queries = []
        db.set_trace_callback(queries.append)
        result = report(db, date(2026, 11, 19))
        db.set_trace_callback(None)
        query = next(q for q in queries if q.startswith("SELECT signal_id, strategy_id"))
        plan = db.execute("EXPLAIN QUERY PLAN " + query).fetchall()
    assert "stored_utc >=" not in query
    assert any("SEARCH signals USING INDEX signals_created" in row[3] for row in plan)
    assert result["query_window"] == {"from_utc": "2026-11-08T18:30:00+00:00",
                                      "until_utc_exclusive": "2026-11-20T18:30:00+00:00", "candidate_signals": 2}
    assert strategy(result)["stages"]["risk_approved"]["count"] == 2


def test_wal_snapshot_and_no_database_or_wal_writes(database):
    from pathlib import Path
    from app.funnel import report
    writer = sqlite3.connect(database)
    reader = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        signal(writer, "first")
        writer.commit()
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM signals").fetchone()
        signal(writer, "second")
        writer.commit()  # succeeds while reader holds its snapshot
        wal = Path(str(database) + "-wal")
        before = (database.read_bytes(), wal.read_bytes())
        assert strategy(report(reader, date(2026, 11, 19)))["evidence"]["stored_setups"]["count"] == 1
        assert strategy(report_path(database, date(2026, 11, 19)))["evidence"]["stored_setups"]["count"] == 2
        assert (database.read_bytes(), wal.read_bytes()) == before
    finally:
        reader.close()
        writer.close()
