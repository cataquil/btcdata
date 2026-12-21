"""quotes/iceberg.py: replay a tiny made-up Bybit book against trades where the answer is known."""
import json
import zipfile

import pytest

import iceberg

T = 1_797_400_000_000          # the event time (ms)
PX = 50000.0                   # event price


def book_zip(path, updates):
    """Write updates [(ts, type, bids, asks)] as a Bybit ob200 .data.zip (one JSON message per line)."""
    lines = [json.dumps({"topic": "orderbook.200.BTCUSDT", "type": kind, "ts": ts + 2, "cts": ts,
                         "data": {"s": "BTCUSDT", "b": bids, "a": asks}}) for ts, kind, bids, asks in updates]
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("book.data", "\n".join(lines) + "\n")
    return str(path)


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    """Bid 50,000.0 shows 1 BTC and is hit for 1 BTC five times, reappearing each time (an iceberg).
    Bid 49,999.9 shows 5 BTC and is hit for 2 BTC without refilling (an ordinary bid).
    One sell prints at 49,990.0, a price never shown in the book (a sweep inside one update)."""
    updates = [(T - 200_000, "snapshot", [["50000.0", "1"], ["49999.9", "5"]], [["50000.1", "2"]])]
    trades = []
    for i in range(1, 6):
        trades.append((T + i * 100 - 50, True, 50_000.0, 50_000.0, False))       # 1 BTC sold into 50,000.0
        updates.append((T + i * 100, "delta", [["50000.0", "1"]], []))          # ...and it shows 1 BTC again
    trades.append((T + 650, True, 2 * 49_999.9, 49_999.9, False))
    updates.append((T + 700, "delta", [["49999.9", "3"]], []))                   # 5 - 2 = 3: no refill
    trades.append((T + 750, True, 49_990.0, 49_990.0, False))                   # flash: never displayed
    updates.append((T + 800, "delta", [], [["50000.1", "2.5"]]))
    path = book_zip(tmp_path / "book.zip", updates)
    monkeypatch.setattr(iceberg, "book_file", lambda day: path)
    return iceberg.scan([T], sorted(trades))[T]


def level(levels, price):
    return levels[("bid", iceberg.tick(price))]


def test_a_level_that_reloads_after_every_hit_is_an_iceberg(scenario):
    s = level(scenario, 50000.0)
    assert s["traded_btc"] == pytest.approx(5.0)
    assert s["max_shown_btc"] == pytest.approx(1.0)
    assert s["refilled_btc"] == pytest.approx(5.0)
    assert s["refills"] == 5
    assert iceberg.is_iceberg(s)


def test_a_level_that_just_gets_smaller_is_not_refilled(scenario):
    s = level(scenario, 49999.9)
    assert s["traded_btc"] == pytest.approx(2.0)
    assert s["refilled_btc"] == 0 and s["refills"] == 0
    assert not iceberg.is_iceberg(s)


def test_volume_at_a_price_never_shown_counts_as_flash_not_refill(scenario):
    s = level(scenario, 49990.0)
    assert s["flash_usd"] == pytest.approx(49_990.0)
    assert s["traded_usd"] == 0 and s["refilled_btc"] == 0


def test_summary_counts_one_bid_iceberg(scenario):
    res = iceberg.summarize(scenario, PX)
    assert res["bid_icebergs"] == 1
    assert res["bid_top_iceberg"].startswith("50,000.0:")
    assert res["bid_traded_M"] == pytest.approx(0.35, abs=0.01)      # 5 x $50k + $100k
    assert res["bid_flash_M"] == pytest.approx(0.05, abs=0.01)
    assert res["ask_icebergs"] == 0


def test_trades_outside_the_window_are_ignored(tmp_path, monkeypatch):
    updates = [(T - 200_000, "snapshot", [["50000.0", "1"]], [["50000.1", "1"]]),
               (T - 150_000, "delta", [["50000.0", "1"]], [])]                    # before the window
    path = book_zip(tmp_path / "book.zip", updates)
    monkeypatch.setattr(iceberg, "book_file", lambda day: path)
    levels = iceberg.scan([T], [(T - 150_050, True, 50_000.0, 50_000.0, False)])[T]
    assert all(s["traded_usd"] == 0 for s in levels.values())


def test_tick_avoids_float_rounding():
    assert iceberg.tick("42480.20") == iceberg.tick(42480.2) == 424802
