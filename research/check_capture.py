"""Are the collectors catching every trade? Compares flow_1m (spot_monitor's per-minute taker volume)
with each exchange's own 1-minute candles, venue by venue.

    python research/check_capture.py [--hours 24]
    python research/check_capture.py --hours 400 --repair-binance     # one-off history repair
    python research/check_capture.py --hours 48 --repair    # check, then repair every venue that can be
    python research/check_capture.py --every 60      # the capture_check service (services.ps1): hourly, check + repair

Prints, per venue: exchange volume vs ours, minutes missing, minutes more than 5% short, the worst
minutes. A typical minute should be ~100%. A shortfall concentrated in busy minutes means
dropped connections; a steady shortfall in every minute means something systematic in the feed.

Hyperliquid and Coinbase candles give BTC volume only, so their USD is BTC x (open+close)/2:
expect +-1% there. The last 20 minutes are skipped (candles and the 15 s write grace still settling).

--repair-binance rewrites Binance perp/spot minutes that are short with the exact totals from
Binance's candles (taker buys and sells; trade counts and closes are kept; missing minutes are
added). Use it for minutes recorded before the gap filling in spot_monitor (2026-12-23). The
original rows are saved to archive/flow_1m_binance_before_repair_<time>.csv first.
"""
import argparse
import csv
import json
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
import trade_repair  # noqa: E402  (same folder)
DB = ROOT / "data" / "btc.db"
MIN = 60_000
UA = {"User-Agent": "btcdata-research/1.0", "Content-Type": "application/json"}


def get(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


# each returns {minute_ms: (usd, taker_buy_usd or None, close)}

def binance(kind):
    def fetch(t0, t1):
        url, limit = (("https://fapi.binance.com/fapi/v1/klines", 1500) if kind == "perp"
                      else ("https://api.binance.com/api/v3/klines", 1000))
        out, s = {}, t0
        while s < t1:
            rows = get(f"{url}?symbol=BTCUSDT&interval=1m&limit={limit}&startTime={s}&endTime={t1 - 1}")
            if not rows:
                break
            out.update({r[0]: (float(r[7]), float(r[10]), float(r[4])) for r in rows})
            s = rows[-1][0] + MIN
        return out
    return fetch


def bybit(category):
    def fetch(t0, t1):
        out, end, fails = {}, t1 - 1, 0
        while end >= t0:
            d = get(f"https://api.bybit.com/v5/market/kline?category={category}&symbol=BTCUSDT"
                    f"&interval=1&start={max(t0, end - 999 * MIN)}&end={end}&limit=1000")
            if d.get("retCode"):                 # "svc error: Get kline failed" comes and goes: retry
                fails += 1
                if fails > 10:
                    raise RuntimeError(d.get("retMsg"))
                time.sleep(2)
                continue
            rows = d["result"]["list"]           # newest first
            if not rows:
                break
            out.update({int(r[0]): (float(r[6]), None, float(r[4])) for r in rows})
            end = int(rows[-1][0]) - 1
            time.sleep(0.3)
        return out
    return fetch


def okx(t0, t1):
    out, after = {}, t1
    while after > t0:
        rows = get(f"https://www.okx.com/api/v5/market/history-candles?instId=BTC-USDT-SWAP&bar=1m&limit=100&after={after}")["data"]
        if not rows:
            break
        out.update({int(r[0]): (float(r[7]), None, float(r[4])) for r in rows if int(r[0]) >= t0})
        after = int(rows[-1][0])
        time.sleep(0.12)
    return out


def gate(t0, t1):
    # Gate keeps only the latest 10,000 one-minute candles (~6.9 days)
    out, s = {}, max(t0, (int(time.time() * 1000) // MIN - 9990) * MIN)
    while s < t1:
        e = min(t1 - MIN, s + 1439 * MIN)
        rows = get(f"https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract=BTC_USDT&interval=1m&from={s // 1000}&to={e // 1000}")
        out.update({int(r["t"]) * 1000: (float(r["sum"]), None, float(r["c"])) for r in rows})
        s = e + MIN
    return out


def bitget(t0, t1):
    out, end = {}, t1
    while end > t0:
        rows = get("https://api.bitget.com/api/v2/mix/market/history-candles?symbol=BTCUSDT&productType=usdt-futures"
                   f"&granularity=1m&endTime={end}&limit=200")["data"]                       # oldest first
        if not rows:
            break
        out.update({int(r[0]): (float(r[6]), None, float(r[4])) for r in rows if int(r[0]) >= t0})
        end = int(rows[0][0]) - 1
        time.sleep(0.12)
    return out


def hyperliquid(coin):
    def fetch(t0, t1):
        out, s = {}, t0
        while s < t1:
            e = min(t1, s + 4000 * MIN)          # at most 5,000 candles per request
            rows = get("https://api.hyperliquid.xyz/info", {"type": "candleSnapshot", "req": {
                "coin": coin, "interval": "1m", "startTime": s, "endTime": e - 1}})
            out.update({r["t"]: (float(r["v"]) * (float(r["o"]) + float(r["c"])) / 2, None, float(r["c"])) for r in rows})
            s = e
        return out
    return fetch


def coinbase(t0, t1):
    out, s = {}, t0
    iso = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    while s < t1:
        e = min(t1, s + 300 * MIN)
        rows = get(f"https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=60&start={iso(s)}&end={iso(e - MIN)}")
        out.update({r[0] * 1000: (float(r[5]) * (float(r[3]) + float(r[4])) / 2, None, float(r[4])) for r in rows})
        s = e
        time.sleep(0.15)
    return out


VENUES = [("perp", "Binance", binance("perp"), False), ("perp", "Bybit", bybit("linear"), False),
          ("perp", "OKX", okx, False), ("perp", "Gate", gate, False), ("perp", "Bitget", bitget, False),
          ("perp", "Hyperliquid", hyperliquid("BTC"), True),
          ("spot", "Binance", binance("spot"), False), ("spot", "Bybit", bybit("spot"), False),
          ("spot", "Coinbase", coinbase, True), ("spot", "Hyperliquid", hyperliquid("@142"), True)]


def ours(con, market, exch, t0, t1):
    return {m: (b + s, b, n) for m, b, s, n in con.execute(
        "SELECT minute_ms, buy_usd, sell_usd, trades FROM flow_1m WHERE market=? AND exchange=? AND minute_ms>=? AND minute_ms<?",
        (market, exch, t0, t1))}


def hm(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%m-%d %H:%M")


def compare(con, market, exch, fetch, t0, t1, approx=False):
    """One venue: dict of totals, or {"error": text} when there is nothing to compare.
    "repair": minutes missing or short enough to be worth rebuilding from trades."""
    try:
        ex = fetch(t0, t1)
    except Exception as e:
        return {"error": f"candles not available: {e!r}"}
    us = ours(con, market, exch, t0, t1)
    first = con.execute("SELECT min(minute_ms) FROM flow_1m WHERE market=? AND exchange=?", (market, exch)).fetchone()[0]
    ex = {m: v for m, v in ex.items() if first is not None and m >= first}   # not before recording began
    both = [m for m in ex if m in us and ex[m][0] > 0]
    E, O = sum(ex[m][0] for m in ex), sum(us[m][0] for m in both)
    if E <= 0:
        return {"error": "no exchange candles in this window"}
    ratios = sorted(us[m][0] / ex[m][0] for m in both) or [0.0]   # none of ours: the whole window is missing
    worst = sorted(both, key=lambda m: us[m][0] - ex[m][0])[:3]
    tol = 0.01 if approx else 0.003
    repair = sorted(m for m in ex if ex[m][0] - us.get(m, (0.0,))[0] > max(2000.0, tol * ex[m][0]))
    return {"repair": repair, "E": E, "O": O, "pct": 100 * O / E, "typical": 100 * ratios[len(ratios) // 2],
            "missing": sorted(m for m in ex if m not in us and ex[m][0] > 1000),
            "short": [m for m in both if us[m][0] < 0.95 * ex[m][0] and ex[m][0] - us[m][0] > 50_000],
            "worst": "  ".join(f"{hm(m)} {ex[m][0] / 1e6:.0f}/{us[m][0] / 1e6:.0f}"
                               for m in worst if ex[m][0] - us[m][0] > 50_000)}


def check(con, t0, t1):
    print(f"{hm(t0)} .. {hm(t1)} UTC\n")
    print(f"{'venue':18}{'exchange':>10}{'ours':>10}{'ours %':>8}{'typical min':>12}{'missing':>9}{'>5% short':>10}   worst minutes (exchange / ours, $M)")
    for market, exch, fetch, approx in VENUES:
        name = f"{exch} {market}" + ("*" if approx else "")
        r = compare(con, market, exch, fetch, t0, t1)
        if "error" in r:
            print(f"{name:18} {r['error']}")
            continue
        print(f"{name:18}{r['E'] / 1e9:9.2f}B{r['O'] / 1e9:9.2f}B{r['pct']:7.1f}%{r['typical']:11.1f}%"
              f"{len(r['missing']):9}{len(r['short']):10}   {r['worst']}")
    print("\n* USD estimated from BTC volume x average price: +-1% is normal. Hyperliquid only keeps its latest\n"
          "  5,000 one-minute candles (~3.5 days), so it is checked over that stretch only.")


# --every: the capture_check service. Each run checks the minutes since the previous run (the first run:
# the last hour), so every minute is checked once and a problem is reported once.
AUTO_REPAIR_BACKUP = ROOT / "archive" / "flow_1m_auto_repair_backup.csv"   # rows as they were before each repair
LOW_PCT, LOW_PCT_APPROX = 99.5, 99.0     # estimated venues (*) are +-1% anyway


def flags_for(r, approx):
    if "error" in r:
        return [r["error"]]
    out = []
    if r["pct"] < (LOW_PCT_APPROX if approx else LOW_PCT):
        out.append(f"only {r['pct']:.1f}% of the exchange's volume")
    if r["missing"]:
        out.append(f"{len(r['missing'])} minute(s) missing ({', '.join(hm(m)[6:] for m in r['missing'][:5])}"
                   f"{' ...' if len(r['missing']) > 5 else ''})")
    if r["short"]:
        out.append(f"{len(r['short'])} minute(s) >5% short: {r['worst']}")
    return out


def check_once(t0, t1):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    try:
        flagged, todo = [], {}
        for market, exch, fetch, approx in VENUES:
            name = f"{exch} {market}"
            r = compare(con, market, exch, fetch, t0, t1, approx)
            f = flags_for(r, approx)
            pct = f"{r['pct']:6.1f}%" if "pct" in r else "    -  "
            print(f"  {'!!' if f else '  '} {name:17}{pct}   {'; '.join(f)}", flush=True)
            if f:
                flagged.append(name)
            if r.get("repair"):
                todo[(market, exch)] = r["repair"]
    finally:
        con.close()
    notes = repair_venues(t0, t1, todo)
    notes += repair_bybit_pending()
    if notes:                                              # check the repaired venues again
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
        try:
            for market, exch, fetch, approx in VENUES:
                name = f"{exch} {market}"
                if name in flagged and (market, exch) in todo and exch != "Hyperliquid":
                    r = compare(con, market, exch, fetch, t0, t1, approx)
                    f = flags_for(r, approx)
                    print(f"  {'!!' if f else '  '} after repair: {name} {r.get('pct', 0):.1f}%   {'; '.join(f)}", flush=True)
                    if not f:
                        flagged.remove(name)
        finally:
            con.close()
    stamp = datetime.now(timezone.utc).strftime("%m-%d %H:%MZ")
    summary = ("; ".join(notes) + "; " if notes else "") + (
        f"all {len(VENUES)} venues ok" if not flagged else f"CHECK: {len(flagged)} venue(s) flagged: {', '.join(flagged)}")
    print(f"{stamp} checked {hm(t0)[6:]}..{hm(t1)[6:]}Z: {summary}", flush=True)


MAX_REPAIR_MINUTES = 180            # per venue per run; anything beyond is left for a manual --repair
PENDING = ROOT / "data" / "repair_pending.json"   # Bybit minutes waiting for its daily file


def backup_rows(con, keys):
    new = not AUTO_REPAIR_BACKUP.exists()
    with AUTO_REPAIR_BACKUP.open("a", newline="") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(["minute_ms", "market", "exchange", "buy_usd", "sell_usd", "net_usd", "trades", "close"])
        for m, market, exch in keys:
            row = con.execute("SELECT * FROM flow_1m WHERE minute_ms=? AND market=? AND exchange=?", (m, market, exch)).fetchone()
            w.writerow(row or [m, market, exch, "", "", "", "", ""])   # empty: the minute was missing


def apply_rebuilt(con, market, exch, rebuilt):
    """rebuilt: {minute: [buy, sell, trades, last_px]}. Writes only minutes that gain volume (never lowers one)."""
    keep = {}
    for m, (b, s, n, px) in rebuilt.items():
        row = con.execute("SELECT buy_usd + sell_usd FROM flow_1m WHERE minute_ms=? AND market=? AND exchange=?",
                          (m, market, exch)).fetchone()
        have = row[0] if row else 0.0
        if n and b + s > have * 1.001 + 100:
            keep[m] = (b, s, n, px, row is None)
    if keep:
        backup_rows(con, [(m, market, exch) for m in keep])
        with con:
            for m, (b, s, n, px, _) in keep.items():
                trade_repair.write_minute(con, market, exch, m, b, s, n, px)
    return sum(1 for v in keep.values() if not v[4]), sum(1 for v in keep.values() if v[4])


def repair_venues(t0, t1, todo):
    """Rebuild the listed minutes: Binance from its candles, OKX/Gate/Bitget/Coinbase from their trade
    history, Bybit queued for its daily file. Hyperliquid has no trade history: reported only."""
    notes = []
    rw = sqlite3.connect(DB, timeout=30)
    try:
        if any(exch == "Binance" for _, exch in todo):
            if repair_binance(rw, t0, t1, AUTO_REPAIR_BACKUP):
                notes.append("Binance repaired from its candles")
        for (market, exch), minutes in todo.items():
            name = f"{exch} {market}"
            if (market, exch) in trade_repair.FETCHERS:
                rebuilt, failed = {}, 0
                for m in minutes[:MAX_REPAIR_MINUTES]:
                    try:
                        rebuilt[m] = trade_repair.rebuild(market, exch, m)
                    except Exception as e:
                        failed += 1
                        print(f"     {name} {hm(m)}: could not fetch trades: {e!r}", flush=True)
                fixed, added = apply_rebuilt(rw, market, exch, rebuilt)
                print(f"     repaired {name} from its trades: {fixed} minute(s) corrected, {added} added"
                      + (f", {failed} failed" if failed else "")
                      + (f", {len(minutes) - MAX_REPAIR_MINUTES} left for a manual --repair" if len(minutes) > MAX_REPAIR_MINUTES else ""),
                      flush=True)
                if fixed or added:
                    notes.append(f"{name} repaired from its trades")
            elif exch == "Bybit":
                pending = json.loads(PENDING.read_text()) if PENDING.exists() else {}
                pending[market] = sorted(set(pending.get(market, [])) | set(minutes))
                PENDING.write_text(json.dumps(pending))
                print(f"     {name}: {len(minutes)} minute(s) queued for Bybit's daily trade file (published ~01:10 UTC)", flush=True)
            elif exch == "Hyperliquid":
                print(f"     {name}: {len(minutes)} minute(s) short, but Hyperliquid has no public trade history to repair from", flush=True)
    finally:
        rw.close()
    return notes


def repair_bybit_pending():
    """Process queued Bybit minutes whose UTC day has a published daily file."""
    if not PENDING.exists():
        return []
    pending, notes = json.loads(PENDING.read_text()), []
    now = time.time() * 1000
    rw = sqlite3.connect(DB, timeout=30)
    try:
        for market in list(pending):
            by_day = {}
            for m in pending[market]:
                by_day.setdefault(m // 86_400_000, []).append(m)
            for day, minutes in sorted(by_day.items()):
                day_end = (day + 1) * 86_400_000
                if now < day_end + 90 * MIN:                    # file not out yet
                    continue
                d = datetime.fromtimestamp(day * 86_400, timezone.utc).date()
                try:
                    rebuilt = trade_repair.bybit_minutes(market, d, minutes)
                except urllib.error.HTTPError as e:
                    if e.code == 404 and now < day_end + 7 * 86_400_000:
                        continue                                # try again next run
                    print(f"     Bybit {market} {d}: daily file not available ({e}); giving up on {len(minutes)} minute(s)", flush=True)
                    rebuilt = {}
                except Exception as e:
                    print(f"     Bybit {market} {d}: could not read the daily file: {e!r}; retrying next run", flush=True)
                    continue
                fixed, added = apply_rebuilt(rw, market, "Bybit", rebuilt)
                print(f"     repaired Bybit {market} {d} from its daily trade file: {fixed} minute(s) corrected, {added} added", flush=True)
                if fixed or added:
                    notes.append(f"Bybit {market} {d} repaired from its daily file")
                pending[market] = [m for m in pending[market] if m not in set(minutes)]
            if not pending[market]:
                del pending[market]
        PENDING.write_text(json.dumps(pending))
    finally:
        rw.close()
    return notes


STATE = ROOT / "data" / "capture_check_state.json"   # end of the last checked window, kept across restarts
CHUNK_MINUTES = 180                 # a long outage is caught up in windows this size (fits MAX_REPAIR_MINUTES)
MAX_CATCHUP_HOURS = 7 * 24          # older than this is left for a manual --repair (Bybit files are kept ~7 days here)


def load_checkpoint():
    try:
        return int(json.loads(STATE.read_text())["checked_to_ms"])
    except Exception:
        return None


def save_checkpoint(t1):
    STATE.write_text(json.dumps({"checked_to_ms": t1, "checked_to": hm(t1)}))


def run_every(minutes):
    print(f"capture check every {minutes} min: flow_1m vs each exchange's 1-minute candles; "
          f"'!!' marks a venue under {LOW_PCT}% ({LOW_PCT_APPROX}% for estimated ones) or with missing minutes", flush=True)
    t0 = load_checkpoint()                  # after a restart or reboot, carry on from where the last run stopped
    if t0 is not None:
        print(f"resuming from the last checked minute, {hm(t0)}Z", flush=True)
    while True:
        t1 = (int(time.time() * 1000) - 20 * MIN) // MIN * MIN
        if t0 is None:
            t0 = t1 - minutes * MIN
        oldest = t1 - MAX_CATCHUP_HOURS * 60 * MIN
        if t0 < oldest:
            print(f"last check was before {hm(oldest)}Z; {hm(t0)}..{hm(oldest)}Z is left for a manual --repair", flush=True)
            t0 = oldest
        try:
            while t0 < t1:                      # normally one window; several after a long outage
                end = min(t0 + CHUNK_MINUTES * MIN, t1)
                check_once(t0, end)
                t0 = end
                save_checkpoint(t0)
        except Exception as e:                      # e.g. the database busy: try the same window next time
            print(f"{datetime.now(timezone.utc):%m-%d %H:%MZ} check failed: {e!r}; retrying next run", flush=True)
        time.sleep(minutes * 60)


def repair_binance(con, t0, t1, backup=None):
    """Returns the number of minutes changed. backup: CSV the original rows go to first (appended to)."""
    if backup is None:
        backup = ROOT / "archive" / f"flow_1m_binance_before_repair_{datetime.now():%Y%m%d-%H%M%S}.csv"
    changed = []
    for market in ("perp", "spot"):
        first = con.execute("SELECT min(minute_ms) FROM flow_1m WHERE market=? AND exchange='Binance'", (market,)).fetchone()[0]
        ex = binance(market)(max(t0, first or t1), t1)   # never add minutes from before recording began
        us = ours(con, market, "Binance", t0, t1)
        for m, (usd, tbuy, close) in ex.items():
            have = us.get(m, (0.0, 0.0, 0))[0]
            if usd - have > max(1000.0, 0.002 * usd):
                changed.append((m, market, usd, tbuy, close, m in us))
    if not changed:
        return 0
    new = not backup.exists()
    with backup.open("a", newline="") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(["minute_ms", "market", "exchange", "buy_usd", "sell_usd", "net_usd", "trades", "close"])
        for m, market, *_ in changed:
            for row in con.execute("SELECT * FROM flow_1m WHERE minute_ms=? AND market=? AND exchange='Binance'", (m, market)):
                w.writerow(row)
    with con:
        for m, market, usd, tbuy, close, exists in changed:
            sell = usd - tbuy
            if exists:
                con.execute("UPDATE flow_1m SET buy_usd=?, sell_usd=?, net_usd=? WHERE minute_ms=? AND market=? AND exchange='Binance'",
                            (round(tbuy, 2), round(sell, 2), round(tbuy - sell, 2), m, market))
            else:
                con.execute("INSERT INTO flow_1m VALUES (?,?,?,?,?,?,?,?)",
                            (m, market, "Binance", round(tbuy, 2), round(sell, 2), round(tbuy - sell, 2), 0, close))
    for market in ("perp", "spot"):
        rows = [c for c in changed if c[1] == market]
        if rows:
            print(f"     repaired Binance {market}: {sum(1 for c in rows if c[5])} short minute(s) corrected, "
                  f"{sum(1 for c in rows if not c[5])} missing minute(s) added", flush=True)
    print(f"     original rows saved to {backup.name}", flush=True)
    return len(changed)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--repair-binance", action="store_true", help="repair Binance only, from its candles")
    ap.add_argument("--repair", action="store_true", help="check, then repair every venue that can be (Bybit once its daily file is out)")
    ap.add_argument("--every", type=int, metavar="MIN", help="keep running, checking the new minutes every MIN minutes")
    args = ap.parse_args()
    if args.every:
        return run_every(args.every)
    t1 = (int(time.time() * 1000) - 20 * MIN) // MIN * MIN
    t0 = (t1 - int(args.hours * 3_600_000)) // MIN * MIN
    if args.repair:                                       # no per-venue cap when run by hand
        global MAX_REPAIR_MINUTES
        MAX_REPAIR_MINUTES = 10 ** 9
        return check_once(t0, t1)
    if args.repair_binance:
        con = sqlite3.connect(DB, timeout=30)
        repair_binance(con, t0, t1)
    else:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    check(con, t0, t1)


if __name__ == "__main__":
    main()
