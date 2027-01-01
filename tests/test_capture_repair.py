"""Repair rules in research/check_capture.py: a rebuilt minute only ever adds volume, the old row is
backed up first, and repairing twice changes nothing."""
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "research"))
import btcdb  # noqa: E402
import check_capture as cc  # noqa: E402


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setattr(cc, "AUTO_REPAIR_BACKUP", tmp_path / "backup.csv")
    c = btcdb.connect(str(tmp_path / "t.db"))
    c.execute("INSERT INTO flow_1m VALUES (60000,'perp','OKX',100000,50000,50000,10,47000.0)")
    c.commit()
    yield c
    c.close()


def row(con, m):
    return con.execute("SELECT buy_usd, sell_usd, net_usd, trades, close FROM flow_1m WHERE minute_ms=? AND exchange='OKX'", (m,)).fetchone()


def test_a_short_minute_is_replaced_and_keeps_its_close(con):
    assert cc.apply_rebuilt(con, "perp", "OKX", {60000: [300000, 100000, 40, 47100.0]}) == (1, 0)
    assert row(con, 60000) == (300000, 100000, 200000, 40, 47000.0)


def test_a_missing_minute_is_added_with_the_last_trade_price(con):
    assert cc.apply_rebuilt(con, "perp", "OKX", {120000: [5000, 7000, 3, 47200.0]}) == (0, 1)
    assert row(con, 120000) == (5000, 7000, -2000, 3, 47200.0)


def test_a_rebuild_with_less_volume_never_lowers_a_minute(con):
    assert cc.apply_rebuilt(con, "perp", "OKX", {60000: [90000, 50000, 9, 47000.0]}) == (0, 0)
    assert row(con, 60000) == (100000, 50000, 50000, 10, 47000.0)
    assert not cc.AUTO_REPAIR_BACKUP.exists()


def test_repairing_twice_changes_nothing_the_second_time(con):
    cc.apply_rebuilt(con, "perp", "OKX", {60000: [300000, 100000, 40, None]})
    assert cc.apply_rebuilt(con, "perp", "OKX", {60000: [300000, 100000, 40, None]}) == (0, 0)
    assert row(con, 60000) == (300000, 100000, 200000, 40, 47000.0)


def test_the_original_row_is_backed_up_first(con):
    cc.apply_rebuilt(con, "perp", "OKX", {60000: [300000, 100000, 40, None], 120000: [5000, 7000, 3, 1.0]})
    lines = cc.AUTO_REPAIR_BACKUP.read_text().splitlines()
    assert lines[0].startswith("minute_ms,market,exchange")
    assert lines[1] == "60000,perp,OKX,100000.0,50000.0,50000.0,10,47000.0"
    assert lines[2] == "120000,perp,OKX,,,,,"                      # was missing


def test_compare_lists_missing_and_short_minutes_for_repair(con):
    candles = lambda t0, t1: {60000: (150000.0, None, 1.0), 120000: (8000.0, None, 1.0), 180000: (500.0, None, 1.0)}
    r = cc.compare(con, "perp", "OKX", candles, 0, 240000)
    assert r["repair"] == [120000]                 # 60000 matches; 180000 is too small to bother
    candles2 = lambda t0, t1: {60000: (160000.0, None, 1.0)}
    assert cc.compare(con, "perp", "OKX", candles2, 0, 240000)["repair"] == [60000]


def test_a_window_with_none_of_our_minutes_is_still_repaired(con):
    # an outage: the exchange has volume for minutes we have no rows for at all
    candles = lambda t0, t1: {600000: (90000.0, None, 1.0), 660000: (70000.0, None, 1.0)}
    r = cc.compare(con, "perp", "OKX", candles, 600000, 720000)
    assert "error" not in r
    assert r["pct"] == 0 and r["repair"] == [600000, 660000] and r["missing"] == [600000, 660000]


def test_the_service_resumes_from_its_checkpoint_in_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(cc, "STATE", tmp_path / "state.json")
    now_ms = 1_000 * 60 * cc.MIN                    # an arbitrary whole minute
    monkeypatch.setattr(cc.time, "time", lambda: now_ms / 1000)
    t1 = now_ms - 20 * cc.MIN
    cc.save_checkpoint(t1 - 400 * cc.MIN)           # last checked 400 minutes before this run's end
    windows = []
    monkeypatch.setattr(cc, "check_once", lambda a, b: windows.append((a, b)))
    monkeypatch.setattr(cc.time, "sleep", lambda s: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        cc.run_every(60)
    assert windows[0][0] == t1 - 400 * cc.MIN and windows[-1][1] == t1
    assert all(b - a <= cc.CHUNK_MINUTES * cc.MIN for a, b in windows) and len(windows) == 3
    assert all(windows[i][1] == windows[i + 1][0] for i in range(len(windows) - 1))   # no gaps, no overlaps
    assert cc.load_checkpoint() == t1


def test_gate_pages_through_a_second_with_more_than_1000_trades(monkeypatch):
    a = 1_798_653_060_000
    trades = [{"id": i, "create_time_ms": f"{a / 1000 + 5 + i / 10_000:.3f}", "size": 1 if i % 2 else -1, "price": "50000"}
              for i in range(2500)]                         # all inside one second

    def fake_get(url):
        q = dict(x.split("=") for x in url.split("?")[1].split("&"))
        if q["from"] == q["to"]:
            return []                                       # what Gate does
        o = int(q.get("offset", 0))
        return trades[::-1][o:o + int(q["limit"])]

    monkeypatch.setattr(cc.trade_repair, "get", fake_get)
    monkeypatch.setattr(cc.trade_repair.time, "sleep", lambda s: None)
    out = cc.trade_repair.gate(a, a + 60_000)
    assert len(out) == 2500
    assert sum(t[1] for t in out.values()) == 1250          # half of them buys
