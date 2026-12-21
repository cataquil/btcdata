"""Find hidden / reloading liquidity (iceberg-style) around flush lows from Bybit's raw book + trades.

Bybit's daily ob200 recording (raw\\<date>_BTCUSDT_ob200.data.zip, one update about every 100 ms) is replayed
update by update. For each update inside an event window, every price level that trades hit since the previous
update is checked:

  shown before   size at that price just before the trades
  traded         taker volume that hit that price in between (RPI trades kept apart: they fill against orders
                 Bybit leaves out of the public book)
  shown after    size at that price in the next update
  Trades at a price that was not showing in the update before (a wick that swept through and back inside
  ~100 ms) cannot be judged and are counted apart as "flash".

  refilled = shown after - (shown before - traded), capped at what traded. When a level gets hit and still
  shows as much or more 100 ms later, the difference was reloaded: an iceberg, an algo re-posting, or a market
  maker re-quoting. Public data cannot tell those apart; all three mean someone is absorbing at that price.

Per level over the window: traded, the most it ever displayed, refilled, number of refills. A level is flagged
as an iceberg when at least $200k traded there, more than twice its biggest display, with 3+ refills.

Used by compare_samples.py; can also be run alone:
  python iceberg.py sample3            prints the top levels for each event of matching sample folders
"""
import bisect, io, json, os, sys, zipfile
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
HALF = 120_000          # window = event +- 2 minutes
FLAG_USD, FLAG_X, FLAG_REFILLS = 200_000, 2.0, 3


def book_file(day):
    path = os.path.join(HERE, "raw", f"{day}_BTCUSDT_ob200.data.zip")
    if not os.path.exists(path):
        sys.path.insert(0, HERE)
        import quote_history
        path = quote_history.download("BTCUSDT", day)
    return path


def tick(p):
    return int(round(float(p) * 10))


def scan(event_times, trades, half=HALF):
    """event_times: ms of each event. trades: sorted (ms, is_sell, usd, price, rpi).
    Returns {t: {(side, tick): stats}} with side 'bid' (hit by taker sells) or 'ask' (hit by taker buys)."""
    out = {t: {} for t in event_times}
    by_day = {}
    for t in event_times:
        by_day.setdefault(datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%d"), []).append(t)
    for day, ts_list in by_day.items():
        wins = sorted((t - half, t + half, t) for t in ts_list)
        end = wins[-1][1]
        bids, asks = {}, {}
        ti, prev = 0, None
        started = {w[2]: False for w in wins}
        with zipfile.ZipFile(book_file(day)) as z, z.open(z.namelist()[0]) as fh:
            for line in io.TextIOWrapper(fh, encoding="utf-8"):
                m = json.loads(line)
                ts = m.get("cts") or m["ts"]   # matching-engine time, same clock as the trade prints
                if ts > end:
                    break
                active = [w for w in wins if w[0] < ts <= w[1]]
                hits = {}
                while ti < len(trades) and trades[ti][0] <= ts:
                    tm, sell, usd, px, rpi = trades[ti]; ti += 1
                    if active and prev is not None and tm > prev:
                        h = hits.setdefault(("bid" if sell else "ask", tick(px)), [0.0, 0.0, 0.0])
                        if rpi:
                            h[2] += usd
                        else:
                            h[0] += usd / px; h[1] += usd
                for w in active:   # first update in a window: every displayed level counts toward "most shown"
                    if not started[w[2]]:
                        started[w[2]] = True
                        lv = out[w[2]]
                        for side, book in (("bid", bids), ("ask", asks)):
                            for k, q in book.items():
                                lv.setdefault((side, k), new())["max_shown_btc"] = q
                before = {k: (bids if k[0] == "bid" else asks).get(k[1], 0.0) for k in hits}
                d = m["data"]
                if m["type"] == "snapshot":
                    bids = {tick(p): float(q) for p, q in d["b"]}
                    asks = {tick(p): float(q) for p, q in d["a"]}
                    changed = [("bid", k) for k in bids] + [("ask", k) for k in asks]
                else:
                    changed = []
                    for side, book, key in (("bid", bids, "b"), ("ask", asks, "a")):
                        for p, q in d[key]:
                            k = tick(p)
                            if q == "0" or float(q) == 0:
                                book.pop(k, None)
                            else:
                                book[k] = float(q); changed.append((side, k))
                for w in active:
                    lv = out[w[2]]
                    for k in changed:
                        q = (bids if k[0] == "bid" else asks).get(k[1], 0.0)
                        s = lv.setdefault(k, new())
                        s["max_shown_btc"] = max(s["max_shown_btc"], q)
                    for k, (btc, usd, rpi_usd) in hits.items():
                        s = lv.setdefault(k, new())
                        after = (bids if k[0] == "bid" else asks).get(k[1], 0.0)
                        s["rpi_usd"] += rpi_usd
                        if before[k] <= 0:     # never showing before it traded: flash liquidity inside one update
                            s["flash_usd"] += usd
                            continue
                        s["traded_btc"] += btc; s["traded_usd"] += usd
                        s["first"] = s["first"] or ts; s["last"] = ts
                        if btc > 0:
                            r = min(max(0.0, after - (before[k] - btc)), btc)
                            if r > 1e-6:
                                s["refilled_btc"] += r; s["refilled_usd"] += r * k[1] / 10; s["refills"] += 1
                prev = ts
    return out


def new():
    return {"traded_btc": 0.0, "traded_usd": 0.0, "rpi_usd": 0.0, "flash_usd": 0.0, "max_shown_btc": 0.0,
            "refilled_btc": 0.0, "refilled_usd": 0.0, "refills": 0, "first": 0, "last": 0}


def is_iceberg(s):
    return (s["traded_usd"] >= FLAG_USD and s["traded_btc"] > FLAG_X * max(s["max_shown_btc"], 1e-9)
            and s["refills"] >= FLAG_REFILLS)


def summarize(levels, px, band=0.002):
    """Per-event numbers for levels within +-band of the event price."""
    near = {k: s for k, s in levels.items() if s["traded_usd"] + s["rpi_usd"] + s["flash_usd"] > 0 and abs(k[1] / 10 / px - 1) <= band}
    res = {}
    for side in ("bid", "ask"):
        lv = {k: s for k, s in near.items() if k[0] == side}
        traded = sum(s["traded_usd"] for s in lv.values())
        rpi = sum(s["rpi_usd"] for s in lv.values())
        flash = sum(s["flash_usd"] for s in lv.values())
        refilled = sum(s["refilled_usd"] for s in lv.values())
        flagged = sorted(((k, s) for k, s in lv.items() if is_iceberg(s)), key=lambda x: -x[1]["refilled_usd"])
        res[f"{side}_traded_M"] = round(traded / 1e6, 2)
        res[f"{side}_flash_M"] = round(flash / 1e6, 2)
        res[f"{side}_refilled_M"] = round(refilled / 1e6, 2)
        res[f"{side}_refilled_pct"] = round(refilled / traded * 100) if traded else None
        res[f"{side}_rpi_pct"] = round(rpi / (traded + rpi) * 100, 1) if traded + rpi else None
        res[f"{side}_icebergs"] = len(flagged)
        res[f"{side}_top_iceberg"] = describe(*flagged[0]) if flagged else None
    return res


def describe(k, s):
    return (f"{k[1] / 10:,.1f}: ${s['traded_usd'] / 1e6:.2f}M traded vs ${s['max_shown_btc'] * k[1] / 10 / 1e6:.2f}M max shown, "
            f"{s['refills']} refills")


def top_levels(levels, px, n=5, band=0.002):
    lv = [(k, s) for k, s in levels.items() if s["traded_usd"] > 0 and abs(k[1] / 10 / px - 1) <= band]
    return sorted(lv, key=lambda x: -x[1]["refilled_usd"])[:n]


if __name__ == "__main__":
    import compare_samples
    compare_samples.main(sys.argv[1] if len(sys.argv) > 1 else "", detail=True)
