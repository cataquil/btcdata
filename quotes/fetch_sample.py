"""Collect the order book around a liquidation wick from every exchange that publishes it.

Each exchange posts a UTC day's order book only after that day ends:
  Bybit    full 200-level book, ~10 ms        about 00:30 UTC next day
  OKX      full 400-level book, ~10 ms        next day (time varies)
  Binance  depth bands (±0.2/1/2/5%), ~30 s   about 10:00 UTC next day
Run it as often as you like: parts already saved are skipped, parts not posted yet are retried next run.

Usage (times in UTC; the window must sit inside one UTC day):
  python fetch_sample.py 2026-12-15 03:50 04:25 --zoom 04:00-04:12 --out sample2_2026-12-15
Writes into quotes/<out>/:
  bybit_quotes_...csv / okx_quotes_...csv   one row per second over the window
  ..._zoom_...csv                            one row per 100 ms over the zoom window
  binance_depth_...csv                       every ~30 s snapshot in the window
  fetch_log.txt                              what each run did
"""
import argparse, csv, glob, os, shutil, subprocess, sys, zipfile
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable


def log(out, msg):
    line = f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC  {msg}"
    print(line, flush=True)
    with open(os.path.join(out, "fetch_log.txt"), "a") as f:
        f.write(line + "\n")


def run(cmd):
    r = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip().splitlines()[-1:] or [""]


def bybit(a, out, tag):
    done = True
    for start, end, step, name in [(a.start, a.end, "1", f"bybit_quotes_{tag}.csv"),
                                   (*a.zoom.split("-"), "0.1", f"bybit_quotes_zoom_{tag}.csv")]:
        dest = os.path.join(out, name)
        if os.path.exists(dest):
            continue
        code, last = run([PY, "quote_history.py", a.date, start, end, "--utc", "--step", step])
        made = os.path.join(HERE, f"quotes_BTCUSDT_{a.date}_{start.replace(':', '')}-{end.replace(':', '')}utc.csv")
        if code == 0 and os.path.exists(made):
            shutil.move(made, dest); log(out, f"Bybit saved {name}")
        else:
            log(out, f"Bybit not ready: {last[0]}"); done = False
            break
    return done


def okx(a, out, tag):
    names = [f"okx_quotes_{tag}.csv", f"okx_quotes_zoom_{tag}.csv"]
    if all(os.path.exists(os.path.join(out, n)) for n in names):
        return True
    z0, z1 = a.zoom.split("-")
    code, last = run([PY, "okx_quote_history.py", a.date, f"{a.start}-{a.end}", f"{z0}-{z1}@0.1", "--utc"])
    made = [os.path.join(HERE, f"okx_quotes_BTCUSDT_{a.date}_{s.replace(':', '')}-{e.replace(':', '')}utc.csv")
            for s, e in [(a.start, a.end), (z0, z1)]]
    if code == 0 and all(os.path.exists(m) for m in made):
        for m, n in zip(made, names):
            shutil.move(m, os.path.join(out, n))
        log(out, "OKX saved both files")
        return True
    log(out, f"OKX not ready: {last[0]}")
    return False


def binance(a, out, tag):
    dest = os.path.join(out, f"binance_depth_{tag}.csv")
    if os.path.exists(dest):
        return True
    folder = os.path.join(HERE, "raw", "binance")
    os.makedirs(folder, exist_ok=True)
    z = os.path.join(folder, f"BTCUSDT-bookDepth-{a.date}.zip")
    url = f"https://data.binance.vision/data/futures/um/daily/bookDepth/BTCUSDT/BTCUSDT-bookDepth-{a.date}.zip"
    if subprocess.run(["curl", "-s", "-f", "-o", z, url]).returncode != 0:
        if os.path.exists(z):
            os.remove(z)
        log(out, "Binance not ready (bookDepth not posted yet)")
        return False
    rows = OrderedDict()
    t0, t1 = f"{a.date} {a.start}", f"{a.date} {a.end}"
    with zipfile.ZipFile(z) as zf, zf.open(zf.namelist()[0]) as fh:
        for r in csv.DictReader(line.decode() for line in fh):
            if t0 <= r["timestamp"][:16] <= t1:
                rows.setdefault(r["timestamp"], {})[r["percentage"]] = float(r["notional"])
    levels = ["0.20", "1.00", "2.00", "5.00"]
    with open(dest, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time_est", "time_utc"] + [f"bid_{l}pct_usd" for l in levels] + [f"ask_{l}pct_usd" for l in levels]
                   + ["imbalance_0.2pct", "imbalance_1pct"])
        for t, d in rows.items():
            u = datetime.strptime(t, "%Y-%m-%d %H:%M:%S")
            b = [d.get("-" + l, 0) for l in levels]; s = [d.get(l, 0) for l in levels]
            imb = lambda x, y: round((x - y) / (x + y), 3) if x + y else ""
            w.writerow([(u - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S"), t] + [round(x) for x in b + s]
                       + [imb(b[0], s[0]), imb(b[1], s[1])])
    log(out, f"Binance saved {len(rows)} depth snapshots")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("date"); ap.add_argument("start"); ap.add_argument("end")
    ap.add_argument("--zoom", required=True, help="HH:MM-HH:MM UTC for the 100 ms files")
    ap.add_argument("--out", required=True, help="folder name under quotes/")
    a = ap.parse_args()
    out = os.path.join(HERE, a.out)
    os.makedirs(out, exist_ok=True)
    tag = f"{a.date}_{a.start.replace(':', '')}-{a.end.replace(':', '')}utc"
    ok = {"Bybit": bybit(a, out, tag), "OKX": okx(a, out, tag), "Binance": binance(a, out, tag)}
    log(out, "status: " + ", ".join(f"{k} {'done' if v else 'pending'}" for k, v in ok.items()))
    sys.exit(0 if all(ok.values()) else 1)


if __name__ == "__main__":
    main()
