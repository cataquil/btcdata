"""oi_logger.py: per-venue open interest parsing, the minute poll, and the history windows."""
import pytest

import oi_logger


def fake_get(responses):
    """get() replacement: returns the response whose key appears in the URL (or the body's type)."""
    def get(url, body=None, timeout=15):
        for key, resp in responses.items():
            if key in url:
                return resp
        raise AssertionError(f"unexpected request {url}")
    return get


def test_binance(monkeypatch):
    monkeypatch.setattr(oi_logger, "get", fake_get({
        "openInterest?": {"openInterest": "80000.5", "symbol": "BTCUSDT"},
        "premiumIndex": {"markPrice": "50000.0"}}))
    assert oi_logger.binance() == (80000.5, 50000.0)


def test_okx_price_is_usd_value_over_btc(monkeypatch):
    monkeypatch.setattr(oi_logger, "get", fake_get({
        "open-interest": {"data": [{"oi": "3000000", "oiCcy": "30000", "oiUsd": "1500000000"}]}}))
    assert oi_logger.okx() == (30000.0, 50000.0)


def test_gate_contracts_times_multiplier(monkeypatch):
    monkeypatch.setattr(oi_logger, "get", fake_get({
        "BTC_USDT": {"position_size": 400000000, "quanto_multiplier": "0.0001", "mark_price": "50000"}}))
    assert oi_logger.gate() == (pytest.approx(40000.0), 50000.0)


def test_bitget_has_no_price(monkeypatch):
    monkeypatch.setattr(oi_logger, "get", fake_get({
        "open-interest": {"data": {"openInterestList": [{"symbol": "BTCUSDT", "size": "37000"}], "ts": "1"}}}))
    assert oi_logger.bitget() == (37000.0, None)


def test_hyperliquid_picks_btc_from_the_universe(monkeypatch):
    monkeypatch.setattr(oi_logger, "get", lambda url, body=None, timeout=15: [
        {"universe": [{"name": "ETH"}, {"name": "BTC"}]},
        [{"openInterest": "1", "markPx": "3000"}, {"openInterest": "48000", "markPx": "50000"}]])
    assert oi_logger.hyperliquid() == (48000.0, 50000.0)


class FakeDb:
    def __init__(self):
        self.rows = []

    def add_many(self, table, rows):
        self.rows += [(table, r) for r in rows]


def test_poll_fills_missing_prices_and_skips_failing_venues(monkeypatch):
    def down():
        raise OSError("HTTP 451")
    monkeypatch.setattr(oi_logger, "VENUES", {"Binance": lambda: (100.0, 50000.0), "Bitget": lambda: (10.0, None),
                                              "Bybit": down})
    monkeypatch.setattr(oi_logger, "FAILS", {})
    db = FakeDb()
    rows = oi_logger.poll(db)
    by_venue = {r[1]: r for r in rows}
    assert set(by_venue) == {"Binance", "Bitget"}
    assert by_venue["Bitget"][2:] == (10.0, 500000.0, 50000.0, "live")    # priced with Binance's mark
    assert all(r[0] % 60000 == 0 for r in rows)                            # stamped to the minute
    assert [t for t, _ in db.rows] == ["oi", "oi"]
    assert oi_logger.FAILS == {"Bybit": 1}


def test_binance_history_is_asked_in_windows_of_at_most_500_points(monkeypatch):
    now_s = 1_800_000_000
    since = (now_s - 3 * 86400) * 1000            # 3 days = 864 five-minute points
    urls = []

    def get(url, body=None, timeout=15):
        urls.append(url)
        return []
    monkeypatch.setattr(oi_logger, "get", get)
    monkeypatch.setattr(oi_logger.time, "time", lambda: now_s)
    monkeypatch.setattr(oi_logger.time, "sleep", lambda s: None)
    oi_logger.hist_binance(since)

    windows = []
    for u in urls:
        q = dict(p.split("=") for p in u.split("?")[1].split("&"))
        windows.append((int(q["startTime"]), int(q["endTime"])))
    assert windows[0][0] == since and windows[-1][1] == now_s * 1000      # covers the whole range
    assert all((e - s) // 300_000 + 1 <= 500 for s, e in windows)          # never more than 500 points
    assert all(b[0] > a[1] for a, b in zip(windows, windows[1:]))          # no overlap


def test_bybit_history_follows_the_cursor_and_borrows_binance_prices(monkeypatch):
    pages = iter([
        {"result": {"list": [{"timestamp": "300000", "openInterest": "70000"}], "nextPageCursor": "abc"}},
        {"result": {"list": [{"timestamp": "600000", "openInterest": "71000"}], "nextPageCursor": ""}},
    ])
    seen = []

    def get(url, body=None, timeout=15):
        seen.append(url)
        return next(pages)
    monkeypatch.setattr(oi_logger, "get", get)
    monkeypatch.setattr(oi_logger.time, "sleep", lambda s: None)
    rows = oi_logger.hist_bybit(0, {300000: 50000.0})
    assert "cursor=abc" in seen[1]
    assert rows == [(300000, "Bybit", 70000.0, 70000.0 * 50000.0, 50000.0, "hist"),
                    (600000, "Bybit", 71000.0, None, None, "hist")]
