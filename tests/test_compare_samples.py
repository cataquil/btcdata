"""quotes/compare_samples.py: finding the flush, the low and retests in a made-up price series."""
import pytest

import compare_samples as cs

MIN = 60_000
T0 = 1_797_400_000_000 // MIN * MIN


def series(dips, minutes=180, base=100.0):
    """One quote row per second: (ms, mid, bid_usd, ask_usd). dips = {minute: lowest mid in that minute}."""
    rows = []
    for s in range(minutes * 60):
        t = T0 + s * 1000
        m = s // 60
        mid = dips[m] if m in dips and s % 60 == 30 else base
        rows.append((t, mid, 1e6, 1e6))
    return rows


class FakeDb:
    def __init__(self, flush_minute=None, usd=5e6):
        self.flush = (T0 + flush_minute * MIN, usd) if flush_minute is not None else None

    def liq_minutes(self, a, b):
        return self.flush


def kinds(events):
    return [(round((t - T0) / MIN, 1), kind) for t, (kind, note) in events]


def test_flush_low_and_retest_in_time_order():
    by = series({10: 95.0, 60: 90.0, 120: 90.1})
    assert kinds(cs.find_events(by, FakeDb(flush_minute=10))) == [(10.5, "flush"), (60.5, "low"), (120.5, "retest")]


def test_a_lower_retest_later_is_still_labelled_retest():
    # the bug fixed earlier: the absolute low came second and was named "low"
    by = series({10: 95.0, 60: 90.1, 120: 90.0})
    events = cs.find_events(by, FakeDb(flush_minute=10))
    assert kinds(events) == [(10.5, "flush"), (60.5, "low"), (120.5, "retest")]
    assert events[2][1][1] == "lowest point in the window"


def test_dips_closer_than_20_minutes_are_not_separate_retests():
    by = series({60: 90.0, 70: 90.05})
    assert kinds(cs.find_events(by, FakeDb())) == [(60.5, "low")]


def test_dips_25_minutes_apart_are_separate_events():
    by = series({60: 90.0, 85: 90.05})
    assert kinds(cs.find_events(by, FakeDb())) == [(60.5, "low"), (85.5, "retest")]


def test_dips_more_than_a_quarter_percent_above_the_low_are_not_retests():
    by = series({60: 90.0, 120: 90.0 * 1.003})
    assert kinds(cs.find_events(by, FakeDb())) == [(60.5, "low")]


def test_small_liquidation_minutes_are_not_a_flush():
    by = series({60: 90.0})
    assert kinds(cs.find_events(by, FakeDb(flush_minute=10, usd=5e5))) == [(60.5, "low")]


def test_fmt_signs():
    assert cs.fmt(None) == "–"
    assert cs.fmt(1234.5, "perp_net_60m_M") == "+1,234.5"
    assert cs.fmt(42500.0, "price") == "42,500.0"
    assert cs.fmt("no") == "no"


def test_window_avg_uses_rows_inside_the_window_only():
    q = [(1000, 0, 10.0, 0), (2000, 0, 20.0, 0), (3000, 0, 30.0, 0)]
    assert cs.window_avg(q, 1500, 3000, 2) == 20.0
    assert cs.window_avg(q, 5000, 6000, 2) is None


def test_ms_and_est_round_trip():
    t = cs.ms("2026-12-16 14:21:56")
    assert cs.est(t) == "Dec 16 9:21:56 AM"
    assert cs.ms("2026-12-16 14:21:56.500") == t + 500
