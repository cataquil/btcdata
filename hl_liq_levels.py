"""Hyperliquid liquidation-level map built from real wallet positions.

Polls wallets' open positions (with their exact liquidation prices) and aggregates
them into a price-bucketed map of long liquidations below price and short
liquidations above it. Coverage = only the wallets we scan, not all of Hyperliquid.

Wallet sources:
  - Hyperliquid leaderboard, accounts with value >= --min-av
  - addresses seen in the coin's public trades stream (trades >= --min-trade-usd)

Usage:
  python hl_liq_levels.py [--coin BTC] [--min-av 100000] [--bucket 250] [--range-pct 15]
                          [--at-risk-pct 5] [--rps 6] [--cycle 300] [--no-trades]

Outputs (in this folder, overwritten every cycle; load in Excel via Data > From Text/CSV):
  hl_<coin>_levels.csv   bucket_low,bucket_high,side,liq_usd,wallets,dist_pct
  hl_<coin>_at_risk.csv  wallets within --at-risk-pct of their liquidation price
  hl_<coin>_positions.csv every tracked position
State: hl_wallets.json (wallet universe + scan times, so restarts resume).
"""
import argparse
import asyncio
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

import websockets

from keep_awake import keep_awake
import btcdb

DB = btcdb.Writer()   # each report also goes to data\btc.db (hl_levels, hl_summary)
INFO = "https://api.hyperliquid.xyz/info"
LEADERBOARD = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
WS = "wss://api.hyperliquid.xyz/ws"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")   # state + CSVs
STATE = os.path.join(DATA, "hl_wallets.json")

LEADERBOARD_REFRESH = 6 * 3600   # re-pull leaderboard every 6h
NON_HOLDER_RECHECK = 2 * 3600    # wallets without a position: recheck every 2h
POSITION_MAX_AGE = 3 * 3600      # drop positions not refreshed for this long
STALL_RESTART = 600              # no successful scan for this long -> restart the process

socket.setdefaulttimeout(60)  # a hung connect/read must not block a worker thread forever


def log(msg):
    print(f"{datetime.now(timezone.utc):%H:%M:%S}Z {msg}", flush=True)


def http_json(url, payload=None, timeout=30):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


class Tracker:
    def __init__(self, a):
        self.a = a
        self.coin = a.coin.upper()
        self.wallets = {}    # addr -> {"src": "lb"|"trades", "av": float, "scanned": ts, "holder": bool}
        self.positions = {}  # addr -> position dict
        self.lb_loaded = 0
        self.scans = 0
        self.last_ok = time.time()
        self.load_state()

    # ---------- state ----------
    def load_state(self):
        try:
            with open(STATE, encoding="utf-8") as fh:
                s = json.load(fh)
            self.wallets = s.get("wallets", {})
            self.lb_loaded = s.get("lb_loaded", 0)
            # positions found before a restart, so reports stay complete while the rescan runs
            # (anything older than POSITION_MAX_AGE is dropped at the next report)
            self.positions = s.get("positions", {})
            log(f"resumed {len(self.wallets)} wallets and {len(self.positions)} positions from {os.path.basename(STATE)}")
        except FileNotFoundError:
            pass

    def save_state(self):
        tmp = STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"wallets": self.wallets, "lb_loaded": self.lb_loaded, "positions": self.positions}, fh)
        os.replace(tmp, STATE)

    def add(self, addr, src, av=0.0):
        addr = addr.lower()
        w = self.wallets.get(addr)
        if w is None:
            self.wallets[addr] = {"src": src, "av": av, "scanned": 0, "holder": False}
            return True
        if av:
            w["av"] = av
        return False

    # ---------- sources ----------
    async def refresh_leaderboard(self):
        if time.time() - self.lb_loaded < LEADERBOARD_REFRESH:
            return
        log("downloading leaderboard ...")
        try:
            d = await asyncio.to_thread(http_json, LEADERBOARD, None, 120)
        except Exception as e:
            log(f"leaderboard failed: {e!r}")
            return
        new = 0
        for r in d.get("leaderboardRows", []):
            av = float(r.get("accountValue") or 0)
            if av >= self.a.min_av:
                new += self.add(r["ethAddress"], "lb", av)
        self.lb_loaded = time.time()
        log(f"leaderboard: {new} new wallets (>= ${self.a.min_av:,.0f}), universe {len(self.wallets)}")

    async def trades_listener(self):
        while True:
            try:
                async with websockets.connect(WS, ping_interval=None) as ws:
                    await ws.send(json.dumps({"method": "subscribe",
                                              "subscription": {"type": "trades", "coin": self.coin}}))
                    log(f"trades stream connected ({self.coin}), collecting addresses")
                    last_ping = time.time()
                    async for raw in ws:
                        if time.time() - last_ping > 30:
                            await ws.send(json.dumps({"method": "ping"}))
                            last_ping = time.time()
                        m = json.loads(raw)
                        if m.get("channel") != "trades":
                            continue
                        for t in m["data"]:
                            if float(t["px"]) * float(t["sz"]) >= self.a.min_trade_usd:
                                for u in t.get("users", []):
                                    self.add(u, "trades")
            except Exception as e:
                log(f"trades stream dropped: {e!r}; reconnecting")
                await asyncio.sleep(5)

    # ---------- scanning ----------
    def next_batch(self, n):
        now = time.time()
        holders, new_trades, new_lb, stale = [], [], [], []
        for addr, w in self.wallets.items():
            age = now - w["scanned"]
            if w["holder"]:
                if age >= self.a.cycle:
                    holders.append((w["scanned"], addr))
            elif w["scanned"] == 0:
                (new_trades if w["src"] == "trades" else new_lb).append((-w["av"], addr))
            elif age >= NON_HOLDER_RECHECK:
                stale.append((w["scanned"], addr))
        out = []
        for group in (holders, new_trades, new_lb, stale):
            group.sort()
            out.extend(a for _, a in group)
            if len(out) >= n:
                break
        return out[:n]

    def scan_one(self, addr):
        d = http_json(INFO, {"type": "clearinghouseState", "user": addr})
        w = self.wallets[addr]
        w["scanned"] = time.time()
        acct = float(d.get("marginSummary", {}).get("accountValue") or 0)
        if acct:
            w["av"] = acct
        pos = None
        for p in d.get("assetPositions", []):
            q = p["position"]
            if q["coin"] == self.coin and float(q["szi"]) != 0:
                pos = q
                break
        w["holder"] = pos is not None
        if pos is None:
            self.positions.pop(addr, None)
            return
        szi = float(pos["szi"])
        lev = pos.get("leverage") or {}
        self.positions[addr] = {
            "side": "LONG" if szi > 0 else "SHORT",
            "size": abs(szi),
            "entry": float(pos["entryPx"]),
            "liq": float(pos["liquidationPx"]) if pos.get("liquidationPx") else None,
            "value": float(pos["positionValue"]),
            "lev": f'{lev.get("type", "?")} {lev.get("value", "?")}x',
            "acct": acct,
            "ts": w["scanned"],
        }

    async def scanner(self):
        interval = 1.0 / self.a.rps
        while True:
            batch = self.next_batch(50)
            if not batch:
                await asyncio.sleep(5)
                continue
            for addr in batch:
                t0 = time.time()
                try:
                    await asyncio.wait_for(asyncio.to_thread(self.scan_one, addr), 90)
                    self.scans += 1
                    self.last_ok = time.time()
                except urllib.error.HTTPError as e:
                    if e.code == 429:
                        log("rate limited (429), backing off 30s")
                        await asyncio.sleep(30)
                    else:
                        log(f"scan {addr[:10]} failed: HTTP {e.code}")
                except Exception as e:
                    log(f"scan {addr[:10]} failed: {e!r}")
                await asyncio.sleep(max(0.0, interval - (time.time() - t0)))

    # ---------- output ----------
    def write_csv(self, name, header, rows):
        path = os.path.join(DATA, name)
        tmp = path + ".tmp"
        with open(tmp, "w", newline="", encoding="utf-8") as fh:
            fh.write(header + "\n")
            fh.writelines(",".join(str(x) for x in r) + "\n" for r in rows)
        try:
            os.replace(tmp, path)
        except PermissionError:
            log(f"{name} is locked (open in Excel?) - use Data > From Text/CSV instead; skipped this cycle")
            os.remove(tmp)

    async def reporter(self):
        await asyncio.sleep(60)
        while True:
            try:
                await self.report()
            except Exception as e:
                log(f"report failed: {e!r}")
            await asyncio.sleep(self.a.cycle)

    async def report(self):
        mid = float((await asyncio.wait_for(asyncio.to_thread(http_json, INFO, {"type": "allMids"}), 90))[self.coin])
        now = time.time()
        for addr in [a for a, p in self.positions.items() if now - p["ts"] > POSITION_MAX_AGE]:
            del self.positions[addr]

        b = self.a.bucket
        lo, hi = mid * (1 - self.a.range_pct / 100), mid * (1 + self.a.range_pct / 100)
        buckets = {}  # (bucket_low, side) -> [usd, wallets]
        no_liq = {"LONG": 0.0, "SHORT": 0.0}
        at_risk = []
        for addr, p in self.positions.items():
            if p["liq"] is None:
                no_liq[p["side"]] += p["value"]
                continue
            usd = p["size"] * p["liq"]
            dist = (p["liq"] - mid) / mid * 100
            if abs(dist) <= self.a.at_risk_pct:
                at_risk.append((abs(dist), addr, p, usd, dist))
            if lo <= p["liq"] <= hi:
                k = (int(p["liq"] // b) * b, p["side"])
                e = buckets.setdefault(k, [0.0, 0])
                e[0] += usd
                e[1] += 1

        lvl_rows = []
        for (bl, side), (usd, n) in sorted(buckets.items(), key=lambda kv: -kv[0][0]):
            d = ((bl + b / 2) - mid) / mid * 100
            lvl_rows.append((bl, bl + b, side, f"{usd:.0f}", n, f"{d:.2f}"))
        c = self.coin.lower()
        self.write_csv(f"hl_{c}_levels.csv", "bucket_low,bucket_high,side,liq_usd,wallets,dist_pct", lvl_rows)

        # same report into data\btc.db (history of where the liquidation levels were)
        ts = int(now * 1000)
        DB.add_many("hl_levels", [(ts, round(mid, 1), bl, bl + b, side, round(usd), n)
                                  for (bl, side), (usd, n) in buckets.items()])
        near = {"LONG": 0.0, "SHORT": 0.0}
        for _, _, p, u, _ in at_risk:
            near[p["side"]] += u
        DB.add("hl_summary", (ts, round(mid, 1), sum(1 for w in self.wallets.values() if w["scanned"]), len(self.wallets),
                              len(self.positions),
                              round(sum(p["value"] for p in self.positions.values() if p["side"] == "LONG")),
                              round(sum(p["value"] for p in self.positions.values() if p["side"] == "SHORT")),
                              round(near["LONG"]), round(near["SHORT"])))

        at_risk.sort()
        self.write_csv(f"hl_{c}_at_risk.csv",
                       "wallet,side,size,entry,liq_px,dist_pct,liq_usd,leverage,account_value",
                       [(a, p["side"], p["size"], p["entry"], p["liq"], f"{d:.2f}", f"{u:.0f}", p["lev"], f'{p["acct"]:.0f}')
                        for _, a, p, u, d in at_risk])
        self.write_csv(f"hl_{c}_positions.csv",
                       "wallet,side,size,entry,liq_px,value_usd,leverage,account_value,updated_utc",
                       [(a, p["side"], p["size"], p["entry"], p["liq"] or "", f'{p["value"]:.0f}', p["lev"],
                         f'{p["acct"]:.0f}', datetime.fromtimestamp(p["ts"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
                        for a, p in sorted(self.positions.items(), key=lambda kv: -kv[1]["value"])])
        self.save_state()

        # console summary
        scanned = sum(1 for w in self.wallets.values() if w["scanned"])
        longs = sum(p["value"] for p in self.positions.values() if p["side"] == "LONG")
        shorts = sum(p["value"] for p in self.positions.values() if p["side"] == "SHORT")
        lines = [f"--- {self.coin} mid {mid:,.1f} | scanned {scanned}/{len(self.wallets)} wallets "
                 f"| {len(self.positions)} positions: longs ${longs/1e6:,.1f}M shorts ${shorts/1e6:,.1f}M "
                 f"(no liq px: L ${no_liq['LONG']/1e6:,.1f}M S ${no_liq['SHORT']/1e6:,.1f}M)"]
        below = sorted(((u, bl, n) for (bl, s), (u, n) in buckets.items() if s == "LONG" and bl < mid), reverse=True)[:5]
        above = sorted(((u, bl, n) for (bl, s), (u, n) in buckets.items() if s == "SHORT" and bl >= mid), reverse=True)[:5]
        def fmt(items):
            return " | ".join(f"{bl:,.0f}-{bl+b:,.0f} ${u/1e6:,.2f}M ({n}w, {((bl+b/2)-mid)/mid*100:+.1f}%)"
                              for u, bl, n in items) or "none yet"
        lines.append("  long liqs below:  " + fmt(below))
        lines.append("  short liqs above: " + fmt(above))
        if at_risk:
            lines.append(f"  within {self.a.at_risk_pct}% of liq: " + " | ".join(
                f"{p['side']} ${u/1e6:,.2f}M @ {p['liq']:,.0f} ({d:+.2f}%) {a[:8]}" for _, a, p, u, d in at_risk[:5]))
        print("\n".join(lines), flush=True)

    async def run(self):
        await self.refresh_leaderboard()
        self.save_state()
        tasks = [self.scanner(), self.reporter(), self.lb_loop(), self.watchdog()]
        if self.a.trades:
            tasks.append(self.trades_listener())
        await asyncio.gather(*tasks)

    async def watchdog(self):
        # 2026-12-10: a lookup hung on the network, scanning stopped and positions aged out to zero
        while True:
            await asyncio.sleep(60)
            if time.time() - self.last_ok > STALL_RESTART:
                log(f"no successful scan for {STALL_RESTART}s - restarting")
                try:
                    self.save_state()
                except Exception:
                    pass
                sys.stdout.flush()
                os.execv(sys.executable, [sys.executable] + sys.argv)

    async def lb_loop(self):
        while True:
            await asyncio.sleep(LEADERBOARD_REFRESH)
            await self.refresh_leaderboard()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--coin", default="BTC")
    p.add_argument("--min-av", type=float, default=100_000, help="min leaderboard account value to scan")
    p.add_argument("--min-trade-usd", type=float, default=10_000, help="min trade size to collect addresses from")
    p.add_argument("--bucket", type=float, default=250, help="price bucket width")
    p.add_argument("--range-pct", type=float, default=15, help="map levels within this %% of price")
    p.add_argument("--at-risk-pct", type=float, default=5, help="list positions within this %% of liq price")
    p.add_argument("--rps", type=float, default=6, help="position lookups per second (HL limit ~10)")
    p.add_argument("--cycle", type=int, default=300, help="seconds between reports / holder rescans")
    p.add_argument("--no-trades", dest="trades", action="store_false", help="don't collect addresses from trades")
    a = p.parse_args()
    log(f"hl_liq_levels: {a.coin} | min acct ${a.min_av:,.0f} | {a.rps}/s | report every {a.cycle}s")
    if keep_awake():
        log("keeping PC and screen awake while running")
    try:
        asyncio.run(Tracker(a).run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
