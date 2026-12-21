"""Wait for Bybit's and OKX's daily order book recordings to be posted, then rebuild a wick sample.

Usage (times in UTC):
  python grab_sample.py 2026-12-15 03:55 04:25 04:04 04:12 sample2_2026-12-15_0407utc

Polls every 15 minutes until each exchange's file for that UTC day exists (Bybit posts ~00:30 UTC the
next day; OKX a few hours later), then writes into quotes\\samples\\<name>\\:
  - Bybit and OKX bid/ask every second for the wide window, every 100 ms for the tight window
  - Binance 30-second depth snapshots for the wide window
  - the liquidations from btc.db for the wide window
Progress goes to quotes\\samples\\<name>\\grab.log. Safe to rerun: finished parts are skipped.
"""
import csv, os, shutil, sqlite3, subprocess, sys, time, zipfile
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
day, w0, w1, t0, t1, name = sys.argv[1:7]
OUT = os.path.join(HERE, "samples", name)
os.makedirs(OUT, exist_ok=True)
LOG = open(os.path.join(OUT, "grab.log"), "a", buffering=1)


def log(*a):
    LOG.write(datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC ") + " ".join(map(str, a)) + "\n")


def exists(url):
    r = subprocess.run(["curl", "-sI", "-o", os.devnull, "-w", "%{http_code}", url], capture_output=True, text=True)
    return r.stdout.strip() == "200"


def ms(hhmm):
    return int(datetime.strptime(f"{day} {hhmm}", "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp() * 1000)


def utc_tag(a, b):
    return f"{a.replace(':', '')}-{b.replace(':', '')}utc"


def liquidations():
    dst = os.path.join(OUT, f"liquidations_{day}_{utc_tag(w0, w1)}.csv")
    if os.path.exists(dst):
        return
    c = sqlite3.connect(os.path.join(HERE, "..", "data", "btc.db"))
    rows = c.execute("select ts_ms, exchange, side, qty, price, usd from liquidations where ts_ms >= ? and ts_ms < ? order by ts_ms",
                     (ms(w0), ms(w1))).fetchall()
    with open(dst, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time_utc", "time_est", "exchange", "side_liquidated", "qty_btc", "price", "usd"])
        for t, ex, s, q, p, u in rows:
            w.writerow([datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%H:%M:%S.%f")[:-3],
                        datetime.fromtimestamp(t / 1000 - 5 * 3600, timezone.utc).strftime("%H:%M:%S.%f")[:-3], ex, s, q, p, round(u, 2)])
    log("liquidations:", len(rows), "rows")


def bybit():
    done = os.path.join(OUT, f"bybit_quotes_BTCUSDT_{day}_{utc_tag(t0, t1)}.csv")
    if os.path.exists(done):
        return True
    url = f"https://quote-saver.bycsi.com/orderbook/linear/BTCUSDT/{day}_BTCUSDT_ob200.data.zip"
    if not exists(url):
        return False
    log("bybit file is up; replaying")
    for a, b, step in ((w0, w1, "1"), (t0, t1, "0.1")):
        subprocess.run([sys.executable, os.path.join(HERE, "quote_history.py"), day, a, b, "--utc", "--step", step],
                       stdout=LOG, stderr=LOG)
        src = os.path.join(HERE, f"quotes_BTCUSDT_{day}_{a.replace(':', '')}-{b.replace(':', '')}utc.csv")
        shutil.move(src, os.path.join(OUT, f"bybit_quotes_BTCUSDT_{day}_{utc_tag(a, b)}.csv"))
    log("bybit done")
    return True


def okx():
    done = os.path.join(OUT, f"okx_quotes_BTCUSDT_{day}_{utc_tag(t0, t1)}.csv")
    if os.path.exists(done):
        return True
    d = day.replace("-", "")
    url = f"https://static.okx.com/cdn/okx/match/orderbook/pro/L2/400lv/daily/{d}/BTC-USDT-SWAP-L2orderbook-400lv-{day}.tar.gz"
    if not exists(url):
        return False
    log("okx file is up; replaying")
    subprocess.run([sys.executable, os.path.join(HERE, "okx_quote_history.py"), day, f"{w0}-{w1}", f"{t0}-{t1}@0.1", "--utc"],
                   stdout=LOG, stderr=LOG)
    for a, b in ((w0, w1), (t0, t1)):
        src = os.path.join(HERE, f"okx_quotes_BTCUSDT_{day}_{a.replace(':', '')}-{b.replace(':', '')}utc.csv")
        shutil.move(src, os.path.join(OUT, f"okx_quotes_BTCUSDT_{day}_{utc_tag(a, b)}.csv"))
    log("okx done")
    return True


def binance():
    dst = os.path.join(OUT, f"binance_depth_BTCUSDT_{day}_{utc_tag(w0, w1)}.csv")
    if os.path.exists(dst):
        return True
    url = f"https://data.binance.vision/data/futures/um/daily/bookDepth/BTCUSDT/BTCUSDT-bookDepth-{day}.zip"
    if not exists(url):
        return False
    raw = os.path.join(HERE, "raw", "binance")
    os.makedirs(raw, exist_ok=True)
    z = os.path.join(raw, f"BTCUSDT-bookDepth-{day}.zip")
    subprocess.run(["curl", "-s", "-f", "-o", z, url])
    lo = f"{day} {w0}:00"; hi = f"{day} {w1}:00"
    snaps = {}
    with zipfile.ZipFile(z) as zf, zf.open(zf.namelist()[0]) as fh:
        for r in csv.DictReader(line.decode() for line in fh):
            if lo <= r["timestamp"] < hi:
                snaps.setdefault(r["timestamp"], {})[r["percentage"]] = float(r["notional"])
    lv = ["0.20", "1.00", "2.00", "5.00"]
    with open(dst, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time_utc"] + [f"bid_{l}pct_usd" for l in lv] + [f"ask_{l}pct_usd" for l in lv] + ["imbalance_0.2pct", "imbalance_1pct"])
        for t, d in snaps.items():
            b = [d.get("-" + l, 0) for l in lv]; a = [d.get(l, 0) for l in lv]
            im = lambda x, y: round((x - y) / (x + y), 3) if x + y else ""
            w.writerow([t[11:]] + [round(x) for x in b + a] + [im(b[0], a[0]), im(b[1], a[1])])
    log("binance done:", len(snaps), "snapshots")
    return True


log(f"start: {day} wide {w0}-{w1} UTC, tight {t0}-{t1} UTC")
liquidations()
pending = {"bybit": bybit, "okx": okx, "binance": binance}
deadline = time.time() + 3 * 86400
while pending and time.time() < deadline:
    for k in list(pending):
        try:
            if pending[k]():
                del pending[k]
        except Exception as e:
            log(k, "error:", repr(e))
    if pending:
        time.sleep(900)
log("finished" if not pending else f"gave up waiting for {list(pending)}")
