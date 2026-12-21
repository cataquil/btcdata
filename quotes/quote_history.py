"""Rebuild Bybit BTCUSDT perp bid/ask history from Bybit's free daily order book recordings.

Bybit publishes each UTC day's full 200-level book (snapshot + ~10 ms deltas) at
https://quote-saver.bycsi.com/orderbook/linear/BTCUSDT/<YYYY-MM-DD>_BTCUSDT_ob200.data.zip
a little after midnight UTC. This script downloads it (resuming if the connection drops),
replays the book, and writes one row per second for the window you ask for.

Usage:
  python quote_history.py 2026-12-04 17:00 19:00            # times in EST (UTC-5) by default
  python quote_history.py 2026-12-04 22:00 23:59 --utc
  python quote_history.py 2026-12-04 17:55 18:05 --step 0.1  # 10 rows a second
Output: quotes_<date>_<start>-<end>.csv next to this script. Window must fall inside that UTC day
(6pm EST = 23:00 UTC, so it is in the same UTC date's file).
"""
import argparse, csv, io, json, os, subprocess, sys, time, zipfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
URL = "https://quote-saver.bycsi.com/orderbook/linear/{sym}/{d}_{sym}_ob200.data.zip"


def download(sym, d):
    os.makedirs(os.path.join(HERE, "raw"), exist_ok=True)
    path = os.path.join(HERE, "raw", f"{d}_{sym}_ob200.data.zip")
    url = URL.format(sym=sym, d=d)
    for i in range(60):
        if os.path.exists(path):
            try:
                zipfile.ZipFile(path).close()
                return path
            except zipfile.BadZipFile:
                pass
        print(f"downloading {url} (try {i + 1})", flush=True)
        r = subprocess.run(["curl", "-s", "-f", "-C", "-", "-o", path, url])
        if r.returncode == 22:
            sys.exit(f"Bybit hasn't posted {d} yet (it appears shortly after 00:00 UTC the next day)")
    sys.exit("download kept failing")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("date"); ap.add_argument("start"); ap.add_argument("end")
    ap.add_argument("--utc", action="store_true", help="times are UTC instead of EST")
    ap.add_argument("--offset", type=float, default=-5, help="hours from UTC for the times given (default -5 = EST)")
    ap.add_argument("--step", type=float, default=1.0, help="seconds between rows")
    ap.add_argument("--symbol", default="BTCUSDT")
    a = ap.parse_args()

    off = 0 if a.utc else a.offset
    tz = timezone(timedelta(hours=off))
    day = datetime.strptime(a.date, "%Y-%m-%d")
    t0 = datetime.combine(day, datetime.strptime(a.start, "%H:%M").time(), tz)
    t1 = datetime.combine(day, datetime.strptime(a.end, "%H:%M").time(), tz)
    utc_day = t0.astimezone(timezone.utc).strftime("%Y-%m-%d")
    if t1.astimezone(timezone.utc).strftime("%Y-%m-%d") != utc_day and t1.astimezone(timezone.utc).time() != datetime.min.time():
        sys.exit("window crosses midnight UTC; split it into two runs")
    s_ms, e_ms = int(t0.timestamp() * 1000), int(t1.timestamp() * 1000)
    step = int(a.step * 1000)

    path = download(a.symbol, utc_day)
    out = os.path.join(HERE, f"quotes_{a.symbol}_{a.date}_{a.start.replace(':', '')}-{a.end.replace(':', '')}{'utc' if a.utc else ''}.csv")
    print(f"replaying {os.path.basename(path)} for {t0:%Y-%m-%d %H:%M}–{t1:%H:%M} (UTC{off:+g})", flush=True)

    bids, asks = {}, {}
    next_t = s_ms
    rows = []
    started = time.time()

    def row(t):
        if not bids or not asks:
            return None
        bp, ap_ = max(bids), min(asks)
        mid = (bp + ap_) / 2
        def depth(book, lo, hi):
            return sum(p * q for p, q in book.items() if lo <= p <= hi)
        b10 = depth(bids, mid * 0.999, mid); a10 = depth(asks, mid, mid * 1.001)
        b50 = depth(bids, mid * 0.995, mid); a50 = depth(asks, mid, mid * 1.005)
        lt = datetime.fromtimestamp(t / 1000, tz)
        return [lt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                bp, bids[bp], ap_, asks[ap_], round(mid, 2), round(ap_ - bp, 2), round((ap_ - bp) / mid * 1e4, 3),
                round(b10), round(a10), round((b10 - a10) / (b10 + a10), 3) if b10 + a10 else "",
                round(b50), round(a50), round((b50 - a50) / (b50 + a50), 3) if b50 + a50 else ""]

    with zipfile.ZipFile(path) as z, z.open(z.namelist()[0]) as fh:
        for n, line in enumerate(io.TextIOWrapper(fh, encoding="utf-8")):
            # cheap timestamp peek so we skip nothing but parse only what we need
            m = json.loads(line)
            ts = m["ts"]
            while ts > next_t and next_t <= e_ms:
                r = row(next_t)
                if r:
                    rows.append(r)
                next_t += step
            if next_t > e_ms:
                break
            d = m["data"]
            if m["type"] == "snapshot":
                bids = {float(p): float(q) for p, q in d["b"]}
                asks = {float(p): float(q) for p, q in d["a"]}
            else:
                for side, book in (("b", bids), ("a", asks)):
                    for p, q in d[side]:
                        if q == "0":
                            book.pop(float(p), None)
                        else:
                            book[float(p)] = float(q)
            if n % 2_000_000 == 0 and n:
                print(f"  {datetime.fromtimestamp(ts / 1000, tz):%H:%M} … {time.time() - started:.0f}s", flush=True)

    head = [f"time_utc{off:+g}" if off else "time_utc_", "time_utc", "bid", "bid_size_btc", "ask", "ask_size_btc", "mid",
            "spread", "spread_bps", "bid_usd_0.1pct", "ask_usd_0.1pct", "imbalance_0.1pct",
            "bid_usd_0.5pct", "ask_usd_0.5pct", "imbalance_0.5pct"]
    head[0] = "time_local" if off else "time_utc_dup"
    with open(out, "w", newline="") as f:
        w = csv.writer(f); w.writerow(head); w.writerows(rows)
    print(f"wrote {len(rows)} rows -> {out}  ({time.time() - started:.0f}s)")


if __name__ == "__main__":
    main()
