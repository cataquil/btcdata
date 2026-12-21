"""Stream large perp trades from Binance, Bybit, Hyperliquid, OKX, Gate and Bitget to the terminal, color coded by size.

Usage: python perp_monitor.py [SYMBOL ...] [--min-usd N] [--no-agg]
  Default: BTCUSDT, trades >= $10,000. Example: python perp_monitor.py BTCUSDT ETHUSDT --min-usd 50000

Fills from the same taker order (same exchange, timestamp and side) are summed into one line,
since a big market order sweeps several price levels. --no-agg prints raw fills instead.
Each line gets a background color: buys light to dark green, sells light to dark red,
darker = bigger (darkest at $2M+). No logging.
"""
import asyncio
import json
import time
import math
import os
import sys
from datetime import datetime, timezone

import websockets

BINANCE = "wss://fstream.binance.com/market/stream?streams="  # legacy /stream sends nothing
BYBIT = "wss://stream.bybit.com/v5/public/linear"
HYPERLIQUID = "wss://api.hyperliquid.xyz/ws"

# 256-color ANSI background shades, light (small) -> dark (large)
BUY_SHADES = [194, 157, 120, 114, 77, 71, 34, 28, 22]
SELL_SHADES = [224, 217, 210, 203, 167, 160, 124, 88, 52]
DARK_TEXT_STEPS = 4  # the lightest shades get black text, the rest white
TOP_USD = 2_000_000  # this size and up gets the darkest shade
RESET = "\033[0m"
AGG_WINDOW = 0.15  # seconds to wait for more fills of the same taker order
# Gate spreads one order's fills over up to ~2 s; OKX/Bitget stragglers up to ~0.25 s (measured 2026-12-13)
PERP_WINDOW = {"Gate": 2.5, "OKX": 0.3, "Bitget": 0.3}

MIN_USD = 10_000.0
AGGREGATE = True
_pending = {}  # (exch, symbol, ts_ms, is_buy) -> [qty, notional, fills]


def parse_args(argv):
    global MIN_USD, AGGREGATE
    symbols = []
    it = iter(argv)
    for a in it:
        flag, _, val = a.partition("=")
        flag = flag.lower().replace("_", "-")
        if flag == "--min-usd":
            try:
                MIN_USD = float((val or next(it)).replace(",", "").replace("$", ""))
            except (StopIteration, ValueError):
                sys.exit("--min-usd needs a number, e.g. --min-usd 50000")
        elif flag == "--no-agg":
            AGGREGATE = False
        elif a.startswith("-"):
            sys.exit(f"unknown option {a}. Usage: python perp_monitor.py [SYMBOL ...] [--min-usd N] [--no-agg]")
        elif not a.replace("-", "").replace(".", "").replace(":", "").isalnum() or a.isdigit():
            sys.exit(f"{a!r} doesn't look like a symbol (expected something like BTCUSDT)")
        else:
            s = a.upper().split(":")[-1]  # TradingView style: BINANCE:BTCUSDT.P
            if s.endswith(".P"):
                s = s[:-2]
            # BTC / BTCUSD / BTCUSDC -> BTCUSDT: the USDT perps are what Binance and Bybit's linear feeds carry
            if s.endswith("USDC"):
                s = s[:-4] + "USDT"
            elif s.endswith("USD"):
                s = s[:-3] + "USDT"
            elif not s.endswith("USDT"):
                s += "USDT"
            if s not in symbols:
                symbols.append(s)
    return symbols or ["BTCUSDT"]


def style(step, is_buy):
    bg = (BUY_SHADES if is_buy else SELL_SHADES)[step]
    fg = 16 if step < DARK_TEXT_STEPS else 231  # black / white
    return f"\033[48;5;{bg}m\033[38;5;{fg}m"


def color(usd, is_buy):
    lo, hi = math.log(max(MIN_USD, 1)), math.log(max(TOP_USD, MIN_USD * 2))
    frac = min(max((math.log(usd) - lo) / (hi - lo), 0), 1)
    return style(round(frac * (len(BUY_SHADES) - 1)), is_buy)


def show(exch, symbol, ts_ms, is_buy, qty, notional, fills):
    if notional < MIN_USD:
        return
    t = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
    side = "BUY " if is_buy else "SELL"
    px = notional / qty
    extra = f"  ({fills} fills)" if fills > 1 else ""
    bold = "\033[1m" if notional >= 1_000_000 else ""
    print(f"{bold}{color(notional, is_buy)}{t:%H:%M:%S}.{t.microsecond // 1000:03d}Z "
          f"{exch:<11} {symbol:<9} {side} {qty:>11.4f} @ {px:>11.2f}  ${notional:>12,.0f}{extra}{RESET}",
          flush=True)


async def flush_later(key):
    await asyncio.sleep(PERP_WINDOW.get(key[0], AGG_WINDOW))
    qty, notional, fills = _pending.pop(key)
    show(*key, qty, notional, fills)


def trade(exch, symbol, ts_ms, is_buy, qty, price):
    if not AGGREGATE:
        show(exch, symbol, ts_ms, is_buy, qty, qty * price, 1)
        return
    key = (exch, symbol, ts_ms, is_buy)
    if key in _pending:
        p = _pending[key]
        p[0] += qty
        p[1] += qty * price
        p[2] += 1
    else:
        _pending[key] = [qty, qty * price, 1]
        asyncio.get_running_loop().create_task(flush_later(key))


async def run_forever(name, fn):
    while True:
        try:
            await fn()
        except Exception as e:
            print(f"{name} disconnected: {e!r}; reconnecting in 3s", flush=True)
        await asyncio.sleep(3)


async def binance(symbols):
    url = BINANCE + "/".join(f"{s.lower()}@aggTrade" for s in symbols)
    async with websockets.connect(url, ping_interval=20) as ws:
        print("binance connected", flush=True)
        async for raw in ws:
            d = json.loads(raw)["data"]
            # m = buyer is maker, so the taker (aggressor) sold
            trade("Binance", d["s"], d["T"], not d["m"], float(d["q"]), float(d["p"]))


async def bybit(symbols):
    async with websockets.connect(BYBIT, ping_interval=None) as ws:
        await ws.send(json.dumps({"op": "subscribe", "args": [f"publicTrade.{s}" for s in symbols]}))
        print("bybit connected", flush=True)

        async def keepalive():
            while True:
                await asyncio.sleep(20)
                await ws.send(json.dumps({"op": "ping"}))

        ka = asyncio.create_task(keepalive())
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("op") == "subscribe" and not msg.get("success"):
                    print(f"bybit subscribe failed: {msg}", flush=True)
                for d in msg.get("data", []) if "topic" in msg else []:
                    # S = taker side
                    trade("Bybit", d["s"], d["T"], d["S"] == "Buy", float(d["v"]), float(d["p"]))
        finally:
            ka.cancel()


def hl_coin(symbol):
    for q in ("USDT", "USDC", "USD"):
        if symbol.endswith(q):
            return symbol[: -len(q)]
    return symbol


async def hyperliquid(symbols):
    async with websockets.connect(HYPERLIQUID, ping_interval=None) as ws:
        for s in symbols:
            await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "trades", "coin": hl_coin(s)}}))
        print("hyperliquid connected", flush=True)

        async def keepalive():
            while True:
                await asyncio.sleep(30)
                await ws.send(json.dumps({"method": "ping"}))

        ka = asyncio.create_task(keepalive())
        skipped = set()  # first message per coin is a snapshot of recent past trades
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("channel") != "trades" or not msg["data"]:
                    continue
                coin = msg["data"][0]["coin"]
                if coin not in skipped:
                    skipped.add(coin)
                    continue
                for d in msg["data"]:
                    # side = taker side: B = buy, A = sell
                    trade("Hyperliquid", d["coin"], d["time"], d["side"] == "B", float(d["sz"]), float(d["px"]))
        finally:
            ka.cancel()


def get_json(url):
    import urllib.request
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "perp_monitor"}), timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


async def ping_every(ws, payload, secs):
    while True:
        await asyncio.sleep(secs)
        await ws.send(payload() if callable(payload) else payload)


async def okx(symbols):
    ids = {f"{hl_coin(s)}-USDT-SWAP": s for s in symbols}
    inst = (await asyncio.to_thread(get_json, "https://www.okx.com/api/v5/public/instruments?instType=SWAP"))["data"]
    ct = {i["instId"]: float(i["ctVal"]) for i in inst if i["instId"] in ids}
    async with websockets.connect("wss://ws.okx.com:443/ws/v5/public", ping_interval=None) as ws:
        await ws.send(json.dumps({"op": "subscribe", "args": [{"channel": "trades", "instId": i} for i in ct]}))
        print("okx connected", flush=True)
        ka = asyncio.create_task(ping_every(ws, "ping", 20))
        try:
            async for raw in ws:
                if raw == "pong":
                    continue
                for d in json.loads(raw).get("data", []):
                    # side = taker side; sz in contracts
                    trade("OKX", ids[d["instId"]], int(d["ts"]), d["side"] == "buy",
                          float(d["sz"]) * ct[d["instId"]], float(d["px"]))
        finally:
            ka.cancel()


async def gate(symbols):
    names = {f"{hl_coin(s)}_USDT": s for s in symbols}
    mult = {c: float((await asyncio.to_thread(get_json, f"https://api.gateio.ws/api/v4/futures/usdt/contracts/{c}"))["quanto_multiplier"])
            for c in names}
    async with websockets.connect("wss://fx-ws.gateio.ws/v4/ws/usdt", ping_interval=None) as ws:
        await ws.send(json.dumps({"time": int(time.time()), "channel": "futures.trades", "event": "subscribe", "payload": list(names)}))
        print("gate connected", flush=True)
        ka = asyncio.create_task(ping_every(ws, lambda: json.dumps({"time": int(time.time()), "channel": "futures.ping"}), 20))
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("channel") != "futures.trades" or msg.get("event") != "update":
                    continue
                for d in msg.get("result") or []:
                    size = float(d["size"])  # contracts; positive = taker bought
                    trade("Gate", names[d["contract"]], int(d["create_time_ms"]), size > 0,
                          abs(size) * mult[d["contract"]], float(d["price"]))
        finally:
            ka.cancel()


async def bitget(symbols):
    async with websockets.connect("wss://ws.bitget.com/v2/ws/public", ping_interval=None) as ws:
        await ws.send(json.dumps({"op": "subscribe", "args": [{"instType": "USDT-FUTURES", "channel": "trade", "instId": s} for s in symbols]}))
        print("bitget connected", flush=True)
        ka = asyncio.create_task(ping_every(ws, "ping", 25))
        try:
            async for raw in ws:
                if raw == "pong":
                    continue
                msg = json.loads(raw)
                if msg.get("arg", {}).get("channel") != "trade" or msg.get("action") != "update":
                    continue
                for d in msg["data"]:
                    # side = taker side; size in coin
                    trade("Bitget", msg["arg"]["instId"], int(d["ts"]), d["side"] == "buy", float(d["size"]), float(d["price"]))
        finally:
            ka.cancel()


async def main():
    symbols = parse_args(sys.argv[1:])
    os.system("")  # turn on ANSI colors in the Windows console
    n = len(BUY_SHADES)
    buys = "".join(f"{style(i, True)}  {RESET}" for i in range(n))
    sells = "".join(f"{style(i, False)}  {RESET}" for i in range(n))
    print(f"trades >= ${MIN_USD:,.0f} on {', '.join(symbols)}\n"
          f"  BUY  ${MIN_USD/1e3:,.0f}k {buys} ${TOP_USD/1e6:.0f}M+\n"
          f"  SELL ${MIN_USD/1e3:,.0f}k {sells} ${TOP_USD/1e6:.0f}M+", flush=True)
    await asyncio.gather(
        run_forever("binance", lambda: binance(symbols)),
        run_forever("bybit", lambda: bybit(symbols)),
        run_forever("hyperliquid", lambda: hyperliquid(symbols)),
        run_forever("okx", lambda: okx(symbols)),
        run_forever("gate", lambda: gate(symbols)),
        run_forever("bitget", lambda: bitget(symbols)),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
