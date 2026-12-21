"""Pull the overnight report series out of hl_liq_levels logs + Hyperliquid 15m BTC candles."""
import csv
import json
import re
import statistics
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

SRC, OUT = sys.argv[1], sys.argv[2]
CYCLE, FIRST = 300, 64  # reporter waits 60s (+ leaderboard download) before the first report


def m(v):
    return float(v.replace(",", ""))


import os
rows = []
import glob
# each scanner run's log, oldest first; archived runs are hl_liq_levels.<yyyymmdd>.log
LOGS = ["hl_liq_levels.prev.log"] + sorted(os.path.basename(f) for f in glob.glob(f"{SRC}/hl_liq_levels.20*.log") if not f.endswith(".err.log")) + ["hl_liq_levels.log"]
# runs that stalled: last good report time (later reports had no positions)
END_OVERRIDE = {"hl_liq_levels.20261210.log": "2026-12-10T07:42:54Z"}
for name in LOGS:
    start, n, cur = None, 0, None
    mine = []
    end = datetime.fromtimestamp(os.path.getmtime(f"{SRC}/{name}"), tz=timezone.utc)  # last report written
    # The logs only stamp the time of day. The run's date comes from its last write (mtime) and its
    # number of reports: the start must be about FIRST + (reports - 1) * CYCLE before the end.
    # (File creation times can't be used: Windows hands a new log the creation time of the old
    # file of the same name that was just renamed away.)
    n_reports = sum(1 for ln in open(f"{SRC}/{name}", encoding="utf-8", errors="replace") if ln.startswith("--- BTC mid"))
    expected = end - timedelta(seconds=FIRST + max(n_reports - 1, 0) * CYCLE)
    for line in open(f"{SRC}/{name}", encoding="utf-8", errors="replace"):
        line = line.rstrip()
        if start is None:
            t = re.match(r"(\d\d:\d\d:\d\d)Z hl_liq_levels:", line)
            if t:
                tod = datetime.strptime(t.group(1), "%H:%M:%S").time()
                cands = [datetime.combine((expected + timedelta(days=k)).date(), tod, tzinfo=timezone.utc) for k in (-1, 0, 1)]
                start = min((c for c in cands if c <= end), key=lambda c: abs(c - expected))
            continue
        h = re.match(r"--- BTC mid ([\d,.]+) \| scanned (\d+)/(\d+) wallets \| (\d+) positions: longs \$([\d.]+)M shorts \$([\d.]+)M", line)
        if h:
            cur = {"time_utc": (start + timedelta(seconds=FIRST + n * CYCLE)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "mid": m(h.group(1)), "positions": int(h.group(4)),
                   "open_long_usd": m(h.group(5)) * 1e6, "open_short_usd": m(h.group(6)) * 1e6}
            n += 1
            rows.append(cur)
            mine.append(cur)
            continue
        for key, side in (("long liqs below:", "long"), ("short liqs above:", "short")):
            if cur and line.strip().startswith(key):
                first = line.split(":", 1)[1].split("|")[0]
                b = re.search(r"([\d,]+)-([\d,]+) \$([\d.]+)M", first)
                if b:
                    cur[f"{side}_top_low"] = m(b.group(1))
                    cur[f"{side}_top_usd"] = m(b.group(3)) * 1e6

    # the scan cycle runs a little over 300s, so spread reports evenly between first and last
    if name in END_OVERRIDE:
        end = datetime.strptime(END_OVERRIDE[name], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        good = [r for r in mine if r["positions"] > 0]
        last_good = mine.index(good[-1]) + 1 if good else 0
        for r in mine[last_good:]:
            rows.remove(r)
        mine = mine[:last_good]
    if len(mine) > 1:
        t_first = start + timedelta(seconds=FIRST)
        span = (end - t_first) / (len(mine) - 1)
        for i, r in enumerate(mine):
            r["time_utc"] = (t_first + span * i).strftime("%Y-%m-%dT%H:%M:%SZ")

# drop warm-up reports right after a restart (positions not rescanned yet)
med = statistics.median(r["positions"] for r in rows)
rows = [r for r in rows if r["positions"] >= 0.8 * med]

cols = ["time_utc", "mid", "positions", "open_long_usd", "open_short_usd",
        "long_top_low", "long_top_usd", "short_top_low", "short_top_usd"]
with open(f"{OUT}/hl_btc_history.csv", "w", newline="", encoding="utf-8") as fh:
    w = csv.DictWriter(fh, fieldnames=cols)
    w.writeheader()
    for r in rows:
        w.writerow({c: r.get(c, "") for c in cols})
print("reports", len(rows), rows[0]["time_utc"], rows[-1]["time_utc"])

# 15-minute BTC candles from Hyperliquid for the same window
t0 = int((datetime.strptime(rows[0]["time_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) - timedelta(minutes=30)).timestamp() * 1000)
req = urllib.request.Request("https://api.hyperliquid.xyz/info", headers={"Content-Type": "application/json"},
                             data=json.dumps({"type": "candleSnapshot", "req": {"coin": "BTC", "interval": "15m", "startTime": t0}}).encode())
candles = json.loads(urllib.request.urlopen(req, timeout=30).read().decode("utf-8"))
with open(f"{OUT}/btc_candles_15m.csv", "w", newline="", encoding="utf-8") as fh:
    w = csv.writer(fh)
    w.writerow(["time_utc", "open", "high", "low", "close"])
    for c in candles:
        w.writerow([datetime.fromtimestamp(c["t"] / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), c["o"], c["h"], c["l"], c["c"]])
print("candles", len(candles), min(float(c["l"]) for c in candles), max(float(c["h"]) for c in candles))
