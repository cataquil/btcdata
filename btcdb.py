"""Shared SQLite store for the BTC loggers: data\\btc.db in the project folder (created on first run)

Tables (times are UTC milliseconds; the *_v views add readable UTC and EST columns):
  liquidations  every liquidation liq_stream.py logs
  spot_trades   spot taker orders >= $10k from spot_monitor.py
  perp_trades   perp taker orders >= $100k (Binance, Bybit, Hyperliquid) from spot_monitor.py
  hl_levels     Hyperliquid liquidation levels per $250 bucket, every 5 min, from hl_liq_levels.py
  hl_summary    one row per hl_liq_levels.py report: price, positions, value at risk within 5%
  flow_1m       per-minute taker buy/sell volume per venue, spot and perp, from spot_monitor.py
  oi            BTC perp open interest per venue, every minute from oi_logger.py (plus 5-minute history)
  poly_book     Polymarket 5-minute BTC Up/Down: best bid/ask every few seconds, from poly_recorder.py

WAL mode lets several loggers write and a browser/query tool read at the same time. Writes never
raise into the caller: if the database is busy the rows are kept and retried on the next write.
Run this file directly to import the existing CSVs. Only CSV rows older than the oldest row already
in each table are added, so it is safe to repeat (the loggers write new rows to both):
  python btcdb.py
"""
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))   # the project folder
DATA = os.path.join(ROOT, "data")                     # btc.db and every CSV
DB_PATH = os.path.join(DATA, "btc.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS liquidations (
  ts_ms INTEGER NOT NULL, exchange TEXT NOT NULL, symbol TEXT NOT NULL,
  side TEXT NOT NULL,            -- LONG = a long was liquidated, SHORT = a short was
  qty REAL NOT NULL, price REAL NOT NULL, usd REAL NOT NULL);
CREATE INDEX IF NOT EXISTS liq_ts ON liquidations(ts_ms);

CREATE TABLE IF NOT EXISTS spot_trades (
  ts_ms INTEGER NOT NULL, exchange TEXT NOT NULL,
  side TEXT NOT NULL,            -- taker side: BUY or SELL
  qty REAL NOT NULL, price REAL NOT NULL, usd REAL NOT NULL, fills INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS spot_ts ON spot_trades(ts_ms);

CREATE TABLE IF NOT EXISTS perp_trades (
  ts_ms INTEGER NOT NULL, exchange TEXT NOT NULL,
  side TEXT NOT NULL,            -- taker side: BUY or SELL
  qty REAL NOT NULL, price REAL NOT NULL, usd REAL NOT NULL, fills INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS perp_ts ON perp_trades(ts_ms);

-- hl_liq_levels.py, every 5 minutes: liquidation value of tracked Hyperliquid positions per
-- $250 price bucket within 15% of price, plus one summary row per report
CREATE TABLE IF NOT EXISTS hl_levels (
  ts_ms INTEGER NOT NULL, mid REAL NOT NULL, bucket_low REAL NOT NULL, bucket_high REAL NOT NULL,
  side TEXT NOT NULL,            -- LONG = longs liquidated at this price, SHORT = shorts
  liq_usd REAL NOT NULL, wallets INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS hl_levels_ts ON hl_levels(ts_ms);
CREATE TABLE IF NOT EXISTS hl_summary (
  ts_ms INTEGER PRIMARY KEY, mid REAL NOT NULL, wallets_scanned INTEGER, wallets INTEGER, positions INTEGER,
  long_usd REAL, short_usd REAL,           -- open position value
  long_liq_5pct REAL, short_liq_5pct REAL  -- liquidation value within 5% of price
);

CREATE TABLE IF NOT EXISTS flow_1m (
  minute_ms INTEGER NOT NULL, market TEXT NOT NULL, exchange TEXT NOT NULL,
  buy_usd REAL NOT NULL, sell_usd REAL NOT NULL, net_usd REAL NOT NULL,
  trades INTEGER NOT NULL, close REAL,
  PRIMARY KEY (minute_ms, market, exchange));

-- oi_logger.py: open interest of the BTC USDT perp on each venue. source = 'live' (polled each
-- minute) or 'hist' (the venue's own 5-minute history, used to fill the past and any gaps)
CREATE TABLE IF NOT EXISTS oi (
  ts_ms INTEGER NOT NULL, exchange TEXT NOT NULL,
  oi_btc REAL NOT NULL, oi_usd REAL, price REAL, source TEXT NOT NULL,
  PRIMARY KEY (ts_ms, exchange));

-- poly_recorder.py: the current Polymarket "Bitcoin Up or Down" 5-minute window's top of book every
-- few seconds, with Binance's BTC perp mid at the same moment. window_ms = window start. Prices 0..1.
CREATE TABLE IF NOT EXISTS poly_book (
  ts_ms INTEGER NOT NULL, window_ms INTEGER NOT NULL,
  up_bid REAL, up_ask REAL, up_bid_size REAL, up_ask_size REAL,
  down_bid REAL, down_ask REAL, down_bid_size REAL, down_ask_size REAL,
  btc_mid REAL);
CREATE INDEX IF NOT EXISTS poly_book_ts ON poly_book(ts_ms);

CREATE VIEW IF NOT EXISTS liquidations_v AS
  SELECT datetime(ts_ms / 1000, 'unixepoch') AS time_utc, datetime(ts_ms / 1000, 'unixepoch', '-5 hours') AS time_est, *
  FROM liquidations;
CREATE VIEW IF NOT EXISTS spot_trades_v AS
  SELECT datetime(ts_ms / 1000, 'unixepoch') AS time_utc, datetime(ts_ms / 1000, 'unixepoch', '-5 hours') AS time_est, *
  FROM spot_trades;
CREATE VIEW IF NOT EXISTS perp_trades_v AS
  SELECT datetime(ts_ms / 1000, 'unixepoch') AS time_utc, datetime(ts_ms / 1000, 'unixepoch', '-5 hours') AS time_est, *
  FROM perp_trades;
CREATE VIEW IF NOT EXISTS oi_v AS
  SELECT datetime(ts_ms / 1000, 'unixepoch') AS time_utc, datetime(ts_ms / 1000, 'unixepoch', '-5 hours') AS time_est, *
  FROM oi;
CREATE VIEW IF NOT EXISTS flow_1m_v AS
  SELECT datetime(minute_ms / 1000, 'unixepoch') AS time_utc, datetime(minute_ms / 1000, 'unixepoch', '-5 hours') AS time_est, *
  FROM flow_1m;
"""

INSERT = {
    "liquidations": "INSERT INTO liquidations VALUES (?,?,?,?,?,?,?)",
    "spot_trades": "INSERT INTO spot_trades VALUES (?,?,?,?,?,?,?)",
    "perp_trades": "INSERT INTO perp_trades VALUES (?,?,?,?,?,?,?)",
    "hl_levels": "INSERT INTO hl_levels VALUES (?,?,?,?,?,?,?)",
    "oi": "INSERT OR REPLACE INTO oi VALUES (?,?,?,?,?,?)",          # live rows win over history
    "oi_hist": "INSERT OR IGNORE INTO oi VALUES (?,?,?,?,?,?)",      # history never overwrites live
    "hl_summary": "INSERT OR REPLACE INTO hl_summary VALUES (?,?,?,?,?,?,?,?,?)",
    "poly_book": "INSERT INTO poly_book VALUES (?,?,?,?,?,?,?,?,?,?,?)",
    # a minute can arrive in two parts (trades delayed past the writer's grace period): add them up
    "flow_1m": ("INSERT INTO flow_1m VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(minute_ms, market, exchange) DO UPDATE SET "
                "buy_usd = buy_usd + excluded.buy_usd, sell_usd = sell_usd + excluded.sell_usd, "
                "net_usd = net_usd + excluded.net_usd, trades = trades + excluded.trades, close = COALESCE(excluded.close, close)"),
}


def connect(path=DB_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, timeout=10)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(SCHEMA)
    return con


class Writer:
    """Buffered, never-raising writer for one process."""

    def __init__(self, path=DB_PATH):
        self.path = path
        self.con = None
        self.pending = []      # (table, row)
        self.warned = 0.0

    def add(self, table, row):
        self.pending.append((table, row))
        self.flush()

    def add_many(self, table, rows):
        self.pending.extend((table, r) for r in rows)
        self.flush()

    def flush(self):
        if not self.pending:
            return
        try:
            if self.con is None:
                self.con = connect(self.path)
            with self.con:
                for table, row in self.pending:
                    self.con.execute(INSERT[table], row)
            self.pending.clear()
        except Exception as e:
            if self.con is not None:
                try:
                    self.con.close()
                except Exception:
                    pass
                self.con = None
            if time.time() - self.warned > 60:
                print(f"database write failed ({e!r}); {len(self.pending)} row(s) kept for retry", flush=True)
                self.warned = time.time()


def _ms(s):
    """'YYYY-MM-DD HH:MM[:SS[.mmm]]' UTC -> epoch ms."""
    from datetime import datetime, timezone
    s = s.strip()
    fmt = {16: "%Y-%m-%d %H:%M", 19: "%Y-%m-%d %H:%M:%S"}.get(len(s), "%Y-%m-%d %H:%M:%S.%f")
    return int(datetime.strptime(s, fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)


def import_csvs():
    import csv
    con = connect()
    jobs = [
        ("liquidations", os.path.join(DATA, "liquidations.csv"),
         lambda r: (_ms(r["time_utc"]), r["exchange"], r["symbol"], r["liquidated"], float(r["qty"]), float(r["price"]), float(r["usd"]))),
        ("spot_trades", os.path.join(DATA, "spot_trades.csv"),
         lambda r: (_ms(r["time_utc"]), r["exchange"], r["side"], float(r["qty"]), float(r["price"]), float(r["usd"]), int(r["fills"]))),
        ("flow_1m", os.path.join(DATA, "flow_1m.csv"),
         lambda r: (_ms(r["minute_utc"]), r["market"], r["exchange"], float(r["buy_usd"]), float(r["sell_usd"]),
                    float(r["net_usd"]), int(r["trades"]), float(r["close"]))),
    ]
    for table, path, conv in jobs:
        if not os.path.exists(path):
            print(f"{table}: {path} not found, skipped")
            continue
        before = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        tcol = "minute_ms" if table == "flow_1m" else "ts_ms"
        first = con.execute(f"SELECT min({tcol}) FROM {table}").fetchone()[0]
        with open(path, newline="", encoding="utf-8") as fh, con:
            sql = INSERT[table]
            rows = (conv(r) for r in csv.DictReader(fh))
            con.executemany(sql, (r for r in rows if first is None or r[0] < first))
        after = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        print(f"{table}: {after - before:,} new rows imported, {after:,} total")
    con.close()
    print(f"database: {DB_PATH}")


if __name__ == "__main__":
    import_csvs()
