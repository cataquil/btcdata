"""Stream Binance + Bybit + Hyperliquid (HLP-filled) + OKX + Gate + Bitget perp liquidations to stdout.

Usage: python liq_stream.py [SYMBOL ...] [--min-usd N] [--only binance|bybit|hyperliquid|okx|gate|bitget] [--csv FILE]
  --csv appends every printed liquidation to FILE. To watch it in Excel without locking it,
  use Data > From Text/CSV, then Query Properties > Refresh every 1 minute.
  Default symbol: BTCUSDT. Use ALL for every USDT perp (Binance all-market, every Bybit
  USDT perp, every Hyperliquid coin HLP fills). Example: python liq_stream.py BTCUSDT ETHUSDT --min-usd 10000

Notes:
- Binance pushes at most one liquidation per symbol per 1000 ms (undercounts in cascades).
- Bybit allLiquidation pushes every liquidation, batched about every 500 ms.
- OKX: at most one order per contract per second (undercounts, like Binance).
- Gate: every liquidation, batched per contract each second.
- Bitget: once a second, reportedly only the largest long and short per symbol (undercounts).
- These are executed liquidations, not resting liquidation levels.
"""
import asyncio
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import websockets

from keep_awake import keep_awake
import btcdb

BINANCE = "wss://fstream.binance.com"
BYBIT = "wss://stream.bybit.com/v5/public/linear"


CSV_PATH = None
CSV_HEADER = "time_utc,exchange,symbol,liquidated,qty,price,usd\n"
_csv_pending = []
DB = None  # btcdb.Writer, on when --csv is used (also logs to data\btc.db)


def parse_args(argv):
    global CSV_PATH
    symbols, min_usd, only = [], 0.0, None
    it = iter(argv)
    for a in it:
        if a == "--min-usd":
            min_usd = float(next(it))
        elif a == "--only":
            only = next(it).lower()
        elif a == "--csv":
            CSV_PATH = next(it)
        else:
            symbols.append(a.upper())
    return symbols or ["BTCUSDT"], min_usd, only


def write_csv(row):
    """Append a row; if the file is locked (e.g. opened directly in Excel), keep it and retry next time."""
    _csv_pending.append(row)
    try:
        new = not os.path.exists(CSV_PATH) or os.path.getsize(CSV_PATH) == 0
        with open(CSV_PATH, "a", newline="", encoding="utf-8") as fh:
            if new:
                fh.write(CSV_HEADER)
            fh.writelines(_csv_pending)
        _csv_pending.clear()
    except PermissionError:
        print(f"csv locked, {len(_csv_pending)} row(s) buffered - close it in Excel or use Data > From Text/CSV", flush=True)


def emit(exch, ts_ms, symbol, is_long, qty, price, min_usd):
    usd = qty * price
    if usd < min_usd:
        return
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
    side = "LONG  liq" if is_long else "SHORT liq"
    print(f"{dt:%H:%M:%S}Z {exch:<8} {symbol:<10} {side}  {qty:>11.4f} @ {price:>11.2f}  ${usd:>12,.0f}", flush=True)
    if CSV_PATH:
        write_csv(f"{dt:%Y-%m-%d %H:%M:%S},{exch},{symbol},{'LONG' if is_long else 'SHORT'},{qty},{price},{usd:.2f}\n")
    if DB:
        DB.add("liquidations", (int(ts_ms), exch, symbol, "LONG" if is_long else "SHORT", qty, price, round(usd, 2)))


async def run_forever(name, coro_fn):
    while True:
        try:
            await coro_fn()
        except Exception as e:
            print(f"{name} disconnected: {e!r}; reconnecting in 3s", flush=True)
        await asyncio.sleep(3)


def all_mode(symbols):
    return symbols == ["ALL"]


def bybit_all_symbols():
    """Candidate Bybit USDT perps. Bybit/Binance REST is geo-blocked here, so build the list
    from Hyperliquid's coin list; Bybit just rejects candidates that don't exist. Symbols seen
    in Binance's all-market stream are added on the fly (see BYBIT_NEW)."""
    req = urllib.request.Request(HYPERLIQUID_INFO, data=json.dumps({"type": "meta"}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        uni = json.loads(r.read().decode("utf-8"))["universe"]
    out = []
    for u in uni:
        c = u["name"]
        if c.startswith("k") and c[1:].isupper():  # kPEPE -> 1000PEPEUSDT / PEPE1000USDT
            out += [f"1000{c[1:]}USDT", f"{c[1:]}1000USDT"]
        else:
            out.append(f"{c.upper()}USDT")
    return out


HYPERLIQUID_INFO = "https://api.hyperliquid.xyz/info"
BYBIT_NEW = asyncio.Queue()   # symbols seen on Binance, to subscribe on Bybit in ALL mode
_bybit_tried = set()


async def binance(symbols, min_usd):
    # Binance's legacy /ws and /stream paths now return no data; market streams live under /market.
    if all_mode(symbols):
        url = f"{BINANCE}/market/ws/!forceOrder@arr"
    else:
        url = f"{BINANCE}/market/stream?streams=" + "/".join(f"{s.lower()}@forceOrder" for s in symbols)
    async with websockets.connect(url, ping_interval=20) as ws:
        print("binance connected" + (" (all symbols)" if all_mode(symbols) else ""), flush=True)
        async for raw in ws:
            msg = json.loads(raw)
            o = msg.get("data", msg)["o"]
            price = float(o["ap"]) or float(o["p"])
            qty = float(o["z"]) or float(o["q"])
            # Order side SELL = a long position was force-closed.
            emit("Binance", o["T"], o["s"], o["S"] == "SELL", qty, price, min_usd)
            if all_mode(symbols) and o["s"] not in _bybit_tried:
                _bybit_tried.add(o["s"])
                BYBIT_NEW.put_nowait(o["s"])


async def bybit(symbols, min_usd):
    all_ = all_mode(symbols)
    subs = await asyncio.to_thread(bybit_all_symbols) if all_ else symbols
    if all_:  # keep symbols added from Binance on earlier connections
        subs = sorted(set(subs) | _bybit_tried)
    ok = set()
    async with websockets.connect(BYBIT, ping_interval=None) as ws:
        # one topic per request so a nonexistent symbol only fails itself
        for s in subs:
            _bybit_tried.add(s)
            await ws.send(json.dumps({"op": "subscribe", "req_id": s, "args": [f"allLiquidation.{s}"]}))
        print(f"bybit connected ({len(subs)} symbols requested)", flush=True)

        async def keepalive():
            while True:
                await asyncio.sleep(20)
                await ws.send(json.dumps({"op": "ping"}))

        async def add_new():
            while True:
                s = await BYBIT_NEW.get()
                await ws.send(json.dumps({"op": "subscribe", "req_id": s, "args": [f"allLiquidation.{s}"]}))

        ka = asyncio.create_task(keepalive())
        an = asyncio.create_task(add_new()) if all_ else None
        reported = False
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if "op" in msg:  # subscribe ack / pong
                    if msg.get("op") == "subscribe":
                        if msg.get("success"):
                            ok.add(msg.get("req_id"))
                        elif not all_:
                            print(f"bybit subscribe failed: {msg}", flush=True)
                    continue
                if all_ and not reported:
                    print(f"bybit: {len(ok)} symbols subscribed", flush=True)
                    reported = True
                for d in msg.get("data", []):
                    # allLiquidation: S == "Buy" means a long position was liquidated.
                    emit("Bybit", d["T"], d["s"], d["S"] == "Buy", float(d["v"]), float(d["p"]), min_usd)
        finally:
            ka.cancel()
            if an:
                an.cancel()


HYPERLIQUID ="wss://api.hyperliquid.xyz/ws"
# HLP parent vault + its sub-vaults (from info API vaultDetails). These take over
# backstop liquidations, and sometimes fill order-book ("market") liquidations too.
# Hyperliquid has no public all-market liquidation feed, so this is a partial view.
HLP_ACCOUNTS = [
    "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303",
    "0x010461c14e146ac35fe42271bdc1134ee31c703a",
    "0x2e3d94f0562703b25c83308a05046ddaf9a8dd14",
    "0x2ed5c4484ea3ff8b57d5f2fb152a40d9f2b68308",
    "0x31ca8395cf837de08b24da3f660e77761dfb974b",
    "0x469f690213c467c39a23efacfd2816896009d7d8",
    "0x5e177e5e39c0f4e421f5865a6d8beed8d921cb70",
    "0xb0a55f13d22f66e6d495ac98113841b2326e9540",
]


def hl_coin(symbol):
    for q in ("USDT", "USDC", "USD"):
        if symbol.endswith(q):
            return symbol[: -len(q)]
    return symbol


async def hyperliquid(symbols, min_usd):
    coins = None if all_mode(symbols) else {hl_coin(s) for s in symbols}
    seen = set()
    async with websockets.connect(HYPERLIQUID, ping_interval=None) as ws:
        for a in HLP_ACCOUNTS:
            await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "userFills", "user": a}}))
        print("hyperliquid connected (HLP liquidator accounts)", flush=True)

        async def keepalive():
            while True:
                await asyncio.sleep(30)
                await ws.send(json.dumps({"method": "ping"}))

        ka = asyncio.create_task(keepalive())
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("channel") != "userFills":
                    continue
                data = msg["data"]
                if data.get("isSnapshot"):  # history sent on subscribe
                    continue
                for f in data.get("fills", []):
                    liq = f.get("liquidation")
                    if not liq or (coins is not None and f["coin"] not in coins) or f["tid"] in seen:
                        continue
                    seen.add(f["tid"])
                    # HLP is the counterparty: HLP buying (B) means a long was liquidated.
                    tag = "HL-" + ("bkstp" if liq.get("method") == "backstop" else "mkt")
                    emit(tag, f["time"], f["coin"], f["side"] == "B", float(f["sz"]), float(f["px"]), min_usd)
        finally:
            ka.cancel()


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "liq_stream"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


async def ping_every(ws, payload, secs):
    while True:
        await asyncio.sleep(secs)
        await ws.send(payload() if callable(payload) else payload)


OKX = "wss://ws.okx.com:443/ws/v5/public"
OKX_START_MS = int(time.time() * 1000) - 5000
_okx_seen = set()


async def okx(symbols, min_usd):
    # liquidation-orders pushes every swap; OKX sends at most one order per contract per
    # second, so like Binance it undercounts in cascades. sz is in contracts.
    inst = (await asyncio.to_thread(get_json, "https://www.okx.com/api/v5/public/instruments?instType=SWAP"))["data"]
    ct = {i["instId"]: (float(i["ctVal"]), i["ctType"]) for i in inst}
    want = None if all_mode(symbols) else {f"{hl_coin(s)}-USDT-SWAP" for s in symbols}
    async with websockets.connect(OKX, ping_interval=None) as ws:
        await ws.send(json.dumps({"op": "subscribe", "args": [{"channel": "liquidation-orders", "instType": "SWAP"}]}))
        print("okx connected", flush=True)
        ka = asyncio.create_task(ping_every(ws, "ping", 20))
        try:
            async for raw in ws:
                if raw == "pong":
                    continue
                for d in json.loads(raw).get("data", []):
                    iid = d.get("instId")
                    if (want is not None and iid not in want) or iid not in ct:
                        continue
                    val, kind = ct[iid]
                    for x in d.get("details", []):
                        # OKX replays about the last hour on every (re)connect: skip anything from
                        # before this process started, and anything already logged.
                        key = (iid, x["ts"], x["side"], x["sz"], x["bkPx"])
                        if int(x["ts"]) < OKX_START_MS or key in _okx_seen:
                            continue
                        _okx_seen.add(key)
                        if len(_okx_seen) > 50000:
                            _okx_seen.clear()
                        px, sz = float(x["bkPx"]), float(x["sz"])
                        qty = sz * val if kind == "linear" else sz * val / px  # inverse: ctVal is USD
                        is_long = x["posSide"] == "long" or (x["posSide"] == "net" and x["side"] == "sell")
                        emit("OKX", int(x["ts"]), iid.replace("-SWAP", "").replace("-", ""), is_long, qty, px, min_usd)
        finally:
            ka.cancel()


GATE = "wss://fx-ws.gateio.ws/v4/ws/usdt"
GATE_LONG_IF_NEGATIVE = True  # size < 0 = forced sell = a long liquidated (checked against mark price)


async def gate(symbols, min_usd):
    # futures.public_liquidates: every liquidation, batched per contract each second. size in contracts.
    payload = ["!all"] if all_mode(symbols) else [f"{hl_coin(s)}_USDT" for s in symbols]
    base = "https://api.gateio.ws/api/v4/futures/usdt/contracts"
    if all_mode(symbols):  # the full list is ~1.3 MB and can take a minute
        cons = await asyncio.to_thread(get_json, base)
    else:
        cons = [await asyncio.to_thread(get_json, f"{base}/{c}") for c in payload]
    mult = {c["name"]: float(c["quanto_multiplier"]) for c in cons}
    async with websockets.connect(GATE, ping_interval=None) as ws:
        await ws.send(json.dumps({"time": int(time.time()), "channel": "futures.public_liquidates",
                                  "event": "subscribe", "payload": payload}))
        print("gate connected", flush=True)
        ka = asyncio.create_task(ping_every(ws, lambda: json.dumps({"time": int(time.time()), "channel": "futures.ping"}), 20))
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("channel") != "futures.public_liquidates":
                    continue
                if msg.get("event") == "subscribe":
                    if (msg.get("result") or {}).get("status") != "success":
                        print(f"gate subscribe failed: {msg}", flush=True)
                    continue
                if msg.get("event") != "update":
                    continue
                for x in msg.get("result") or []:
                    c, size = x["contract"], float(x["size"])
                    emit("Gate", int(x["time"]), c.replace("_", ""), (size < 0) == GATE_LONG_IF_NEGATIVE,
                         abs(size) * mult.get(c, 1.0), float(x["price"]), min_usd)
        finally:
            ka.cancel()


BITGET = "wss://ws.bitget.com/v3/ws/public"
BITGET_LONG_SIDE = "buy"  # buy = a long liquidated: checked 2026-12-13, buys print below mark during a dip


async def bitget(symbols, min_usd):
    # UTA public liquidation channel. Pushed once a second, reportedly only the largest long and
    # short liquidation per symbol, so it undercounts. amount is in USDT.
    args = ([{"instType": "usdt-futures", "topic": "liquidation"}] if all_mode(symbols)
            else [{"instType": "usdt-futures", "topic": "liquidation", "symbol": s} for s in symbols])
    async with websockets.connect(BITGET, ping_interval=None) as ws:
        await ws.send(json.dumps({"op": "subscribe", "args": args}))
        print("bitget connected", flush=True)
        ka = asyncio.create_task(ping_every(ws, "ping", 25))
        try:
            async for raw in ws:
                if raw == "pong":
                    continue
                msg = json.loads(raw)
                if msg.get("event") == "error":
                    print(f"bitget error: {msg}", flush=True)
                    continue
                for x in msg.get("data") or []:
                    px = float(x.get("price") or 0)
                    if "side" not in x or px <= 0:
                        continue
                    emit("Bitget", int(x["ts"]), x["symbol"], x["side"] == BITGET_LONG_SIDE,
                         float(x["amount"]) / px, px, min_usd)
        finally:
            ka.cancel()


async def main():
    global DB
    symbols, min_usd, only = parse_args(sys.argv[1:])
    if CSV_PATH:
        DB = btcdb.Writer()
        print(f"also logging to {btcdb.DB_PATH}", flush=True)
    print(f"streaming {','.join(symbols)} liquidations (min ${min_usd:,.0f})"
          + (f", logging to {os.path.abspath(CSV_PATH)}" if CSV_PATH else ""), flush=True)
    if keep_awake():
        print("keeping PC and screen awake while running", flush=True)
    tasks = []
    if only in (None, "binance"):
        tasks.append(run_forever("binance", lambda: binance(symbols, min_usd)))
    if only in (None, "bybit"):
        tasks.append(run_forever("bybit", lambda: bybit(symbols, min_usd)))
    if only in (None, "hyperliquid"):
        tasks.append(run_forever("hyperliquid", lambda: hyperliquid(symbols, min_usd)))
    if only in (None, "okx"):
        tasks.append(run_forever("okx", lambda: okx(symbols, min_usd)))
    if only in (None, "gate"):
        tasks.append(run_forever("gate", lambda: gate(symbols, min_usd)))
    if only in (None, "bitget"):
        tasks.append(run_forever("bitget", lambda: bitget(symbols, min_usd)))
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
