"""How long do price and open interest move in opposite directions, and what does price do afterwards?

Data (data\\btc.db, 5-minute grid):
  price          Binance BTCUSDT perp (the price stored with its open interest)
  open interest  Binance + Bybit, in BTC. Both have unbroken 5-minute history from Dec 1; OKX only
                 from Dec 12, so it is left out to keep the series consistent.
  flow           spot and perp taker net (buys - sells) from flow_1m, from Dec 10 on
  liquidations   from the liquidations table

Method:
  1. Every 5 minutes, compare price and open interest with LOOKBACK minutes earlier (default 60).
  2. A bar is "diverging" when price moved at least --min-px % one way and open interest at least
     --min-oi % the other way:
        price up,   OI down   "short covering"   rally fed by shorts closing, not new longs
        price down, OI up     "shorts piling in" decline with new shorts opening
     For comparison it also finds the same-direction cases:
        price up,   OI up     "new longs"
        price down, OI down   "long unwind"
  3. Consecutive diverging bars (gaps up to --gap minutes allowed) form one episode. The episode starts
     LOOKBACK minutes before its first diverging bar, where the move began.
  4. For each episode: duration, price and OI change, flow, liquidations, and what price did 1, 4 and
     12 hours after the episode ended: the change, the furthest it went back against the episode's
     move ("reversal") and the furthest it kept going ("continuation").
  5. A baseline: the same 1/4/12-hour changes from every 5-minute point, so the episode outcomes can
     be compared with what price does anyway.

Three weeks is a small sample: read the counts before the percentages. This describes past data;
it is not a trading signal.

Usage:  python research/oi_divergence.py [--lookback 60] [--min-px 0.3] [--min-oi 0.2] [--gap 15]
Writes research/out/oi_divergence.md and oi_divergence_episodes.csv.
"""
import argparse, bisect, csv, os, sqlite3, statistics
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DB = os.path.join(ROOT, "data", "btc.db")
OUT = os.path.join(HERE, "out")
EST = timezone(timedelta(hours=-5))
STEP = 300_000
HORIZONS = (1, 4, 12)   # hours after the episode
KINDS = {(1, -1): "short covering", (-1, 1): "shorts piling in", (1, 1): "new longs", (-1, -1): "long unwind"}
DIVERGENT = ("short covering", "shorts piling in")


def est(t, fmt="%a %b %d %I:%M %p"):
    return datetime.fromtimestamp(t / 1000, EST).strftime(fmt).replace(" 0", " ")


def load(con):
    """{ts: (price, oi_btc)} on the 5-minute grid where both venues are present."""
    rows = con.execute(
        "SELECT ts_ms, sum(oi_btc), max(CASE WHEN exchange='Binance' THEN price END) FROM oi "
        "WHERE exchange IN ('Binance','Bybit') AND ts_ms % ? = 0 GROUP BY ts_ms "
        "HAVING count(DISTINCT exchange) = 2 ORDER BY ts_ms", (STEP,)).fetchall()
    return {t: (px, oi) for t, oi, px in rows if px}


def flow(con, a, b):
    n, perp, spot = con.execute(
        "SELECT count(DISTINCT minute_ms), sum(CASE WHEN market='perp' THEN net_usd END), "
        "sum(CASE WHEN market='spot' THEN net_usd END) FROM flow_1m WHERE minute_ms >= ? AND minute_ms < ?",
        (a, b)).fetchone()
    return (perp, spot) if n >= (b - a) / 60_000 * 0.8 else (None, None)


def liqs(con, a, b):
    return con.execute("SELECT coalesce(sum(CASE WHEN side='LONG' THEN usd END),0), coalesce(sum(CASE WHEN side='SHORT' THEN usd END),0) "
                       "FROM liquidations WHERE ts_ms >= ? AND ts_ms < ? AND symbol IN ('BTCUSDT','BTC')", (a, b)).fetchone()


def classify(series, lookback, min_px, min_oi):
    """[(ts, kind)] for every bar whose change vs `lookback` minutes ago passes both thresholds."""
    out = []
    for t, (px, oi) in series.items():
        prev = series.get(t - lookback * 60_000)
        if not prev:
            continue
        dp, doi = (px / prev[0] - 1) * 100, (oi / prev[1] - 1) * 100
        if abs(dp) >= min_px and abs(doi) >= min_oi:
            out.append((t, KINDS[(1 if dp > 0 else -1, 1 if doi > 0 else -1)]))
    return out


def episodes(flags, gap_min, lookback, series):
    """Join same-type bars into episodes: a bar joins the open episode of its type when it is within
    gap_min of that episode's last bar or its window overlaps the episode. A bar of another type closes
    the open episodes of the other types. Episodes whose whole move no longer matches their type
    (price or OI ended up the other way from start to end) are dropped; the count is returned."""
    open_, done = {}, []
    for t, kind in flags:
        for k in [k for k in open_ if k != kind]:
            done.append(open_.pop(k))
        e = open_.get(kind)
        if e and (t - e["last"] <= gap_min * 60_000 + STEP or t - lookback * 60_000 <= e["last"]):
            e["last"] = t; e["bars"] += 1
        else:
            if e:
                done.append(e)
            open_[kind] = {"kind": kind, "first": t, "last": t, "bars": 1, "start": t - lookback * 60_000}
    done += open_.values()
    kept, dropped = [], 0
    for e in sorted(done, key=lambda e: e["start"]):
        e["end"] = e["last"]
        (p0, o0), (p1, o1) = series[e["start"]], series[e["end"]]
        want = [d for d, n in KINDS.items() if n == e["kind"]][0]
        if (1 if p1 > p0 else -1, 1 if o1 > o0 else -1) == want:
            kept.append(e)
        else:
            dropped += 1
    return kept, dropped


def after(series, times, t, hours):
    """Price change % from t to t+hours, plus the extremes reached in between."""
    p0 = series[t][0]
    i, j = bisect.bisect_right(times, t), bisect.bisect_right(times, t + hours * 3_600_000)
    window = [series[x][0] for x in times[i:j]]
    if not window or times[j - 1] < t + hours * 3_600_000 - STEP:   # not enough data after t yet
        return None
    return ((window[-1] / p0 - 1) * 100, (max(window) / p0 - 1) * 100, (min(window) / p0 - 1) * 100)


def measure(con, series, times, e):
    p0, o0 = series[e["start"]]
    p1, o1 = series[e["end"]]
    up = p1 > p0
    perp, spot = flow(con, e["start"], e["end"])
    ll, ls = liqs(con, e["start"], e["end"])
    m = {"kind": e["kind"], "start_est": est(e["start"]), "end_est": est(e["end"]),
         "hours": round((e["end"] - e["start"]) / 3_600_000, 2), "price_start": round(p0), "price_end": round(p1),
         "price_pct": round((p1 / p0 - 1) * 100, 2), "oi_btc": round(o1 - o0), "oi_pct": round((o1 / o0 - 1) * 100, 2),
         "perp_net_M": round(perp / 1e6, 1) if perp is not None else None,
         "spot_net_M": round(spot / 1e6, 1) if spot is not None else None,
         "longs_liq_M": round(ll / 1e6, 1), "shorts_liq_M": round(ls / 1e6, 1)}
    for h in HORIZONS:
        r = after(series, times, e["end"], h)
        if r is None:
            continue
        chg, hi, lo = r
        m[f"chg_{h}h"] = round(chg, 2)
        # reversal = furthest back against the episode's move; continuation = furthest further along it
        m[f"rev_{h}h"] = round(-lo if up else hi, 2)
        m[f"cont_{h}h"] = round(hi if up else -lo, 2)
    return m


def against(m, h):
    """Did price, h hours after the episode, sit back against the episode's move?"""
    c = m.get(f"chg_{h}h")
    return None if c is None else (c < 0) == (m["price_pct"] > 0)


def pair_rows(eps):
    """Divergence vs the same-direction move with OI agreeing: share of episodes where price was back
    against the move 4h/12h later, and median reversal/continuation in 12h."""
    rows = []
    for div, same, label in (("short covering", "new longs", "rallies"), ("shorts piling in", "long unwind", "drops")):
        for kind in (div, same):
            g = [m for m in eps if m["kind"] == kind]
            cells = [kind, str(len(g))]
            for h in (4, 12):
                v = [x for x in (against(m, h) for m in g) if x is not None]
                cells.append(f"{sum(v) / len(v) * 100:.0f}% of {len(v)}" if v else "–")
            for key in ("rev_12h", "cont_12h"):
                v = [m[key] for m in g if m.get(key) is not None]
                cells.append(f"{statistics.median(v):+.2f}" if v else "–")
            rows.append((label, cells))
    return rows


def compare(con, series, times, lookback, a):
    raw, _ = episodes(classify(series, lookback, a.min_px, a.min_oi), a.gap, lookback, series)
    return pair_rows([measure(con, series, times, e) for e in raw])


def q(vals):
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return "–"
    if len(vals) < 4:
        return f"median {statistics.median(vals):+.2f}"
    a, b, c = statistics.quantiles(vals, n=4)
    return f"median {b:+.2f} (middle half {a:+.2f} to {c:+.2f})"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lookback", type=int, default=60, help="minutes to compare against (default 60)")
    ap.add_argument("--min-px", type=float, default=0.3, help="minimum price move %% over the lookback")
    ap.add_argument("--min-oi", type=float, default=0.2, help="minimum open-interest move %% over the lookback")
    ap.add_argument("--gap", type=int, default=30, help="minutes of non-diverging bars allowed inside one episode")
    a = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    series = load(con)
    times = sorted(series)
    raw, dropped = episodes(classify(series, a.lookback, a.min_px, a.min_oi), a.gap, a.lookback, series)
    eps = [measure(con, series, times, e) for e in raw]
    pairs = {lb: compare(con, series, times, lb, a) for lb in sorted({30, a.lookback, 120})}

    # baseline: what price does from any 5-minute point
    base = {h: [r[0] for t in times if (r := after(series, times, t, h))] for h in HORIZONS}
    base_abs = {h: [abs(x) for x in v] for h, v in base.items()}

    os.makedirs(OUT, exist_ok=True)
    cols = list(eps[0].keys()) if eps else []
    for m in eps:
        cols += [k for k in m if k not in cols]
    with open(os.path.join(OUT, "oi_divergence_episodes.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, cols); w.writeheader(); w.writerows(eps)

    days = (times[-1] - times[0]) / 86_400_000
    md = ["# Price vs open interest: divergence study", "",
          f"Made {datetime.now(EST):%b %d %Y %I:%M %p} EST by `research/oi_divergence.py`. Data {est(times[0])} to {est(times[-1])} EST "
          f"({days:.1f} days, {len(times):,} five-minute points). Price = Binance perp; open interest = Binance + Bybit.", "",
          f"Settings: a bar counts when price moved ≥ {a.min_px}% and open interest ≥ {a.min_oi}% over the last {a.lookback} min; "
          f"bars up to {a.gap} min apart join one episode, which starts {a.lookback} min before its first bar.", "",
          "**Small sample: read the counts first.** Past behaviour in three weeks of data, not a trading signal.", "",
          f"{len(eps)} episodes kept; {dropped} dropped because their overall move from start to end no longer matched their type.", "",
          "## The fair test: divergence vs the same move with open interest agreeing", "",
          "The period was a strong downtrend, so most rallies reversed whatever open interest did. To see whether the "
          "divergence adds anything, compare each divergence with the same-direction move where open interest agreed. "
          "'Back against' = price 4h / 12h after the episode ended was on the other side of the episode's last price. "
          "Episodes can overlap in time, so they are not fully independent.", ""]
    for lb, rows in pairs.items():
        md += [f"**{lb}-minute window**", "",
               "| Move | Type | Episodes | Back against after 4h | Back against after 12h | Median reversal 12h % | Median continuation 12h % |",
               "|---|---|---|---|---|---|---|"]
        md += [f"| {label} | " + " | ".join(cells) + " |" for label, cells in rows]
        md.append("")
    md += ["## Summary by type", "",
          "Reversal = furthest price went back against the episode's move after it ended (%, positive = it did reverse). "
          "Continuation = furthest it kept going the same way. Both from the episode's last price.", ""]
    md += ["| Type | Episodes | Duration (hours) | Price move % | OI move % | "
           + " | ".join(f"Reversal in {h}h %" for h in HORIZONS) + " | " + " | ".join(f"Continuation in {h}h %" for h in HORIZONS) + " |",
           "|---|---|---|---|---|" + "---|" * (2 * len(HORIZONS))]
    for kind in list(DIVERGENT) + [k for k in KINDS.values() if k not in DIVERGENT]:
        g = [m for m in eps if m["kind"] == kind]
        if not g:
            md.append(f"| {kind} | 0 |" + " |" * (3 + 2 * len(HORIZONS)))
            continue
        md.append(f"| {kind}{' (divergence)' if kind in DIVERGENT else ''} | {len(g)} | {q(m['hours'] for m in g)} | "
                  f"{q(m['price_pct'] for m in g)} | {q(m['oi_pct'] for m in g)} | "
                  + " | ".join(q(m.get(f'rev_{h}h') for m in g) for h in HORIZONS) + " | "
                  + " | ".join(q(m.get(f'cont_{h}h') for m in g) for h in HORIZONS) + " |")
    md += ["", "## Baseline: price from any 5-minute point", "",
           "| Horizon | Change % | Size of move (ignoring direction) % |", "|---|---|---|"]
    for h in HORIZONS:
        md.append(f"| {h}h | {q(base[h])} | {q(base_abs[h])} |")
    md += ["", "Compare the episodes' reversal/continuation with the baseline size of move: a reversal no bigger than an ordinary "
           "move of that length says little.", ""]
    for kind in DIVERGENT:
        g = [m for m in eps if m["kind"] == kind]
        md += [f"## Every '{kind}' episode", "",
               "| Start (EST) | End (EST) | Hours | Price | Price % | OI BTC | OI % | Perp net $M | Spot net $M | Shorts liq $M | Longs liq $M | "
               + " | ".join(f"{h}h after %" for h in HORIZONS) + " | Reversal 12h % | Continuation 12h % |",
               "|---|---|---|---|---|---|---|---|---|---|---|" + "---|" * (len(HORIZONS) + 2)]
        fmt = lambda v: "–" if v is None else (f"{v:+,}" if isinstance(v, (int, float)) else str(v))
        for m in g:
            md.append(f"| {m['start_est']} | {m['end_est']} | {m['hours']} | {m['price_start']:,} → {m['price_end']:,} | {fmt(m['price_pct'])} | "
                      f"{fmt(m['oi_btc'])} | {fmt(m['oi_pct'])} | {fmt(m['perp_net_M'])} | {fmt(m['spot_net_M'])} | {m['shorts_liq_M']} | {m['longs_liq_M']} | "
                      + " | ".join(fmt(m.get(f'chg_{h}h')) for h in HORIZONS) + f" | {fmt(m.get('rev_12h'))} | {fmt(m.get('cont_12h'))} |")
        md.append("")
    with open(os.path.join(OUT, "oi_divergence.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(md) + "\n")
    print(f"{len(eps)} episodes ({', '.join(f'{k}: {sum(m['kind'] == k for m in eps)}' for k in KINDS.values())})")
    print(f"wrote {os.path.join(OUT, 'oi_divergence.md')}")


if __name__ == "__main__":
    main()
