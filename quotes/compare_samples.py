"""Compare every liquidation-flush sample in quotes\\samples\\ the same way.

For each sample folder (bybit_* / okx_* quote CSVs from fetch_sample.py or quote_history.py) it finds
the events in the window - the flush (minute with the most longs liquidated), the lowest point, and
any retest (another low within 0.25% of it, at least 20 minutes away) - and measures for each:

  liquidations, perp and spot taker net (CVD change), open interest change   60 min before / 30 min after
  impact      % price fell per $10M of net perp selling in the hour before (small = selling absorbed)
  refill      Bybit taker sells that traded within 0.1% of the low in the 2 minutes around it, divided
              by the Bybit bids visible over that time (above 1 = more was sold into the bids than was
              ever shown at once, so they kept refilling)
  book        Bybit visible bid/ask (its file only holds the nearest 200 price levels, about $20 each
              side) and OKX bid/ask within 0.1%: average of the 5 minutes before and after
  bounce      highest price in the 30 minutes after, and whether the low was later broken
  icebergs    replay of the raw Bybit book around each event (see iceberg.py): how much of the size that
              traded at each price was reloaded after being hit, levels that look like icebergs, RPI share

Liquidations, flow and open interest come from data\\btc.db (flow starts Dec 10; open interest is
Binance + Bybit + OKX, or Binance + Bybit before Dec 12). Bybit trades are downloaded once per
sample from public.bybit.com and kept, cut to the window, as bybit_trades_*.csv.gz in the folder.

Usage:  python compare_samples.py            all samples
        python compare_samples.py sample3     only folders whose name contains "sample3"
Writes samples\\comparison.md and samples\\comparison.csv.
"""
import bisect, csv, glob, gzip, io, os, sqlite3, sys, urllib.request, zlib
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLES = os.path.join(HERE, "samples")
DB = os.path.join(os.path.dirname(HERE), "data", "btc.db")
EST = timezone(timedelta(hours=-5))
MIN = 60_000


def ms(s):
    s = s.strip()
    fmt = "%Y-%m-%d %H:%M:%S.%f" if "." in s else ("%Y-%m-%d %H:%M:%S" if len(s) > 16 else "%Y-%m-%d %H:%M")
    return int(datetime.strptime(s, fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)


def est(t, fmt="%b %d %I:%M:%S %p"):
    return datetime.fromtimestamp(t / 1000, EST).strftime(fmt).replace(" 0", " ")


# ------------------------------------------------------------------ loading
def load_quotes(path):
    out = []
    with open(path, newline="") as fh:
        for r in csv.DictReader(fh):
            out.append((ms(r["time_utc"]), float(r["mid"]), float(r["bid_usd_0.1pct"]), float(r["ask_usd_0.1pct"])))
    return out


def pick_quotes(folder, venue):
    """The venue's 1-second file = the quote file covering the longest stretch."""
    best = None
    for f in glob.glob(os.path.join(folder, "*.csv")):
        name = os.path.basename(f).lower()
        if "quotes" not in name or (venue == "okx") != name.startswith("okx"):
            continue
        q = load_quotes(f)
        if q and (best is None or q[-1][0] - q[0][0] > best[-1][0] - best[0][0]):
            best = q
    return best


def bybit_trades(folder, t0, t1):
    """All Bybit BTCUSDT trades in [t0, t1]: (ms, is_sell, usd, price, rpi). Cached in the folder."""
    cache = os.path.join(folder, f"bybit_trades_{est(t0, '%Y%m%d_%H%M')}-{est(t1, '%H%M')}est.csv.gz")
    if os.path.exists(cache):
        with gzip.open(cache, "rt") as fh:
            if "rpi" not in fh.readline():
                fh.close(); os.remove(cache)   # older cache without the RPI flag: fetch again
    if not os.path.exists(cache):
        rows = []
        for day in sorted({datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%d") for t in (t0, t1)}):
            url = f"https://public.bybit.com/trading/BTCUSDT/BTCUSDT{day}.csv.gz"
            print(f"  downloading {url} (streamed, only the window is kept) ...", flush=True)
            resp = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=60)
            dec, buf = zlib.decompressobj(31), b""
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                buf += dec.decompress(chunk)
                lines = buf.split(b"\n")
                buf = lines.pop()
                for ln in lines:
                    p = ln.split(b",")
                    if p[0] == b"timestamp" or len(p) < 10:
                        continue
                    t = int(float(p[0]) * 1000)
                    if t0 <= t <= t1:
                        rows.append((t, p[2] == b"Sell", float(p[9]), float(p[4]), len(p) > 10 and p[10].strip() == b"1"))
        rows.sort()
        with gzip.open(cache, "wt", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["ms", "taker_sell", "usd", "price", "rpi"])
            w.writerows((t, int(s), round(u, 2), p, int(r)) for t, s, u, p, r in rows)
        return rows
    with gzip.open(cache, "rt", newline="") as fh:
        return [(int(r["ms"]), r["taker_sell"] == "1", float(r["usd"]), float(r["price"]), r["rpi"] == "1")
                for r in csv.DictReader(fh)]


class Db:
    def __init__(self):
        self.c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)

    def liqs(self, a, b):
        r = self.c.execute("SELECT coalesce(sum(CASE WHEN side='LONG' THEN usd END),0), coalesce(sum(CASE WHEN side='SHORT' THEN usd END),0) "
                           "FROM liquidations WHERE ts_ms >= ? AND ts_ms < ? AND symbol IN ('BTCUSDT','BTC')", (a, b)).fetchone()
        return r

    def liq_minutes(self, a, b):
        return self.c.execute("SELECT ts_ms/60000*60000 m, sum(usd) FROM liquidations WHERE side='LONG' AND ts_ms >= ? AND ts_ms < ? "
                              "AND symbol IN ('BTCUSDT','BTC') GROUP BY m ORDER BY 2 DESC LIMIT 1", (a, b)).fetchone()

    def flow(self, a, b):
        r = self.c.execute("SELECT count(DISTINCT minute_ms), coalesce(sum(CASE WHEN market='perp' THEN net_usd END),0), "
                           "coalesce(sum(CASE WHEN market='spot' THEN net_usd END),0) FROM flow_1m WHERE minute_ms >= ? AND minute_ms < ?",
                           (a, b)).fetchone()
        return (r[1], r[2]) if r[0] >= (b - a) / MIN * 0.8 else (None, None)   # need most minutes present

    def close_at(self, t):
        """Bybit perp close of the minute before t (falls back to any venue)."""
        r = self.c.execute("SELECT close FROM flow_1m WHERE market='perp' AND minute_ms = ? AND close IS NOT NULL "
                           "ORDER BY exchange='Bybit' DESC LIMIT 1", (t // MIN * MIN - MIN,)).fetchone()
        return r[0] if r else None

    def oi_at(self, t, venues):
        q = ",".join("?" * len(venues))
        row = self.c.execute(f"SELECT ts_ms/300000*300000 b, sum(oi_btc), count(DISTINCT exchange) FROM oi WHERE exchange IN ({q}) "
                             f"AND ts_ms BETWEEN ? AND ? GROUP BY b HAVING count(DISTINCT exchange) = ? ORDER BY abs(b - ?) LIMIT 1",
                             (*venues, t - 600_000, t + 600_000, len(venues), t)).fetchone()
        return row[1] if row else None

    def oi_change(self, a, b):
        for venues, label in ((("Binance", "Bybit", "OKX"), "Bin+Byb+OKX"), (("Binance", "Bybit"), "Bin+Byb")):
            x, y = self.oi_at(a, venues), self.oi_at(b, venues)
            if x and y:
                return y - x, label
        return None, None


# ------------------------------------------------------------------ analysis
def window_avg(q, a, b, idx):
    i, j = bisect.bisect_left(q, (a,)), bisect.bisect_left(q, (b,))
    v = [r[idx] for r in q[i:j]]
    return sum(v) / len(v) if v else None


def find_events(by, db):
    t0, t1 = by[0][0], by[-1][0]
    low = min(by, key=lambda r: r[1])
    events = {}
    fm = db.liq_minutes(t0, t1)
    if fm and fm[1] > 1e6:   # the flush: minute with most longs liquidated, its wick = lowest mid within -1..+3 min
        span = [r for r in by if fm[0] - MIN <= r[0] <= fm[0] + 4 * MIN]
        if span:
            w = min(span, key=lambda r: r[1])
            events[w[0]] = ("flush", f"{fm[1] / 1e6:.0f}M longs liquidated in the minute")
    events.setdefault(low[0], ("low", "lowest point in the window"))
    # retests: 1-minute lows within 0.25% of the window low, 20+ minutes from every other event
    minute_low = {}
    for r in by:
        k = r[0] // MIN
        if k not in minute_low or r[1] < minute_low[k][1]:
            minute_low[k] = r
    for r in sorted(minute_low.values(), key=lambda r: r[1]):
        if r[1] > low[1] * 1.0025 or len(events) >= 4:
            break
        if all(abs(r[0] - t) >= 20 * MIN for t in events):
            events[r[0]] = ("retest", f"{(r[1] / low[1] - 1) * 100:+.2f}% vs the window low")
    # name the lows in time order: the first is "low", later ones "retest"
    out, seen_low = [], False
    for t, (kind, note) in sorted(events.items()):
        if kind in ("low", "retest"):
            kind, seen_low = ("retest" if seen_low else "low"), True
            if kind == "low" and t != low[0]:
                note = f"{(minute_low[t // MIN][1] / low[1] - 1) * 100:+.2f}% vs the window low"
            elif t == low[0]:
                note = "lowest point in the window"
        out.append((t, (kind, note)))
    return out


def measure(t, kind, note, by, ok, trades, db):
    px = by[bisect.bisect_left(by, (t,))][1]
    before = by[max(0, bisect.bisect_left(by, (t - 60 * MIN,)))]
    after = [r for r in by if t < r[0] <= t + 30 * MIN]
    later = [r for r in by if r[0] > t]
    m = {"time_est": est(t), "kind": kind, "note": note, "price": round(px, 1)}
    ref = before[1] if before[0] <= t - 50 * MIN else db.close_at(t - 60 * MIN)   # quote file may start later
    m["drop_60m_pct"] = round((px / ref - 1) * 100, 2) if ref else None
    ll, ls = db.liqs(t - 60 * MIN, t); m["longs_liq_60m_M"], m["shorts_liq_60m_M"] = round(ll / 1e6, 2), round(ls / 1e6, 2)
    ll, ls = db.liqs(t, t + 30 * MIN); m["longs_liq_after30_M"], m["shorts_liq_after30_M"] = round(ll / 1e6, 2), round(ls / 1e6, 2)
    p, s = db.flow(t - 60 * MIN, t); m["perp_net_60m_M"], m["spot_net_60m_M"] = (round(p / 1e6, 1) if p is not None else None), (round(s / 1e6, 1) if s is not None else None)
    p2, s2 = db.flow(t, t + 30 * MIN); m["perp_net_after30_M"], m["spot_net_after30_M"] = (round(p2 / 1e6, 1) if p2 is not None else None), (round(s2 / 1e6, 1) if s2 is not None else None)
    d, lab = db.oi_change(t - 60 * MIN, t); m["oi_60m_btc"] = round(d) if d is not None else None
    d2, lab2 = db.oi_change(t, t + 30 * MIN); m["oi_after30_btc"] = round(d2) if d2 is not None else None
    m["oi_venues"] = lab or lab2
    m["impact_pct_per_10M_sold"] = (round(m["drop_60m_pct"] / (-p / 1e7), 3)
                                    if p is not None and p < -1e6 and m["drop_60m_pct"] is not None else None)
    # refill: taker sells within 0.1% of the low, +-60 s, vs the visible Bybit bids over the same 2 minutes
    a, b = t - MIN, t + MIN
    i, j = bisect.bisect_left(trades, (a,)), bisect.bisect_left(trades, (b,))
    sold = sum(u for _, sell, u, p_, _r in trades[i:j] if sell and p_ <= px * 1.001)
    vis = window_avg(by, a, b, 2)
    m["sold_near_low_2m_M"] = round(sold / 1e6, 2) if trades else None
    m["bybit_visible_bid_M"] = round(vis / 1e6, 2) if vis else None
    m["refill_ratio"] = round(sold / vis, 1) if trades and vis else None
    for name, q in (("bybit", by), ("okx", ok)):
        if not q:
            continue
        for lab_, x, y in (("before5", t - 5 * MIN, t), ("after5", t, t + 5 * MIN)):
            bid, ask = window_avg(q, x, y, 2), window_avg(q, x, y, 3)
            m[f"{name}_imb_{lab_}"] = round((bid - ask) / (bid + ask), 2) if bid and ask else None
    if after:
        top = max(after, key=lambda r: r[1])
        m["bounce_30m_pct"] = round((top[1] / px - 1) * 100, 2)
    broke = next((r for r in later if r[1] < px), None)
    m["low_broken"] = f"yes, {est(broke[0], '%I:%M %p').lstrip('0')}" if broke else "no (in this window)"
    return m


# ------------------------------------------------------------------ report
COLS = ["sample", "time_est", "kind", "price", "drop_60m_pct", "longs_liq_60m_M", "perp_net_60m_M", "spot_net_60m_M",
        "oi_60m_btc", "impact_pct_per_10M_sold", "sold_near_low_2m_M", "bybit_visible_bid_M", "refill_ratio",
        "bybit_imb_before5", "bybit_imb_after5", "okx_imb_before5", "okx_imb_after5",
        "perp_net_after30_M", "spot_net_after30_M", "oi_after30_btc", "shorts_liq_after30_M", "bounce_30m_pct",
        "low_broken", "bid_traded_M", "bid_flash_M", "bid_refilled_M", "bid_refilled_pct", "bid_icebergs", "bid_top_iceberg",
        "bid_rpi_pct", "ask_traded_M", "ask_flash_M", "ask_refilled_M", "ask_refilled_pct", "ask_icebergs", "ask_top_iceberg",
        "ask_rpi_pct", "oi_venues", "note"]


UNSIGNED = {"price", "bid_flash_M", "ask_flash_M", "bid_traded_M", "bid_refilled_M", "bid_refilled_pct", "bid_icebergs", "bid_rpi_pct",
            "ask_traded_M", "ask_refilled_M", "ask_refilled_pct", "ask_icebergs", "ask_rpi_pct", "sold_near_low_2m_M", "bybit_visible_bid_M", "refill_ratio", "longs_liq_60m_M",
            "shorts_liq_after30_M", "longs_liq_after30_M", "shorts_liq_60m_M"}


def fmt(v, col=""):
    if v is None:
        return "–"
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return f"{v:,}" if col in UNSIGNED else f"{v:+,}"
    return str(v)


def main(only=None, detail=False):
    import iceberg
    only = only if only is not None else (sys.argv[1] if len(sys.argv) > 1 else "")
    db = Db()
    rows, details = [], []
    for folder in sorted(glob.glob(os.path.join(SAMPLES, "sample*"))):
        name = os.path.basename(folder)
        if only not in name or not os.path.isdir(folder):
            continue
        by, ok = pick_quotes(folder, "bybit"), pick_quotes(folder, "okx")
        if not by:
            print(f"{name}: no Bybit quote file, skipped"); continue
        print(f"{name}: {est(by[0][0])} - {est(by[-1][0], '%I:%M %p')} EST", flush=True)
        trades = bybit_trades(folder, by[0][0] - 2 * MIN, by[-1][0])
        events = find_events(by, db)
        print(f"  replaying Bybit book around {len(events)} events ...", flush=True)
        ice = iceberg.scan([t for t, _ in events], trades)
        for t, (kind, note) in events:
            m = measure(t, kind, note, by, ok, trades, db)
            m.update(iceberg.summarize(ice[t], m["price"]))
            m["sample"] = name
            rows.append(m)
            lines = [f"**{name.split('_')[0]} {kind}, {m['time_est']} EST, price {m['price']:,}**", "",
                     "| Side | Price | Traded $M | Most shown $M | Refilled $M | Refills | Flash $M | Iceberg? |",
                     "|---|---|---|---|---|---|---|---|"]
            for k, s in iceberg.top_levels(ice[t], m["price"], n=6):
                lines.append(f"| {k[0]} | {k[1] / 10:,.1f} | {s['traded_usd'] / 1e6:.2f} | {s['max_shown_btc'] * k[1] / 10 / 1e6:.2f} | "
                             f"{s['refilled_usd'] / 1e6:.2f} | {s['refills']} | {s['flash_usd'] / 1e6:.2f} | {'yes' if iceberg.is_iceberg(s) else ''} |")
            details += lines + [""]
            if detail:
                print("\n".join(lines))
    with open(os.path.join(SAMPLES, "comparison.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, COLS, extrasaction="ignore"); w.writeheader(); w.writerows(rows)
    labels = {"time_est": "Time (EST)", "kind": "Event", "price": "Price", "drop_60m_pct": "Move 60m before %",
              "longs_liq_60m_M": "Longs liq 60m before $M", "perp_net_60m_M": "Perp net 60m before $M",
              "spot_net_60m_M": "Spot net 60m before $M", "oi_60m_btc": "OI change 60m before (BTC)",
              "impact_pct_per_10M_sold": "Impact: % per $10M net perp sold", "sold_near_low_2m_M": "Bybit sold near low ±1m $M",
              "bybit_visible_bid_M": "Bybit visible bids $M", "refill_ratio": "Refill ratio",
              "bybit_imb_before5": "Bybit imbalance 5m before", "bybit_imb_after5": "Bybit imbalance 5m after",
              "okx_imb_before5": "OKX imbalance (0.1%) 5m before", "okx_imb_after5": "OKX imbalance (0.1%) 5m after",
              "perp_net_after30_M": "Perp net 30m after $M", "spot_net_after30_M": "Spot net 30m after $M",
              "oi_after30_btc": "OI change 30m after (BTC)", "shorts_liq_after30_M": "Shorts liq 30m after $M",
              "bounce_30m_pct": "Best bounce in 30m %", "low_broken": "Low broken later?",
              "bid_traded_M": "Bids: sold into shown bids ±2m, within 0.2% $M",
              "bid_flash_M": "Bids: sold at prices not shown 100ms before $M", "ask_flash_M": "Asks: bought at prices not shown 100ms before $M", "bid_refilled_M": "Bids: refilled after being hit $M",
              "bid_refilled_pct": "Bids: refilled % of sold", "bid_icebergs": "Bids: iceberg levels", "bid_top_iceberg": "Bids: biggest iceberg",
              "bid_rpi_pct": "Sells filled by hidden RPI orders %", "ask_traded_M": "Asks: bought from shown asks ±2m, within 0.2% $M",
              "ask_refilled_M": "Asks: refilled after being hit $M", "ask_refilled_pct": "Asks: refilled % of bought",
              "ask_icebergs": "Asks: iceberg levels", "ask_top_iceberg": "Asks: biggest iceberg", "ask_rpi_pct": "Buys filled by hidden RPI orders %", "oi_venues": "OI venues", "note": "Note"}
    md = ["# Liquidation flush samples compared", "",
          f"Made by compare_samples.py on {datetime.now(EST):%b %d %Y %I:%M %p} EST. One column per event; see the script's header for how each row is measured.",
          "Imbalance = (bids − asks) / (bids + asks): +1 all bids, −1 all asks. Bybit's file holds only the nearest 200 price levels (about $20 each side).", ""]
    hdr = "| | " + " | ".join(f"{r['sample'].split('_')[0]} {r['kind']}" for r in rows) + " |"
    md += [hdr, "|---|" + "---|" * len(rows)]
    for c in COLS[1:]:
        md.append(f"| {labels.get(c, c)} | " + " | ".join(fmt(r.get(c), c) for r in rows) + " |")
    md += ["", "## Iceberg check: the levels that reloaded most (Bybit, event ±2 min, within 0.2%)", "",
           "Refilled = size that reappeared at a price after trades hit it (checked every ~100 ms book update). "
           f"Iceberg? = at least ${iceberg.FLAG_USD / 1e3:.0f}k traded, more than {iceberg.FLAG_X:g}× the most ever shown, "
           f"{iceberg.FLAG_REFILLS}+ refills. Flash = traded at that price while it was not showing in the update before (a sweep inside ~100 ms), "
           "left out of Traded. RPI = trades against Retail Price Improvement orders, which Bybit's public book does not show.", ""]
    md += details
    with open(os.path.join(SAMPLES, "comparison.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(md) + "\n")
    print(f"wrote {os.path.join(SAMPLES, 'comparison.md')} and comparison.csv ({len(rows)} events)")


if __name__ == "__main__":
    main()
