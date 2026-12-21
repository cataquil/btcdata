"""BTC perp open interest on six venues, every minute, into data\\btc.db (table oi).

Live: each minute it polls the public REST APIs (no keys) of Binance, Bybit, OKX, Gate, Bitget and
Hyperliquid for the BTC USDT perp and stores open interest in BTC and in USD.
History: on start, and every 6 hours, it fills the past from the venues that publish 5-minute
history - Binance (last 30 days), Bybit (back to --since), OKX (about the last 2 days) - so the
past and any time this logger was not running get filled. Live rows are never overwritten.

Usage:  python oi_logger.py [--since 2026-12-01] [--once]
"""
import argparse, json, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import btcdb

UA = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"}


def get(url, body=None, timeout=15):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None, headers=UA)
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read())


def log(msg):
    print(f"{datetime.now(timezone.utc):%H:%M:%S}Z {msg}", flush=True)


# ---- live: (oi_btc, price) per venue; price None = use the reference price
def binance():
    oi = float(get("https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT")["openInterest"])
    px = float(get("https://fapi.binance.com/fapi/v1/premiumIndex?symbol=BTCUSDT")["markPrice"])
    return oi, px


def bybit():
    t = get("https://api.bybit.com/v5/market/tickers?category=linear&symbol=BTCUSDT")["result"]["list"][0]
    return float(t["openInterest"]), float(t["markPrice"])


def okx():
    d = get("https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId=BTC-USDT-SWAP")["data"][0]
    oi = float(d["oiCcy"])
    return oi, float(d["oiUsd"]) / oi


def gate():
    d = get("https://api.gateio.ws/api/v4/futures/usdt/contracts/BTC_USDT")
    return float(d["position_size"]) * float(d["quanto_multiplier"]), float(d["mark_price"])


def bitget():
    d = get("https://api.bitget.com/api/v2/mix/market/open-interest?symbol=BTCUSDT&productType=usdt-futures")["data"]
    return float(d["openInterestList"][0]["size"]), None


def hyperliquid():
    d = get("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs"})
    ctx = next(c for u, c in zip(d[0]["universe"], d[1]) if u["name"] == "BTC")
    return float(ctx["openInterest"]), float(ctx["markPx"])


VENUES = {"Binance": binance, "Bybit": bybit, "OKX": okx, "Gate": gate, "Bitget": bitget, "Hyperliquid": hyperliquid}
FAILS = {}


def poll(db):
    minute = int(time.time() // 60 * 60 * 1000)
    with ThreadPoolExecutor(len(VENUES)) as ex:
        futs = {name: ex.submit(fn) for name, fn in VENUES.items()}
    got = {}
    for name, f in futs.items():
        try:
            got[name] = f.result()
            if FAILS.pop(name, 0) >= 3:
                log(f"{name} back")
        except Exception as e:
            FAILS[name] = FAILS.get(name, 0) + 1
            if FAILS[name] == 3:
                log(f"{name} failing: {e!r}")
    ref = next((p for _, p in got.values() if p), None)
    rows = [(minute, n, round(oi, 4), round(oi * (px or ref), 2) if (px or ref) else None, px or ref, "live")
            for n, (oi, px) in got.items()]
    db.add_many("oi", rows)
    return rows


# ---- history (5-minute points)
def hist_binance(since_ms):
    # with startTime alone Binance returns the latest 500 points, so ask in fixed windows
    now = int(time.time() * 1000)
    out, start, span = [], max(since_ms, now - 29 * 86400_000), 499 * 300_000
    while start < now:
        d = get("https://fapi.binance.com/futures/data/openInterestHist?symbol=BTCUSDT&period=5m&limit=500"
                f"&startTime={start}&endTime={min(start + span, now)}")
        for r in d:
            oi, usd = float(r["sumOpenInterest"]), float(r["sumOpenInterestValue"])
            out.append((int(r["timestamp"]), "Binance", oi, usd, usd / oi, "hist"))
        start += span + 1
        time.sleep(0.3)
    return out


def hist_bybit(since_ms, prices):
    out, cursor = [], ""
    while True:
        d = get("https://api.bybit.com/v5/market/open-interest?category=linear&symbol=BTCUSDT&intervalTime=5min"
                f"&limit=200&startTime={since_ms}&endTime={int(time.time() * 1000)}" + (f"&cursor={cursor}" if cursor else ""))["result"]
        for r in d["list"]:
            ts, oi = int(r["timestamp"]), float(r["openInterest"])
            px = prices.get(ts)
            out.append((ts, "Bybit", oi, oi * px if px else None, px, "hist"))
        cursor = d.get("nextPageCursor")
        if not cursor or not d["list"]:
            break
        time.sleep(0.2)
    return out


def hist_okx():
    out, end = [], None
    while True:
        d = get("https://www.okx.com/api/v5/rubik/stat/contracts/open-interest-history?instId=BTC-USDT-SWAP&period=5m&limit=100"
                + (f"&end={end}" if end else ""))["data"]
        if not d:
            break
        for ts, _, ccy, usd in d:
            oi = float(ccy)
            out.append((int(ts), "OKX", oi, float(usd), float(usd) / oi, "hist"))
        end = int(d[-1][0])
        time.sleep(0.3)
    return out


def backfill(db, since_ms):
    total = 0
    try:
        b = hist_binance(since_ms)
        prices = {r[0]: r[4] for r in b}
        parts = [("Binance", b), ("Bybit", hist_bybit(since_ms, prices)), ("OKX", hist_okx())]
    except Exception as e:
        log(f"history fill failed: {e!r}")
        return
    con = btcdb.connect()
    with con:
        for name, rows in parts:
            before = con.total_changes
            con.executemany(btcdb.INSERT["oi_hist"], rows)
            added = con.total_changes - before
            total += added
            if rows:
                log(f"history {name}: {len(rows):,} 5-min points from "
                    f"{datetime.fromtimestamp(min(r[0] for r in rows) / 1000, timezone.utc):%Y-%m-%d %H:%M}Z, {added:,} new")
    con.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-12-01", help="oldest day to fill from history (UTC)")
    ap.add_argument("--once", action="store_true", help="fill history, poll once and exit")
    a = ap.parse_args()
    since = int(datetime.strptime(a.since, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
    db = btcdb.Writer()
    log("oi_logger: Binance, Bybit, OKX, Gate, Bitget, Hyperliquid every minute")
    backfill(db, since)
    last_fill = time.time()
    while True:
        rows = poll(db)
        tot = sum(r[2] for r in rows)
        log(f"{len(rows)} venues, {tot:,.0f} BTC: " + ", ".join(f"{r[1]} {r[2]:,.0f}" for r in rows))
        if a.once:
            break
        if time.time() - last_fill > 6 * 3600:
            backfill(db, since); last_fill = time.time()
        time.sleep(60 - time.time() % 60 + 5)   # 5 s after each minute starts


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
