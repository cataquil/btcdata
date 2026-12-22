"""Local web server for btc_flow.html: serves the page and its history from data\\btc.db.

Usage: python btc_server.py [--port 8000]
Then open http://localhost:8000 in a browser. Only this PC can reach it (bound to 127.0.0.1).

GET /                      the btc_flow page
GET /api/history?...       JSON rows from the database (read-only):
    hours=48               on first load: everything from the last N hours
    liq_after=ROWID        then only rows added since (rowids, so late-buffered rows are not missed)
    spot_after=ROWID       large spot orders (>= $10k)
    perp_after=ROWID       large perp orders (>= $100k)
    flow_since=MS          flow minutes from this minute on (recent minutes are re-sent, since a
                           minute can be written in two parts)
GET /api/levels?ago=6      Hyperliquid liquidation levels: latest hl_liq_levels report, the one
                           from `ago` hours earlier, and 48 h of summary rows
GET /map                   the BTC liquidation map (Hyperliquid), live from the database
GET /api/map/levels        latest report's $250 buckets (bucket_low, bucket_high, side, liq_usd, wallets, dist_pct)
GET /api/map/history       one row per report: price, open long/short value, biggest bucket each side.
                           Reports before the database existed (Dec 2-12) come from dashboard/out/hl_btc_history.csv.
GET /api/map/candles       Hyperliquid 15-minute BTC candles over that history (cached 60 s)
"""
import csv
import json
import os
import threading
import urllib.request
import sqlite3
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import btcdb

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "btc_flow.html")
MAP_PAGE = os.path.join(HERE, "liq_map.html")
OLD_HISTORY = os.path.join(HERE, "dashboard", "out", "hl_btc_history.csv")
MAX_HOURS = 48
HISTORY_MAX_HOURS = 24 * 90   # /api/history first load may ask for up to 90 days


def ro_connect():
    con = sqlite3.connect(f"file:{btcdb.DB_PATH}?mode=ro", uri=True, timeout=10)
    return con


def history(q):
    def num(name, default=None):
        try:
            return int(q[name][0])
        except (KeyError, ValueError, IndexError):
            return default

    now = int(time.time() * 1000)
    hours = min(num("hours", MAX_HOURS), HISTORY_MAX_HOURS)
    cut = now - hours * 3_600_000
    liq_after, flow_since = num("liq_after"), num("flow_since")
    con = ro_connect()
    try:
        out = {"now": now}
        if liq_after is None:
            rows = con.execute("SELECT rowid, ts_ms, exchange, side, qty, price FROM liquidations "
                               "WHERE ts_ms >= ? AND symbol IN ('BTCUSDT','BTC') ORDER BY rowid", (cut,)).fetchall()
        else:
            rows = con.execute("SELECT rowid, ts_ms, exchange, side, qty, price FROM liquidations "
                               "WHERE rowid > ? AND symbol IN ('BTCUSDT','BTC') ORDER BY rowid", (liq_after,)).fetchall()
        out["liq_after"] = rows[-1][0] if rows else (liq_after if liq_after is not None else
                                                     con.execute("SELECT coalesce(max(rowid),0) FROM liquidations").fetchone()[0])
        out["liqs"] = [[r[1], r[2], r[3] == "LONG", r[4], r[5]] for r in rows]

        # large taker orders: spot_trades (>= $10k) and perp_trades (>= $100k)
        for name, table in (("spot", "spot_trades"), ("perp", "perp_trades")):
            after = num(f"{name}_after")
            cols = f"SELECT rowid, ts_ms, exchange, side, qty, price, usd, fills FROM {table} "
            if after is None:
                rows = con.execute(cols + "WHERE ts_ms >= ? ORDER BY rowid", (cut,)).fetchall()
            else:
                rows = con.execute(cols + "WHERE rowid > ? ORDER BY rowid", (after,)).fetchall()
            out[f"{name}_after"] = rows[-1][0] if rows else (
                after if after is not None else con.execute(f"SELECT coalesce(max(rowid),0) FROM {table}").fetchone()[0])
            out[name] = [[r[1], r[2], r[3] == "BUY", r[4], r[5], r[6], r[7]] for r in rows]

        # one row per minute: spot and perp buy/sell summed over venues, close from Bybit perp if present
        rows = con.execute("""
            SELECT minute_ms,
                   sum(CASE WHEN market='spot' THEN buy_usd ELSE 0 END), sum(CASE WHEN market='spot' THEN sell_usd ELSE 0 END),
                   sum(CASE WHEN market='perp' THEN buy_usd ELSE 0 END), sum(CASE WHEN market='perp' THEN sell_usd ELSE 0 END),
                   coalesce(max(CASE WHEN market='perp' AND exchange='Bybit' THEN close END),
                            max(CASE WHEN market='perp' THEN close END)),
                   group_concat(exchange || ' ' || market),
                   max(CASE WHEN market='spot' AND exchange='Coinbase' THEN close END),
                   max(CASE WHEN market='spot' AND exchange='Bybit' THEN close END)
            FROM flow_1m WHERE minute_ms >= ? GROUP BY minute_ms ORDER BY minute_ms""",
                           (max(cut, flow_since or 0),)).fetchall()
        # [minute, spot buy, spot sell, perp buy, perp sell, close, Binance spot present,
        #  Coinbase spot close, Bybit spot close (the last two give the Coinbase premium)]
        out["flow"] = [[r[0], round(r[1], 2), round(r[2], 2), round(r[3], 2), round(r[4], 2), r[5],
                        "Binance spot" in (r[6] or ""), r[7], r[8]] for r in rows]
        # open interest: Binance + Bybit + OKX in BTC, only at times all three have a value
        # (1-minute live rows from oi_logger.py, 5-minute history before it ran)
        rows = con.execute("""
            SELECT ts_ms / 60000 * 60000 AS m, sum(oi_btc), group_concat(exchange || ':' || oi_btc)
            FROM oi WHERE exchange IN ('Binance','Bybit','OKX') AND ts_ms >= ?
            GROUP BY m HAVING count(DISTINCT exchange) = 3 ORDER BY m""", (max(cut, flow_since or 0),)).fetchall()
        out["oi"] = [[r[0], round(r[1], 1), {k: round(float(v)) for k, v in (x.split(":") for x in r[2].split(","))}]
                     for r in rows]
        return out
    finally:
        con.close()


def levels(q):
    """Hyperliquid liquidation levels: the latest hl_liq_levels report (per $250 bucket), the
    report from about `ago` hours before it for comparison, and the summary rows of the last 48 h."""
    try:
        ago = min(float(q.get("ago", ["6"])[0]), MAX_HOURS)
    except ValueError:
        ago = 6.0
    con = ro_connect()
    try:
        last = con.execute("SELECT max(ts_ms) FROM hl_levels").fetchone()[0]
        out = {"latest": None, "before": None, "summary": []}
        if last is None:
            return out

        def snap(ts):
            rows = con.execute("SELECT mid, bucket_low, bucket_high, side, liq_usd, wallets FROM hl_levels "
                               "WHERE ts_ms = ? ORDER BY bucket_low", (ts,)).fetchall()
            return {"ts": ts, "mid": rows[0][0] if rows else None,
                    "buckets": [[r[1], r[2], r[3], r[4], r[5]] for r in rows]}

        out["latest"] = snap(last)
        prev = con.execute("SELECT max(ts_ms) FROM hl_levels WHERE ts_ms <= ?", (last - int(ago * 3_600_000),)).fetchone()[0]
        if prev:
            out["before"] = snap(prev)
        rows = con.execute(
            "SELECT ts_ms, mid, long_liq_5pct, short_liq_5pct, long_usd, short_usd, positions FROM hl_summary "
            "WHERE ts_ms >= ? ORDER BY ts_ms", (last - MAX_HOURS * 3_600_000,)).fetchall()
        # skip warm-up reports (scanner restarted without saved positions): far fewer positions than usual
        if rows:
            typical = sorted(r[6] for r in rows)[len(rows) * 3 // 4]
            rows = [r for r in rows if r[6] >= 0.6 * typical] or rows
        out["summary"] = rows
        return out
    finally:
        con.close()


# ---------- BTC liquidation map ----------
def iso(ms):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000))


def map_levels():
    con = ro_connect()
    try:
        last = con.execute("SELECT max(ts_ms) FROM hl_levels").fetchone()[0]
        if last is None:
            return {"ts": None, "rows": []}
        rows = con.execute("SELECT mid, bucket_low, bucket_high, side, liq_usd, wallets FROM hl_levels "
                           "WHERE ts_ms = ? ORDER BY bucket_low DESC", (last,)).fetchall()
        out = [{"bucket_low": r[1], "bucket_high": r[2], "side": r[3], "liq_usd": round(r[4]), "wallets": r[5],
                "dist_pct": round(((r[1] + r[2]) / 2 / r[0] - 1) * 100, 2)} for r in rows]
        return {"ts": last, "time_utc": iso(last), "mid": rows[0][0] if rows else None, "rows": out}
    finally:
        con.close()


def map_history():
    con = ro_connect()
    try:
        summ = con.execute("SELECT ts_ms, mid, positions, long_usd, short_usd FROM hl_summary ORDER BY ts_ms").fetchall()
        tops = {}
        for ts, side, low, usd in con.execute(
                # biggest bucket within 15% of price, as the scanner recorded before Dec 15 (it now records 50%)
                "SELECT ts_ms, side, bucket_low, liq_usd FROM hl_levels h WHERE abs((bucket_low + 125) / mid - 1) <= 0.15 "
                "AND liq_usd = (SELECT max(liq_usd) FROM hl_levels WHERE ts_ms = h.ts_ms AND side = h.side "
                "AND abs((bucket_low + 125) / mid - 1) <= 0.15)"):
            tops.setdefault(ts, {})[side] = (low, usd)
    finally:
        con.close()
    rows = []
    first_db = summ[0][0] if summ else None
    if os.path.exists(OLD_HISTORY):  # reports from before the scanner wrote to the database
        with open(OLD_HISTORY, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                t = time.mktime(time.strptime(r["time_utc"], "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
                if first_db is None or t * 1000 < first_db:
                    rows.append(r)
    db_rows = []
    for ts, mid, n, lu, su in summ:
        t = tops.get(ts, {})
        lt, st = t.get("LONG", (None, None)), t.get("SHORT", (None, None))
        db_rows.append({"time_utc": iso(ts), "mid": mid, "positions": n, "open_long_usd": lu, "open_short_usd": su,
                        "long_top_low": lt[0], "long_top_usd": lt[1], "short_top_low": st[0], "short_top_usd": st[1]})
    # skip warm-up reports right after a scanner restart (positions not rescanned yet)
    if db_rows:
        med = sorted(r["positions"] for r in db_rows)[len(db_rows) // 2]
        db_rows = [r for r in db_rows if r["positions"] >= 0.8 * med]
    # a report needs a biggest bucket on both sides for the cluster chart
    return [r for r in rows + db_rows if r.get("long_top_low") not in (None, "") and r.get("short_top_low") not in (None, "")]


_candles = {"t": 0, "start": None, "rows": []}
_candles_lock = threading.Lock()


def map_candles(start_iso):
    with _candles_lock:
        if time.time() - _candles["t"] < 60 and _candles["start"] == start_iso:
            return _candles["rows"]
        t0 = int((time.mktime(time.strptime(start_iso, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone - 1800) * 1000)
        t0 = max(t0, int(time.time() * 1000) - 4900 * 15 * 60_000)  # Hyperliquid returns at most 5000 candles
        req = urllib.request.Request("https://api.hyperliquid.xyz/info", headers={"Content-Type": "application/json"},
                                     data=json.dumps({"type": "candleSnapshot", "req": {"coin": "BTC", "interval": "15m",
                                                                                        "startTime": t0}}).encode())
        data = json.loads(urllib.request.urlopen(req, timeout=30).read().decode("utf-8"))
        rows = [{"time_utc": iso(c["t"]), "open": c["o"], "high": c["h"], "low": c["l"], "close": c["c"]} for c in data]
        _candles.update(t=time.time(), start=start_iso, rows=rows)
        return rows


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        try:
            if u.path in ("/", "/btc_flow.html"):
                with open(PAGE, "rb") as fh:
                    self.send(200, fh.read(), "text/html; charset=utf-8")
            elif u.path in ("/map", "/map/", "/liq_map.html"):
                with open(MAP_PAGE, "rb") as fh:
                    self.send(200, fh.read(), "text/html; charset=utf-8")
            elif u.path == "/api/map/levels":
                self.send(200, json.dumps(map_levels(), separators=(",", ":")).encode(), "application/json")
            elif u.path == "/api/map/history":
                self.send(200, json.dumps(map_history(), separators=(",", ":")).encode(), "application/json")
            elif u.path == "/api/map/candles":
                start = parse_qs(u.query).get("start", [None])[0]
                if not start:
                    hist = map_history()
                    start = hist[0]["time_utc"] if hist else iso(int(time.time() * 1000) - 86_400_000)
                self.send(200, json.dumps(map_candles(start), separators=(",", ":")).encode(), "application/json")
            elif u.path == "/api/history":
                body = json.dumps(history(parse_qs(u.query)), separators=(",", ":")).encode()
                self.send(200, body, "application/json")
            elif u.path == "/api/levels":
                body = json.dumps(levels(parse_qs(u.query)), separators=(",", ":")).encode()
                self.send(200, body, "application/json")
            else:
                self.send(404, b"not found", "text/plain")
        except Exception as e:
            print(f"{u.path}: {e!r}", flush=True)
            self.send(500, json.dumps({"error": str(e)}).encode(), "application/json")

    def log_message(self, fmt, *args):  # keep the log quiet
        pass


def main():
    port = 8000
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"btc_flow at http://localhost:{port}  and the liquidation map at http://localhost:{port}/map  (database {btcdb.DB_PATH})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
