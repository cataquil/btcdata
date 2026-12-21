"""Rebuild OKX BTC-USDT-SWAP bid/ask history from OKX's free daily order book files.

OKX publishes each UTC day's 400-level book (one snapshot at 00:00 UTC, then ~10 ms updates):
  https://static.okx.com/cdn/okx/match/orderbook/pro/L2/400lv/daily/<YYYYMMDD>/BTC-USDT-SWAP-L2orderbook-400lv-<YYYY-MM-DD>.tar.gz
(listed by GET https://www.okx.com/api/v5/public/market-data-history?module=4&instType=SWAP&instFamilyList=BTC-USDT&dateAggrType=daily&begin=..&end=..)
Sizes are in contracts; BTC-USDT-SWAP = 0.01 BTC per contract.

The file is read straight from the .tar.gz (about 7 GB uncompressed), so several windows are
written in one pass. Same columns as quote_history.py (Bybit).

Usage:
  python okx_quote_history.py 2026-12-04 17:00-19:00 18:04-18:16@0.1     # EST windows; @step in seconds (default 1)
  python okx_quote_history.py 2026-12-04 22:00-23:59 --utc
"""
import argparse, csv, json, os, subprocess, sys, tarfile, time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
INST = "BTC-USDT-SWAP"
CT = 0.01
URL = "https://static.okx.com/cdn/okx/match/orderbook/pro/L2/400lv/daily/{dc}/{inst}-L2orderbook-400lv-{d}.tar.gz"

try:
    import orjson
    loads = orjson.loads
except ImportError:
    loads = json.loads


def download(d):
    folder = os.path.join(HERE, "raw", "okx")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{INST}-L2orderbook-400lv-{d}.tar.gz")
    url = URL.format(dc=d.replace("-", ""), inst=INST, d=d)
    for i in range(60):
        if os.path.exists(path):
            r = subprocess.run(["curl", "-sI", url], capture_output=True, text=True)
            size = next((int(l.split(":")[1]) for l in r.stdout.splitlines() if l.lower().startswith("content-length")), None)
            if size and os.path.getsize(path) >= size:
                return path
        print(f"downloading {url} (try {i + 1})", flush=True)
        r = subprocess.run(["curl", "-s", "-f", "-C", "-", "-o", path, url])
        if r.returncode == 22:
            sys.exit(f"OKX hasn't posted {d} yet")
    sys.exit("download kept failing")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("date")
    ap.add_argument("windows", nargs="+", help="HH:MM-HH:MM[@step_seconds]")
    ap.add_argument("--utc", action="store_true")
    ap.add_argument("--offset", type=float, default=-5)
    a = ap.parse_args()

    off = 0 if a.utc else a.offset
    tz = timezone(timedelta(hours=off))
    day = datetime.strptime(a.date, "%Y-%m-%d")
    wins = []
    for w in a.windows:
        span, _, st = w.partition("@")
        s, e = span.split("-")
        t0 = datetime.combine(day, datetime.strptime(s, "%H:%M").time(), tz)
        t1 = datetime.combine(day, datetime.strptime(e, "%H:%M").time(), tz)
        step = int(float(st or 1) * 1000)
        name = f"okx_quotes_BTCUSDT_{a.date}_{s.replace(':', '')}-{e.replace(':', '')}{'utc' if a.utc else ''}.csv"
        wins.append({"s": int(t0.timestamp() * 1000), "e": int(t1.timestamp() * 1000), "step": step,
                     "next": int(t0.timestamp() * 1000), "rows": [], "out": os.path.join(HERE, name)})
    utc_day = datetime.fromtimestamp(wins[0]["s"] / 1000, timezone.utc).strftime("%Y-%m-%d")
    last = max(w["e"] for w in wins)

    path = download(utc_day)
    print(f"replaying {os.path.basename(path)}", flush=True)
    bids, asks = {}, {}

    def row(t):
        if not bids or not asks:
            return None
        bp, ap_ = max(bids), min(asks)
        mid = (bp + ap_) / 2
        def depth(book, lo, hi):
            return sum(p * q for p, q in book.items() if lo <= p <= hi) * CT
        b10 = depth(bids, mid * 0.999, mid); a10 = depth(asks, mid, mid * 1.001)
        b50 = depth(bids, mid * 0.995, mid); a50 = depth(asks, mid, mid * 1.005)
        return [datetime.fromtimestamp(t / 1000, tz).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                bp, round(bids[bp] * CT, 4), ap_, round(asks[ap_] * CT, 4), round(mid, 2), round(ap_ - bp, 2),
                round((ap_ - bp) / mid * 1e4, 3),
                round(b10), round(a10), round((b10 - a10) / (b10 + a10), 3) if b10 + a10 else "",
                round(b50), round(a50), round((b50 - a50) / (b50 + a50), 3) if b50 + a50 else ""]

    started = time.time()
    with tarfile.open(path, "r:gz") as tf:
        member = next(m for m in tf if m.isfile())
        fh = tf.extractfile(member)
        for n, line in enumerate(fh):
            m = loads(line)
            ts = int(m["ts"])
            for w in wins:
                while ts > w["next"] and w["next"] <= w["e"]:
                    if w["next"] >= w["s"]:
                        r = row(w["next"])
                        if r:
                            w["rows"].append(r)
                    w["next"] += w["step"]
            if ts > last:
                break
            if m["action"] == "snapshot":
                bids = {float(p): float(q) for p, q, *_ in m["bids"]}
                asks = {float(p): float(q) for p, q, *_ in m["asks"]}
            else:
                for side, book in (("bids", bids), ("asks", asks)):
                    for p, q, *_ in m[side]:
                        if float(q) == 0:
                            book.pop(float(p), None)
                        else:
                            book[float(p)] = float(q)
            if n % 2_000_000 == 0 and n:
                print(f"  {datetime.fromtimestamp(ts / 1000, tz):%H:%M} ... {time.time() - started:.0f}s", flush=True)

    head = ["time_local" if off else "time_utc_dup", "time_utc", "bid", "bid_size_btc", "ask", "ask_size_btc", "mid",
            "spread", "spread_bps", "bid_usd_0.1pct", "ask_usd_0.1pct", "imbalance_0.1pct",
            "bid_usd_0.5pct", "ask_usd_0.5pct", "imbalance_0.5pct"]
    for w in wins:
        with open(w["out"], "w", newline="") as f:
            cw = csv.writer(f); cw.writerow(head); cw.writerows(w["rows"])
        print(f"wrote {len(w['rows'])} rows -> {w['out']}")
    print(f"done in {time.time() - started:.0f}s")


if __name__ == "__main__":
    main()
