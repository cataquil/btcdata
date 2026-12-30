"""Rebuild flow_1m minutes from each exchange's own trade history, for minutes spot_monitor missed
(a dropped connection, a restart). Used by check_capture.py; can also be run by hand:

    python research/trade_repair.py OKX perp 2026-12-23T09:32      # print the rebuilt minute, change nothing

A rebuilt minute replaces the stored buy/sell/net/trades (the close is kept, or taken from the last
trade if the minute was missing), so repairing the same minute twice changes nothing.

    venue              source                                         when
    OKX perp           /api/v5/market/history-trades (3 months)       straight away
    Gate perp          /api/v4/futures/usdt/trades                    straight away
    Bitget perp        /api/v2/mix/market/fills-history               straight away
    Coinbase spot      /products/BTC-USD/trades (paged by trade id)   straight away
    Bybit perp / spot  public.bybit.com daily files (~100 MB / 10 MB) after the UTC day ends (~01:10 UTC)
    Binance            its 1-minute candles (exact taker buys/sells): see check_capture.repair_binance
    Hyperliquid        no public trade history: cannot be repaired
"""
import gzip
import io
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

MIN = 60_000
UA = {"User-Agent": "btcdata-research/1.0"}
OKX_CT, GATE_CT = 0.01, 0.0001      # contract sizes in BTC, as in spot_monitor.py


def get(url):
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if (e.code != 429 and e.code < 500) or attempt == 3:
                raise
            time.sleep(2 + 3 * attempt)                # rate limited or a server error: wait and retry
        except (urllib.error.URLError, TimeoutError):
            if attempt == 3:
                raise
            time.sleep(2 + 3 * attempt)


# each fetcher returns {trade_id: (ts_ms, is_buy, usd, price)} for trades with a <= ts < b

def okx(a, b):
    out = {}
    url = f"https://www.okx.com/api/v5/market/history-trades?instId=BTC-USDT-SWAP&limit=100"
    rows = get(f"{url}&type=2&after={b}")["data"]        # newest first, older than b
    while rows:
        for r in rows:
            ts = int(r["ts"])
            if a <= ts < b:
                out[r["tradeId"]] = (ts, r["side"] == "buy", float(r["sz"]) * OKX_CT * float(r["px"]), float(r["px"]))
        if int(rows[-1]["ts"]) < a:
            break
        time.sleep(0.11)                                  # 20 requests / 2 s
        rows = get(f"{url}&type=1&after={rows[-1]['tradeId']}")["data"]
    return out


def gate(a, b):
    out = {}

    def window(s, e):                                     # whole seconds, both ends included
        rows = get(f"https://api.gateio.ws/api/v4/futures/usdt/trades?contract=BTC_USDT&from={s}&to={e}&limit=1000")
        time.sleep(0.05)
        if len(rows) >= 1000:
            if e > s:
                mid = (s + e) // 2
                window(s, mid)
                window(mid + 1, e)
                return
            raise RuntimeError(f"Gate: more than 1000 trades in second {s}")
        for r in rows:
            ts = round(float(r["create_time_ms"]) * 1000)   # REST gives seconds with ms decimals
            if a <= ts < b:
                size = float(r["size"])
                out[r["id"]] = (ts, size > 0, abs(size) * GATE_CT * float(r["price"]), float(r["price"]))
    window(a // 1000, (b - 1) // 1000)
    return out


def bitget(a, b):
    out = {}

    def window(s, e):                                     # ms, both ends included
        rows = get("https://api.bitget.com/api/v2/mix/market/fills-history?symbol=BTCUSDT&productType=usdt-futures"
                   f"&startTime={s}&endTime={e}&limit=1000")["data"]
        time.sleep(0.06)
        if len(rows) >= 1000:
            if e - s < 2:
                raise RuntimeError(f"Bitget: more than 1000 trades in ms {s}")
            mid = (s + e) // 2
            window(s, mid)
            window(mid + 1, e)
            return
        for r in rows:
            ts = int(r["ts"])
            if a <= ts < b:
                out[r["tradeId"]] = (ts, r["side"].lower() == "buy", float(r["size"]) * float(r["price"]), float(r["price"]))
    window(a, b - 1)
    return out


def _cb(after, limit):
    """Coinbase trades with trade_id < after, newest first."""
    time.sleep(0.12)                                      # public limit ~10 requests / s
    return get(f"https://api.exchange.coinbase.com/products/BTC-USD/trades?limit={limit}&after={after}")


def _cb_ts(r):
    return int(datetime.fromisoformat(r["time"].replace("Z", "+00:00")).timestamp() * 1000)


def coinbase(a, b):
    latest = get("https://api.exchange.coinbase.com/products/BTC-USD/trades?limit=1")[0]
    hi = latest["trade_id"] if _cb_ts(latest) >= b else latest["trade_id"] + 1   # hi: first id at or after b
    step, lo = 20_000, None
    while lo is None:                                     # lo: an id before a (search back, doubling)
        probe = _cb(max(1, hi - step), 1)
        if not probe or _cb_ts(probe[0]) < a:
            lo = probe[0]["trade_id"] if probe else 0
        else:
            step *= 2
    while hi - lo > 1:                                    # binary search: ids rise with time
        mid = (lo + hi) // 2
        r = _cb(mid + 1, 1)[0]                            # the trade with the largest id <= mid
        if _cb_ts(r) >= b:
            hi = r["trade_id"]
        else:
            lo = mid
    hi_id = hi
    out, after = {}, hi_id + 1
    while True:
        rows = _cb(after, 1000)
        if not rows:
            break
        for r in rows:
            ts = _cb_ts(r)
            if a <= ts < b:                               # side is the maker's: maker sell -> taker bought
                out[r["trade_id"]] = (ts, r["side"] == "sell", float(r["size"]) * float(r["price"]), float(r["price"]))
        if _cb_ts(rows[-1]) < a:
            break
        after = rows[-1]["trade_id"]
    return out


def bybit_day_file(market, day):
    """URL of Bybit's daily trade file for a UTC day (date)."""
    d = day.strftime("%Y-%m-%d")
    return (f"https://public.bybit.com/trading/BTCUSDT/BTCUSDT{d}.csv.gz" if market == "perp"
            else f"https://public.bybit.com/spot/BTCUSDT/BTCUSDT_{d}.csv.gz")


def bybit_minutes(market, day, minutes):
    """Stream one daily file and total the wanted minutes: {minute_ms: [buy, sell, trades, last_px]}.
    Raises urllib.error.HTTPError 404 while the file is not published yet."""
    want = set(minutes)
    out = {m: [0.0, 0.0, 0, None] for m in want}
    with urllib.request.urlopen(urllib.request.Request(bybit_day_file(market, day), headers=UA), timeout=120) as r:
        lines = io.TextIOWrapper(gzip.GzipFile(fileobj=r), encoding="utf-8")
        header = next(lines).strip().split(",")
        i_ts, i_side, i_px = header.index("timestamp"), header.index("side"), header.index("price")
        i_q = header.index("size" if market == "perp" else "volume")
        for line in lines:
            f = line.split(",")
            ts = float(f[i_ts])
            ts = int(ts * 1000) if market == "perp" else int(ts)   # perp: seconds; spot: ms
            m = ts // MIN * MIN
            if m in want:
                px = float(f[i_px])
                o = out[m]
                o[0 if f[i_side].lower() == "buy" else 1] += float(f[i_q]) * px
                o[2] += 1
                o[3] = px
    return out


FETCHERS = {("perp", "OKX"): okx, ("perp", "Gate"): gate, ("perp", "Bitget"): bitget, ("spot", "Coinbase"): coinbase}


def rebuild(market, exch, m):
    """[buy, sell, trades, last_px] for one minute, from the exchange's trade history."""
    trades = sorted(FETCHERS[(market, exch)](m, m + MIN).values())
    buy = sum(t[2] for t in trades if t[1])
    sell = sum(t[2] for t in trades if not t[1])
    return [buy, sell, len(trades), trades[-1][3] if trades else None]


def write_minute(con, market, exch, m, buy, sell, n, close):
    """Replace one minute's totals (the stored close is kept when there is one)."""
    con.execute("INSERT INTO flow_1m VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(minute_ms, market, exchange) DO UPDATE SET "
                "buy_usd=excluded.buy_usd, sell_usd=excluded.sell_usd, net_usd=excluded.net_usd, trades=excluded.trades, "
                "close=COALESCE(close, excluded.close)",
                (m, market, exch, round(buy, 2), round(sell, 2), round(buy - sell, 2), n, close))


if __name__ == "__main__":
    exch, market, when = sys.argv[1], sys.argv[2], sys.argv[3]
    m = int(datetime.fromisoformat(when).replace(tzinfo=timezone.utc).timestamp() * 1000) // MIN * MIN
    if exch == "Bybit":
        day = datetime.fromtimestamp(m / 1000, timezone.utc).date()
        print(bybit_minutes(market, day, [m])[m])
    else:
        print(rebuild(market, exch, m))
