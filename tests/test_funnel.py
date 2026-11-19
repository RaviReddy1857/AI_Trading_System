import json
import sqlite3
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.alerts import SCHEMA as ALERT_SCHEMA
from app.funnel import main, parse_date, report_path
from app.journal import SCHEMA


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "funnel.db"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA + ALERT_SCHEMA)
    return path


def signal(db, key, status="APPROVED", stored="2026-11-18T18:30:00+00:00", facts=None, codes=(), sid="orb_v2"):
    db.execute("INSERT INTO signals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (key, "2026-11-17T10:00:00+00:00", sid, "v1", "TEST", "INTRADAY_STOCKS", "CASH_INDEX",
                status, "2026-11-20T10:00:00+00:00", 1, "{}",
                json.dumps({"facts": facts or {}, "reason_codes": codes}), "{}", stored))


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
    result = report_path(database, date(2026, 11, 19), ["empty"])
    r = strategy(result)
    assert r["evidence"]["stored_setups"]["count"] == 4
    assert r["stages"]["risk_approved"]["count"] == 3
    assert r["stages"]["risk_approved"]["block_reason_counts"] == {"STALE": 1, "EVENT_COVERAGE_UNKNOWN": 1}
    assert result["signals_with_unrecorded_day"] == 1
    assert strategy(result, "historical_strategy")["evidence"]["stored_setups"]["count"] == 1
    assert strategy(result, "empty")["evidence"]["stored_setups"]["count"] == 0
    for key in ("symbols_scheduled", "usable_data", "setups_found", "alert_limit_drops", "paper_fills_possible"):
        assert r["stages"][key]["count"] is None
        assert r["stages"][key]["status"] == "NOT RECORDED"
        assert r["stages"][key]["logging_needed"]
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
    r = strategy(report_path(empty, date(2026, 11, 19), ["orb_v2"]))
    assert r["stages"]["risk_approved"]["count"] is None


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
    with TestClient(app, base_url="http://127.0.0.1:8019") as client:
        response = client.get("/api/funnel?date=2026-11-19")
        assert response.status_code == 200
        assert response.json()["date"] == "2026-11-19"
        assert strategy(response.json())["stages"]["usable_data"]["status"] == "NOT RECORDED"
        assert client.get("/api/funnel?date=20261119").status_code == 422
        assert client.get("/api/funnel").status_code == 422
        page = client.get("/data-status").text
        assert "Daily opportunity funnel" in page and "/api/funnel?date=" in page


def test_research_snapshot_reasons_stay_separate(tmp_path):
    from app.store import Store
    path = tmp_path / "shortlist.db"
    store = Store(path)
    from datetime import datetime, timezone
    store.save_shortlist(date(2026, 11, 19), [
        {"stock": "TEST", "status": "EXCLUDED", "reasons": ["NO_CHAIN: unavailable", "EVENT_COVERAGE_UNKNOWN: missing"]}
    ], datetime(2026, 11, 19, 12, tzinfo=timezone.utc))
    store.close()
    r = strategy(report_path(path, date(2026, 11, 19), ["stock_option_selling"]), "stock_option_selling")
    assert r["evidence"]["shortlist_snapshot"]["reason_counts"] == {"NO_CHAIN": 1, "EVENT_COVERAGE_UNKNOWN": 1}
    assert r["stages"]["usable_data"]["count"] is None
