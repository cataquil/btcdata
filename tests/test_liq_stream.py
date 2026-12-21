"""liq_stream.py: each venue's liquidation message -> (exchange, time, symbol, long?, qty BTC, price).

The feed functions run against a fake websocket (conftest.FakeSocket) that replays saved messages,
with emit() replaced by a recorder, so these tests check the parsing and side conventions only.
"""
import pytest

import liq_stream
from conftest import load_fixture

MSG = load_fixture("liquidation_messages.json")


@pytest.fixture
def emitted(monkeypatch, recorder):
    monkeypatch.setattr(liq_stream, "emit", recorder)
    return recorder.calls


async def test_binance_sell_order_is_a_long_liquidation(fake_ws, emitted):
    fake_ws(liq_stream, MSG["binance"])
    await liq_stream.binance(["BTCUSDT"], 0)
    assert emitted[0] == ("Binance", 1797379200000, "BTCUSDT", True, 0.5, 50000.0, 0)
    # unfilled order (ap and z are 0): falls back to order price and quantity; BUY = short liquidated
    assert emitted[1] == ("Binance", 1797379201000, "BTCUSDT", False, 0.2, 50100.0, 0)


@pytest.fixture
def okx_ready(monkeypatch):
    monkeypatch.setattr(liq_stream, "get_json", lambda url: MSG["okx_instruments"])
    monkeypatch.setattr(liq_stream, "OKX_START_MS", 1797379100000)
    monkeypatch.setattr(liq_stream, "_okx_seen", set())


async def test_okx_contracts_become_btc_and_replays_are_dropped(fake_ws, emitted, okx_ready):
    ws = fake_ws(liq_stream, MSG["okx"])
    await liq_stream.okx(["BTCUSDT"], 0)
    assert '"liquidation-orders"' in ws.sent[0]
    assert emitted == [
        # 150 contracts x 0.01 BTC; the identical second detail is a replay and is skipped
        ("OKX", 1797379200000, "BTCUSDT", True, 1.5, 50000.0, 0),
        # one-way mode (posSide net): a forced buy closes a short
        ("OKX", 1797379200500, "BTCUSDT", False, 0.2, 50500.0, 0),
        # the detail from before this process started (ts 1000) and the ETH contract are not emitted
    ]


async def test_okx_same_order_on_reconnect_is_not_logged_twice(fake_ws, emitted, okx_ready):
    fake_ws(liq_stream, MSG["okx"])
    await liq_stream.okx(["BTCUSDT"], 0)
    fake_ws(liq_stream, MSG["okx"])       # OKX replays the last hour after a reconnect
    await liq_stream.okx(["BTCUSDT"], 0)
    assert len(emitted) == 2


async def test_gate_negative_size_is_a_long_and_uses_the_contract_multiplier(fake_ws, emitted, monkeypatch):
    monkeypatch.setattr(liq_stream, "get_json", lambda url: MSG["gate_contract"])
    fake_ws(liq_stream, MSG["gate"])
    await liq_stream.gate(["BTCUSDT"], 0)
    assert emitted == [
        ("Gate", 1797379200123, "BTCUSDT", True, 0.5, 50000.0, 0),     # -5000 x 0.0001 BTC
        ("Gate", 1797379200456, "BTCUSDT", False, 0.25, 50100.0, 0),
    ]


async def test_bitget_amount_is_usdt_and_buy_is_a_long(fake_ws, emitted):
    fake_ws(liq_stream, MSG["bitget"])
    await liq_stream.bitget(["BTCUSDT"], 0)
    assert emitted == [
        ("Bitget", 1797379200000, "BTCUSDT", True, 2.0, 50000.0, 0),    # $100,000 / 50,000
        ("Bitget", 1797379200900, "BTCUSDT", False, 0.5, 50200.0, 0),
    ]                                                                    # the row without side/price is skipped


def test_hl_coin_strips_the_quote_currency():
    assert [liq_stream.hl_coin(s) for s in ("BTCUSDT", "ETHUSDC", "SOLUSD", "BTC")] == ["BTC", "ETH", "SOL", "BTC"]


# ---- emit(): filtering, CSV and database rows

class FakeDb:
    def __init__(self):
        self.rows = []

    def add(self, table, row):
        self.rows.append((table, row))


def test_emit_skips_small_liquidations(monkeypatch, capsys):
    db = FakeDb()
    monkeypatch.setattr(liq_stream, "DB", db)
    liq_stream.emit("Bybit", 1797379200000, "BTCUSDT", True, 0.01, 50000.0, 1000)   # $500 < $1,000
    assert db.rows == [] and capsys.readouterr().out == ""


def test_emit_writes_csv_with_header_once_and_a_database_row(monkeypatch, tmp_path):
    db, path = FakeDb(), tmp_path / "liq.csv"
    monkeypatch.setattr(liq_stream, "DB", db)
    monkeypatch.setattr(liq_stream, "CSV_PATH", str(path))
    monkeypatch.setattr(liq_stream, "_csv_pending", [])
    liq_stream.emit("Bybit", 1797379200000, "BTCUSDT", True, 0.5, 50000.0, 0)
    liq_stream.emit("Bybit", 1797379201000, "BTCUSDT", False, 0.25, 50000.0, 0)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == liq_stream.CSV_HEADER.strip()
    assert lines[1].endswith(",Bybit,BTCUSDT,LONG,0.5,50000.0,25000.00")
    assert len(lines) == 3
    assert db.rows[1] == ("liquidations", (1797379201000, "Bybit", "BTCUSDT", "SHORT", 0.25, 50000.0, 12500.0))
