"""spot_monitor.py: taker side and size from each feed, fill grouping and the per-minute (CVD) totals."""
import asyncio

import pytest

import spot_monitor as sm
from conftest import load_fixture

MSG = load_fixture("trade_messages.json")


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    for name in ("_pending", "_perp_pending", "_minute"):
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
