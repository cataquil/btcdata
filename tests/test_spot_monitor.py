"""spot_monitor.py: taker side and size from each feed, fill grouping and the per-minute (CVD) totals."""
import asyncio

import pytest

import spot_monitor as sm
from conftest import load_fixture

MSG = load_fixture("trade_messages.json")


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    for name in ("_pending", "_perp_pending", "_minute", "_written", "_last_agg", "_gap_locks"):
        monkeypatch.setattr(sm, name, {})


@pytest.fixture
def fills(monkeypatch, recorder):
    monkeypatch.setattr(sm, "perp_fill", recorder)
    return recorder.calls


async def test_coinbase_reports_the_maker_side_so_it_is_flipped(fake_ws, monkeypatch, recorder):
    monkeypatch.setattr(sm, "spot_trade", recorder)
    fake_ws(sm, MSG["coinbase"])
    await sm.coinbase()
    assert recorder.calls == [   # last_match (a replay) and the subscription ack are skipped
        ("Coinbase", "t1", 1797379200250, True, 0.5, 50000.0),     # maker sold -> taker bought
        ("Coinbase", "t2", 1797379201000, False, 0.1, 49990.0),
    ]


async def test_okx_perp_contracts_are_hundredths_of_a_btc(fake_ws, fills):
    fake_ws(sm, MSG["okx"])
    await sm.okx_perp()
    assert fills == [("OKX", 1797379200000, True, 2.0, 50000.0),
                     ("OKX", 1797379200100, False, pytest.approx(0.15), 49999.9)]


async def test_gate_perp_size_sign_is_the_taker_side(fake_ws, fills):
    fake_ws(sm, MSG["gate"])
    await sm.gate_perp()
    assert fills == [("Gate", 1797379200500, False, pytest.approx(3.0), 50000.0),
                     ("Gate", 1797379200600, True, pytest.approx(0.15), 50001.0)]


async def test_bitget_perp_skips_the_snapshot_of_past_trades(fake_ws, fills):
    fake_ws(sm, MSG["bitget"])
    await sm.bitget_perp()
    assert fills == [("Bitget", 1797379200000, False, 0.3, 50000.0)]


def test_perp_fills_of_one_taker_order_are_grouped():
    sm.perp_fill("Bybit", 1797379200000, False, 1.0, 50000.0)
    sm.perp_fill("Bybit", 1797379200000, False, 0.5, 49990.0)    # same exchange, time and side
    sm.perp_fill("Bybit", 1797379200000, True, 0.2, 50000.0)     # other side: another order
    order = sm._perp_pending[("Bybit", 1797379200000, False)]
    assert order[1:] == [1.5, 50000.0 + 0.5 * 49990.0, 2]
    assert len(sm._perp_pending) == 2


def test_minute_totals_split_buys_and_sells_and_keep_the_last_price():
    sm.count("perp", "OKX", 1797379200000, True, 100.0, 50000.0)
    sm.count("perp", "OKX", 1797379259999, False, 40.0, 50010.0)   # same minute
    sm.count("perp", "OKX", 1797379260000, False, 5.0, 50020.0)    # next minute
    assert sm._minute[(1797379200000, "perp", "OKX")] == [100.0, 40.0, 2, 50010.0]
    assert sm._minute[(1797379260000, "perp", "OKX")] == [0.0, 5.0, 1, 50020.0]


async def test_spot_fills_with_one_order_key_print_as_one_line(monkeypatch, recorder):
    monkeypatch.setattr(sm, "show", recorder)
    monkeypatch.setattr(sm, "AGG_WINDOW", 0.01)
    sm.spot_trade("Bybit", "k1", 1797379200000, True, 0.4, 50000.0)
    sm.spot_trade("Bybit", "k1", 1797379200000, True, 0.6, 50010.0)
    await asyncio.sleep(0.05)
    assert recorder.calls == [("Bybit", 1797379200000, True, 1.0, 0.4 * 50000.0 + 0.6 * 50010.0, 2)]
    assert sm._pending == {}


# ---------- Binance gap filling ----------

def agg(a, t, qty, buyer_is_maker=False, px=50000.0):
    return {"a": a, "T": t, "q": str(qty), "p": str(px), "m": buyer_is_maker}


async def test_binance_duplicate_ids_after_a_reconnect_are_skipped(monkeypatch):
    started = []
    monkeypatch.setattr(sm, "binance_fill_gap", lambda *a: started.append(a) or asyncio.sleep(0))
    assert sm.binance_new_id("perp", 100) is True
    assert sm.binance_new_id("perp", 101) is True
    assert sm.binance_new_id("perp", 101) is False      # replayed after reconnect
    assert sm.binance_new_id("perp", 99) is False
    assert sm.binance_new_id("perp", None) is True      # messages without an id are just counted
    await asyncio.sleep(0)
    assert started == []


async def test_binance_id_jump_fetches_exactly_the_missing_trades(monkeypatch, fills):
    urls = []
    pages = [[agg(101, 1797379200000, 1), agg(102, 1797379200500, 2, True)],
             [agg(103, 1797379201000, 3), agg(104, 1797379202000, 9)]]   # 104 arrived live: not counted twice

    def fake_get(url):
        urls.append(url)
        return pages.pop(0)
    monkeypatch.setattr(sm, "_get_json", fake_get)
    monkeypatch.setattr(sm.asyncio, "sleep", lambda s: asyncio.tasks.sleep(0))
    sm.binance_new_id("perp", 100)
    sm.binance_new_id("perp", 104)                       # 101..103 were skipped
    for _ in range(20):
        await asyncio.tasks.sleep(0.01)
        if not pages:
            break
    await asyncio.tasks.sleep(0.05)
    assert "fromId=101" in urls[0] and "fromId=103" in urls[1]
    assert fills == [("Binance", 1797379200000, True, 1.0, 50000.0),
                     ("Binance", 1797379200500, False, 2.0, 50000.0),
                     ("Binance", 1797379201000, True, 3.0, 50000.0)]


async def test_binance_gap_too_long_is_not_filled(monkeypatch, capsys):
    monkeypatch.setattr(sm, "_get_json", lambda url: pytest.fail("should not download"))
    await sm.binance_fill_gap("perp", 1, sm.MAX_GAP_IDS + 1)
    assert "too long" in capsys.readouterr().out


async def test_a_late_part_for_a_written_minute_keeps_the_stored_close(monkeypatch):
    written = []

    class DB:
        def add_many(self, table, rows):
            written.extend(rows)
    monkeypatch.setattr(sm, "DB", DB())
    monkeypatch.setattr(sm, "write_csv", lambda path, rows: None)
    clock = [1797379200]
    monkeypatch.setattr(sm.time, "time", lambda: clock[0])
    calls = [0]

    async def tick(s):
        calls[0] += 1
        if calls[0] > 1:
            raise asyncio.CancelledError
    monkeypatch.setattr(sm.asyncio, "sleep", tick)
    m = 1797379200000 - 120_000
    sm.count("perp", "Binance", m + 5_000, True, 100.0, 50000.0)
    with pytest.raises(asyncio.CancelledError):
        await sm.flow_writer()
    sm.count("perp", "Binance", m + 1_000, False, 40.0, 49000.0)   # gap fill, earlier in the same minute
    calls[0] = 0
    with pytest.raises(asyncio.CancelledError):
        await sm.flow_writer()
    assert written[0][7] == 50000.0
    assert written[1][7] is None                                   # NULL: database keeps 50000
