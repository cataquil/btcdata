"""Record Polymarket's "Bitcoin Up or Down" 5-minute market: the current window's best bid and ask for
Up and Down every few seconds, with Binance's BTC perp mid at the same moment, into btc.db (poly_book).

    python poly_recorder.py [--every 2]

Read-only: public order books, no account, no orders.
"""
import argparse
import json
import time
import urllib.request

import btcdb

UA = {"User-Agent": "btcdata-research/1.0", "Content-Type": "application/json"}
W = 300                                     # window length, seconds


def http(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers=UA)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def tokens(window_s):
    """(up_token, down_token) for the window starting at window_s, or None if it is not listed yet."""
    ev = http(f"https://gamma-api.polymarket.com/events?slug=btc-updown-5m-{window_s}")
    if not ev:
        return None
    m = ev[0]["markets"][0]
    ids = json.loads(m["clobTokenIds"])
    outcomes = json.loads(m["outcomes"])
    return ids[outcomes.index("Up")], ids[outcomes.index("Down")]


def top(book):
    bids = [(float(l["price"]), float(l["size"])) for l in book.get("bids", [])]
    asks = [(float(l["price"]), float(l["size"])) for l in book.get("asks", [])]
    b = max(bids) if bids else (None, None)
    a = min(asks) if asks else (None, None)
    return b[0], a[0], b[1], a[1]


def binance_mid():
    d = http("https://fapi.binance.com/fapi/v1/ticker/bookTicker?symbol=BTCUSDT")
    return (float(d["bidPrice"]) + float(d["askPrice"])) / 2


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--every", type=float, default=2.0, help="seconds between snapshots")
    args = ap.parse_args()
    db = btcdb.Writer()
    print(f"recording Polymarket BTC 5-minute Up/Down top of book every {args.every:g}s to {btcdb.DB_PATH} (poly_book)", flush=True)
    cache, rows, fails, last_report = {}, 0, 0, 0.0
    while True:
        t = time.time()
        w = int(t) // W * W
        try:
            if w not in cache:
                cache = {w: tokens(w)}                 # only the current window is needed
            ids = cache[w]
            if ids:
                books = {b["asset_id"]: b for b in http("https://clob.polymarket.com/books", [{"token_id": i} for i in ids])}
                up, down = top(books.get(ids[0], {})), top(books.get(ids[1], {}))
                try:
                    mid = binance_mid()
                except Exception:
                    mid = None
                db.add("poly_book", (int(t * 1000), w * 1000, *up, *down, mid))
                rows += 1
            if fails:
                print(f"{time.strftime('%H:%M:%SZ', time.gmtime())} back after {fails} failed snapshot(s)", flush=True)
            fails = 0
        except Exception as e:
            fails += 1
            if fails in (1, 10) or fails % 300 == 0:
                print(f"{time.strftime('%H:%M:%SZ', time.gmtime())} snapshot failed ({fails} in a row): {e!r}", flush=True)
        if t - last_report >= 300:
            ids = cache.get(w)
            state = "window not listed yet" if not ids else "ok"
            print(f"{time.strftime('%H:%M:%SZ', time.gmtime())} {rows} snapshots so far; window {time.strftime('%H:%M', time.gmtime(w))}Z {state}", flush=True)
            last_report = t
        if w in cache and cache[w] is None:
            del cache[w]                               # not listed yet: ask again next time
        time.sleep(max(0.2, args.every - (time.time() - t)))


if __name__ == "__main__":
    main()
