"""Stream large BTC spot trades from Coinbase, Bybit, Hyperliquid and Binance, color coded by size.

Usage: python spot_monitor.py [--min-usd N] [--csv] [--quiet] [--no-perp-volume]
  Shows aggressor (taker) orders >= --min-usd (default $10,000), same colors as perp_monitor.py.
  --csv     also log to CSV files in the data folder (and to data\btc.db):
              spot_trades.csv   every taker order >= --log-min (default $10,000)
              flow_1m.csv       per-minute taker buy/sell volume for each venue, spot AND perp
                                (perp: Binance, Bybit, Hyperliquid, OKX, Gate, Bitget), every trade counted, for
                                comparing spot-led vs perp-led moves later
  --quiet   don't print trades (for running hidden in the background with --csv)
              perp_trades.csv   perp taker orders >= --perp-log-min (default $100,000)
  --no-perp-volume   skip the perp feeds (flow_1m.csv perp rows and perp_trades.csv)

Binance spot is blocked for US connections (HTTP 451); it is retried every 5 minutes, so it starts
working by itself while a VPN is on. Coinbase reports the maker's side; it is flipped to the taker's.
"""
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone

import websockets

from keep_awake import keep_awake
import btcdb
from perp_monitor import BUY_SHADES, SELL_SHADES, RESET, style

HERE = os.path.dirname(os.path.abspath(__file__))
TRADES_CSV = os.path.join(HERE, "data", "spot_trades.csv")
FLOW_CSV = os.path.join(HERE, "data", "flow_1m.csv")
AGG_WINDOW = 0.15
# Gate spreads one order's fills over up to ~2 s; OKX/Bitget stragglers up to ~0.25 s (measured 2026-12-13)
PERP_WINDOW = {"Gate": 2.5, "OKX": 0.3, "Bitget": 0.3}
TOP_USD = 2_000_000

PERP_CSV = os.path.join(HERE, "data", "perp_trades.csv")

MIN_USD = 10_000.0
LOG_MIN = 10_000.0
PERP_LOG_MIN = 100_000.0
LOG = False
QUIET = False
PERP_VOLUME = True

_pending = {}   # (exch, order_key, is_buy) -> [ts_ms, qty, notional, fills]
_perp_pending = {}  # (exch, ts_ms, is_buy) -> [first_seen_s, qty, notional, fills]
_minute = {}    # (minute_ms, market, exch) -> [buy_usd, sell_usd, trades, last_px]
_written = {}   # minute keys already written -> time written (a later part, e.g. a gap fill, keeps the close)
_csv_buf = {TRADES_CSV: [], FLOW_CSV: [], PERP_CSV: []}
DB = None  # btcdb.Writer when --csv (also logs to data\btc.db)
HEADERS = {TRADES_CSV: "time_utc,exchange,side,qty,price,usd,fills\n",
           FLOW_CSV: "minute_utc,market,exchange,buy_usd,sell_usd,net_usd,trades,close\n",
           PERP_CSV: "time_utc,exchange,side,qty,price,usd,fills\n"}


def parse_args(argv):
    global MIN_USD, LOG_MIN, PERP_LOG_MIN, LOG, QUIET, PERP_VOLUME
    it = iter(argv)
    for a in it:
        flag, _, val = a.partition("=")
        flag = flag.lower().replace("_", "-")
        try:
            if flag == "--min-usd":
                MIN_USD = float((val or next(it)).replace(",", "").replace("$", ""))
            elif flag == "--log-min":
                LOG_MIN = float((val or next(it)).replace(",", "").replace("$", ""))
            elif flag == "--perp-log-min":
                PERP_LOG_MIN = float((val or next(it)).replace(",", "").replace("$", ""))
            elif flag == "--csv":
                LOG = True
            elif flag == "--quiet":
                QUIET = True
            elif flag == "--no-perp-volume":
                PERP_VOLUME = False
            elif a.upper() in ("BTC", "BTCUSDT", "BTC-USD", "BTCUSD"):
                pass
            else:
                sys.exit(f"unknown option {a}. Usage: python spot_monitor.py [--min-usd N] [--csv] [--quiet]")
        except (StopIteration, ValueError):
            sys.exit(f"{flag} needs a number, e.g. {flag} 50000")


def write_csv(path, rows):
    """Append rows; if the file is locked (opened in Excel), keep them and retry next time."""
    buf = _csv_buf[path]
    buf.extend(rows)
    if not buf:
        return
    try:
        new = not os.path.exists(path) or os.path.getsize(path) == 0
        with open(path, "a", newline="", encoding="utf-8") as fh:
            if new:
                fh.write(HEADERS[path])
            fh.writelines(buf)
        buf.clear()
    except PermissionError:
        print(f"{os.path.basename(path)} locked, {len(buf)} row(s) buffered", flush=True)


def color(usd, is_buy):
    import math
    lo, hi = math.log(max(MIN_USD, 1)), math.log(max(TOP_USD, MIN_USD * 2))
    frac = min(max((math.log(usd) - lo) / (hi - lo), 0), 1)
    return style(round(frac * (len(BUY_SHADES) - 1)), is_buy)


def show(exch, ts_ms, is_buy, qty, notional, fills):
    t = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
    if LOG and notional >= LOG_MIN:
        write_csv(TRADES_CSV, [f"{t:%Y-%m-%d %H:%M:%S}.{t.microsecond // 1000:03d},{exch},"
                               f"{'BUY' if is_buy else 'SELL'},{qty:.6f},{notional / qty:.2f},{notional:.2f},{fills}\n"])
        if DB:
            DB.add("spot_trades", (int(ts_ms), exch, "BUY" if is_buy else "SELL", round(qty, 6),
                                   round(notional / qty, 2), round(notional, 2), fills))
    if QUIET or notional < MIN_USD:
        return
    side = "BUY " if is_buy else "SELL"
    extra = f"  ({fills} fills)" if fills > 1 else ""
    bold = "\033[1m" if notional >= 1_000_000 else ""
    print(f"{bold}{color(notional, is_buy)}{t:%H:%M:%S}.{t.microsecond // 1000:03d}Z SPOT {exch:<12} "
          f"{side} {qty:>11.4f} @ {notional / qty:>11.2f}  ${notional:>12,.0f}{extra}{RESET}", flush=True)


async def flush_later(key):
    await asyncio.sleep(AGG_WINDOW)
    ts, qty, notional, fills = _pending.pop(key)
    show(key[0], ts, key[2], qty, notional, fills)


def count(market, exch, ts_ms, is_buy, usd, px):
    m = ts_ms // 60_000 * 60_000
    r = _minute.setdefault((m, market, exch), [0.0, 0.0, 0, 0.0])
    r[0 if is_buy else 1] += usd
    r[2] += 1
    r[3] = px


def spot_trade(exch, order_key, ts_ms, is_buy, qty, price):
    """One fill. Fills of the same taker order (same order key) are summed into one line."""
    if LOG:
        count("spot", exch, ts_ms, is_buy, qty * price, price)
    key = (exch, order_key, is_buy)
    if key in _pending:
        p = _pending[key]
        p[1] += qty
        p[2] += qty * price
        p[3] += 1
    else:
        _pending[key] = [ts_ms, qty, qty * price, 1]
        asyncio.get_running_loop().create_task(flush_later(key))


def perp_fill(exch, ts_ms, is_buy, qty, price):
    """One perp fill: counted in the minute totals, and grouped into taker orders (fills with the
    same exchange, timestamp and side, as perp_monitor.py does) so large orders can be logged."""
    count("perp", exch, ts_ms, is_buy, qty * price, price)
    key = (exch, ts_ms, is_buy)
    p = _perp_pending.get(key)
    if p:
        p[1] += qty
        p[2] += qty * price
        p[3] += 1
    else:
        _perp_pending[key] = [time.monotonic(), qty, qty * price, 1]


async def perp_order_writer():
    """Every 0.1 s, close orders whose first fill is older than the venue's window and log the large ones."""
    while True:
        await asyncio.sleep(0.1)
        now = time.monotonic()
        done = [k for k, p in _perp_pending.items() if p[0] <= now - PERP_WINDOW.get(k[0], AGG_WINDOW)]
        rows, dbrows = [], []
        for k in done:
            _, qty, notional, fills = _perp_pending.pop(k)
            if notional < PERP_LOG_MIN:
                continue
            exch, ts, is_buy = k
            t = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
            side = "BUY" if is_buy else "SELL"
            rows.append(f"{t:%Y-%m-%d %H:%M:%S}.{t.microsecond // 1000:03d},{exch},{side},{qty:.6f},"
                        f"{notional / qty:.2f},{notional:.2f},{fills}\n")
            dbrows.append((int(ts), exch, side, round(qty, 6), round(notional / qty, 2), round(notional, 2), fills))
        if rows:
            write_csv(PERP_CSV, rows)
            if DB:
                DB.add_many("perp_trades", dbrows)


async def flow_writer():
    """Every 10 s write the per-minute rows for minutes that have finished."""
    while True:
        await asyncio.sleep(10)
        now = int(time.time() * 1000)
        done = sorted(k for k in _minute if k[0] + 60_000 <= now - 15_000)  # 15 s grace for late fills
        rows, dbrows = [], []
        for k in done:
            b, s, n, px = _minute.pop(k)
            t = datetime.fromtimestamp(k[0] / 1000, tz=timezone.utc)
            rows.append(f"{t:%Y-%m-%d %H:%M},{k[1]},{k[2]},{b:.2f},{s:.2f},{b - s:.2f},{n},{px:.2f}\n")
            close = None if k in _written else round(px, 2)   # NULL = keep the close already stored
            dbrows.append((k[0], k[1], k[2], round(b, 2), round(s, 2), round(b - s, 2), n, close))
            _written[k] = now
        for k in [k for k, w in _written.items() if w < now - 3_600_000]:
            del _written[k]
        write_csv(FLOW_CSV, rows)
        if DB:
            DB.add_many("flow_1m", dbrows)  # also retries anything kept from a failed write


async def run_forever(name, fn, retry=3):
    blocked_said = False
    while True:
        try:
            await fn()
        except Exception as e:
            msg = repr(e)
            if "451" in msg or "403" in msg:
                if not blocked_said:
                    print(f"{name}: blocked from this connection (needs a VPN); retrying every 5 min", flush=True)
                    blocked_said = True
                await asyncio.sleep(300)
                continue
            print(f"{name} disconnected: {msg}; reconnecting in {retry}s", flush=True)
        await asyncio.sleep(retry)


async def ping_loop(ws, payload, every):
    while True:
        await asyncio.sleep(every)
        await ws.send(json.dumps(payload))


# ---------- spot feeds ----------

async def coinbase():
    async with websockets.connect("wss://ws-feed.exchange.coinbase.com", ping_interval=20, max_size=2**22) as ws:
        await ws.send(json.dumps({"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["matches"]}))
        print("coinbase connected", flush=True)
        async for raw in ws:
            d = json.loads(raw)
            if d.get("type") != "match":  # skip last_match (a replay of the previous trade)
                if d.get("type") == "error":
                    print(f"coinbase error: {d}", flush=True)
                continue
            ts = int(datetime.fromisoformat(d["time"].replace("Z", "+00:00")).timestamp() * 1000)
            # side = maker side; maker sell -> taker bought
            spot_trade("Coinbase", d["taker_order_id"], ts, d["side"] == "sell", float(d["size"]), float(d["price"]))


async def bybit_spot():
    async with websockets.connect("wss://stream.bybit.com/v5/public/spot", ping_interval=None) as ws:
        await ws.send(json.dumps({"op": "subscribe", "args": ["publicTrade.BTCUSDT"]}))
        print("bybit spot connected", flush=True)
        ka = asyncio.create_task(ping_loop(ws, {"op": "ping"}, 20))
        try:
            async for raw in ws:
                msg = json.loads(raw)
                for d in msg.get("data", []) if "topic" in msg else []:
                    spot_trade("Bybit", d["T"], d["T"], d["S"] == "Buy", float(d["v"]), float(d["p"]))
        finally:
            ka.cancel()


HL_SPOT_COIN = "@142"  # UBTC/USDC spot pair index


async def hyperliquid_spot():
    async with websockets.connect("wss://api.hyperliquid.xyz/ws", ping_interval=None) as ws:
        await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "trades", "coin": HL_SPOT_COIN}}))
        print("hyperliquid spot (UBTC) connected", flush=True)
        ka = asyncio.create_task(ping_loop(ws, {"method": "ping"}, 30))
        first = True
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("channel") != "trades" or not msg["data"]:
                    continue
                if first:  # snapshot of recent past trades
                    first = False
                    continue
                for d in msg["data"]:
                    spot_trade("Hyperliquid", d["time"], d["time"], d["side"] == "B", float(d["sz"]), float(d["px"]))
        finally:
            ka.cancel()


# ---------- Binance gap filling ----------
# Binance numbers its aggregated trades (field "a") without gaps. When the id jumps (we reconnected, or the
# stream skipped), the missing trades are fetched from the REST API and counted like live ones, so busy
# minutes are not short. Measured 2026-12-23: keepalive-ping drops during bursts had cost ~9% of Binance perp volume.
BINANCE_REST = {"perp": "https://fapi.binance.com/fapi/v1/aggTrades", "spot": "https://api.binance.com/api/v3/aggTrades"}
MAX_GAP_IDS = 200_000          # longer outages (process was down, VPN off for hours) are not filled
_last_agg = {}                 # market -> last aggregated-trade id handled
_gap_locks = {}


def binance_new_id(market, a):
    """Called for each live message. Returns False for a duplicate (already handled), else True,
    starting a background fill if ids were skipped since the previous message."""
    if a is None:
        return True
    last = _last_agg.get(market)
    if last is not None and a <= last:
        return False
    _last_agg[market] = a
    if last is not None and a > last + 1:
        asyncio.get_running_loop().create_task(binance_fill_gap(market, last + 1, a - 1))
    return True


def _get_json(url):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "btcdata-spot-monitor/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


async def binance_fill_gap(market, first, last):
    n_ids = last - first + 1
    if n_ids > MAX_GAP_IDS:
        print(f"binance {market}: gap of {n_ids:,} trades is too long to fill, skipped", flush=True)
        return
    lock = _gap_locks.setdefault(market, asyncio.Lock())
    async with lock:                       # one fill at a time per market (REST weight limits)
        fid, n, usd = first, 0, 0.0
        while fid <= last:
            try:
                rows = await asyncio.to_thread(_get_json, f"{BINANCE_REST[market]}?symbol=BTCUSDT&fromId={fid}&limit=1000")
            except Exception as e:
                print(f"binance {market}: gap fill failed at id {fid} ({n} of {n_ids} filled): {e!r}", flush=True)
                return
            if not rows:
                break
            for r in rows:
                if r["a"] > last:
                    break
                q, p = float(r["q"]), float(r["p"])
                if market == "perp":
                    perp_fill("Binance", r["T"], not r["m"], q, p)
                else:
                    spot_trade("Binance", r["T"], r["T"], not r["m"], q, p)
                n += 1
                usd += q * p
            fid = rows[-1]["a"] + 1
            if fid <= last:
                await asyncio.sleep(0.6)   # stay well under Binance's request-weight limit
        print(f"binance {market}: filled a gap of {n:,} trades (${usd / 1e6:,.1f}M) from REST", flush=True)


async def binance_spot():
    async with websockets.connect("wss://stream.binance.com:9443/ws/btcusdt@aggTrade",
                                  ping_interval=20, ping_timeout=60) as ws:
        print("binance spot connected", flush=True)
        async for raw in ws:
            d = json.loads(raw)
            if d.get("e") != "aggTrade" or not binance_new_id("spot", d.get("a")):
                continue
            spot_trade("Binance", d["T"], d["T"], not d["m"], float(d["q"]), float(d["p"]))


# ---------- perp feeds (minute volume + large orders) ----------

async def binance_perp():
    async with websockets.connect("wss://fstream.binance.com/market/stream?streams=btcusdt@aggTrade",
                                  ping_interval=20, ping_timeout=60) as ws:
        print("binance perp volume connected", flush=True)
        async for raw in ws:
            d = json.loads(raw)["data"]
            if not binance_new_id("perp", d.get("a")):
                continue
            q, p = float(d["q"]), float(d["p"])
            perp_fill("Binance", d["T"], not d["m"], q, p)


async def bybit_perp():
    async with websockets.connect("wss://stream.bybit.com/v5/public/linear", ping_interval=None) as ws:
        await ws.send(json.dumps({"op": "subscribe", "args": ["publicTrade.BTCUSDT"]}))
        print("bybit perp volume connected", flush=True)
        ka = asyncio.create_task(ping_loop(ws, {"op": "ping"}, 20))
        try:
            async for raw in ws:
                msg = json.loads(raw)
                for d in msg.get("data", []) if "topic" in msg else []:
                    q, p = float(d["v"]), float(d["p"])
                    perp_fill("Bybit", d["T"], d["S"] == "Buy", q, p)
        finally:
            ka.cancel()


async def hyperliquid_perp():
    async with websockets.connect("wss://api.hyperliquid.xyz/ws", ping_interval=None) as ws:
        await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "trades", "coin": "BTC"}}))
        print("hyperliquid perp volume connected", flush=True)
        ka = asyncio.create_task(ping_loop(ws, {"method": "ping"}, 30))
        first = True
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("channel") != "trades" or not msg["data"]:
                    continue
                if first:
                    first = False
                    continue
                for d in msg["data"]:
                    q, p = float(d["sz"]), float(d["px"])
                    perp_fill("Hyperliquid", d["time"], d["side"] == "B", q, p)
        finally:
            ka.cancel()


OKX_CT = 0.01      # BTC-USDT-SWAP contract = 0.01 BTC
GATE_CT = 0.0001   # Gate BTC_USDT contract = 0.0001 BTC


async def okx_perp():
    async with websockets.connect("wss://ws.okx.com:443/ws/v5/public", ping_interval=None) as ws:
        await ws.send(json.dumps({"op": "subscribe", "args": [{"channel": "trades", "instId": "BTC-USDT-SWAP"}]}))
        print("okx perp volume connected", flush=True)

        async def ka():
            while True:
                await asyncio.sleep(20)
                await ws.send("ping")
        t = asyncio.create_task(ka())
        try:
            async for raw in ws:
                if raw == "pong":
                    continue
                for d in json.loads(raw).get("data", []):
                    # side is the taker's side; sz in contracts
                    perp_fill("OKX", int(d["ts"]), d["side"] == "buy", float(d["sz"]) * OKX_CT, float(d["px"]))
        finally:
            t.cancel()


async def gate_perp():
    async with websockets.connect("wss://fx-ws.gateio.ws/v4/ws/usdt", ping_interval=None) as ws:
        await ws.send(json.dumps({"time": int(time.time()), "channel": "futures.trades", "event": "subscribe", "payload": ["BTC_USDT"]}))
        print("gate perp volume connected", flush=True)

        async def ka():
            while True:
                await asyncio.sleep(20)
                await ws.send(json.dumps({"time": int(time.time()), "channel": "futures.ping"}))
        t = asyncio.create_task(ka())
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("channel") != "futures.trades" or msg.get("event") != "update":
                    continue
                for d in msg.get("result") or []:
                    size = float(d["size"])  # contracts; positive = taker bought
                    perp_fill("Gate", int(d["create_time_ms"]), size > 0, abs(size) * GATE_CT, float(d["price"]))
        finally:
            t.cancel()


async def bitget_perp():
    async with websockets.connect("wss://ws.bitget.com/v2/ws/public", ping_interval=None) as ws:
        await ws.send(json.dumps({"op": "subscribe", "args": [{"instType": "USDT-FUTURES", "channel": "trade", "instId": "BTCUSDT"}]}))
        print("bitget perp volume connected", flush=True)

        async def ka():
            while True:
                await asyncio.sleep(25)
                await ws.send("ping")
        t = asyncio.create_task(ka())
        try:
            async for raw in ws:
                if raw == "pong":
                    continue
                msg = json.loads(raw)
                if msg.get("arg", {}).get("channel") != "trade" or msg.get("action") != "update":
                    continue  # skips the subscribe ack and any snapshot of recent past trades
                for d in msg["data"]:
                    perp_fill("Bitget", int(d["ts"]), d["side"] == "buy", float(d["size"]), float(d["price"]))
        finally:
            t.cancel()


async def main():
    parse_args(sys.argv[1:])
    os.system("")  # ANSI colors in the Windows console
    if not QUIET:
        n = len(BUY_SHADES)
        buys = "".join(f"{style(i, True)}  {RESET}" for i in range(n))
        sells = "".join(f"{style(i, False)}  {RESET}" for i in range(n))
        print(f"BTC spot taker orders >= ${MIN_USD:,.0f} (Coinbase BTC-USD, Bybit BTCUSDT, Hyperliquid UBTC, Binance BTCUSDT)\n"
              f"  BUY  ${MIN_USD/1e3:,.0f}k {buys} ${TOP_USD/1e6:.0f}M+\n"
              f"  SELL ${MIN_USD/1e3:,.0f}k {sells} ${TOP_USD/1e6:.0f}M+", flush=True)
    tasks = [run_forever("coinbase", coinbase), run_forever("bybit spot", bybit_spot),
             run_forever("hyperliquid spot", hyperliquid_spot), run_forever("binance spot", binance_spot)]
    if LOG:
        global DB
        DB = btcdb.Writer()
        print(f"also logging to {btcdb.DB_PATH}", flush=True)
        print(f"logging to {TRADES_CSV} (>= ${LOG_MIN:,.0f}) and {FLOW_CSV}", flush=True)
        if keep_awake():
            print("keeping PC awake while running", flush=True)
        tasks.append(flow_writer())
        if PERP_VOLUME:
            print(f"logging perp taker orders >= ${PERP_LOG_MIN:,.0f} to {PERP_CSV}", flush=True)
            tasks += [run_forever("binance perp", binance_perp), run_forever("bybit perp", bybit_perp),
                      run_forever("hyperliquid perp", hyperliquid_perp), run_forever("okx perp", okx_perp),
                      run_forever("gate perp", gate_perp), run_forever("bitget perp", bitget_perp), perp_order_writer()]
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
