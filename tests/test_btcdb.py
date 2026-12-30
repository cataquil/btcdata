"""btcdb.py: schema, insert rules and the never-raising Writer."""
import os

import btcdb

TABLES = {"liquidations", "spot_trades", "perp_trades", "hl_levels", "hl_summary", "flow_1m", "oi", "poly_book"}
VIEWS = {"liquidations_v", "spot_trades_v", "perp_trades_v", "oi_v", "flow_1m_v"}


def names(con, kind):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = ?", (kind,))}


def test_fresh_database_has_every_table_and_view(con):
    assert TABLES <= names(con, "table")
    assert VIEWS <= names(con, "view")
    assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_connect_twice_is_harmless(db_path):
    btcdb.connect(db_path).close()
    con = btcdb.connect(db_path)          # CREATE ... IF NOT EXISTS must not fail on a second run
    assert TABLES <= names(con, "table")
    con.close()


def test_every_insert_statement_matches_its_table(con):
    rows = {
        "liquidations": (1, "Binance", "BTCUSDT", "LONG", 0.5, 50000.0, 25000.0),
        "spot_trades": (1, "Coinbase", "BUY", 1.0, 50000.0, 50000.0, 3),
        "perp_trades": (1, "Bybit", "SELL", 2.0, 50000.0, 100000.0, 4),
        "hl_levels": (1, 50000.0, 49000.0, 49250.0, "LONG", 1e6, 7),
        "oi": (1, "Binance", 100.0, 5e6, 50000.0, "live"),
        "oi_hist": (2, "Binance", 100.0, 5e6, 50000.0, "hist"),
        "hl_summary": (1, 50000.0, 10, 5, 8, 1e7, 2e7, 1e6, 2e6),
        "flow_1m": (60000, "perp", "OKX", 10.0, 4.0, 6.0, 2, 50000.0),
        "poly_book": (1, 0, 0.55, 0.56, 100.0, 80.0, 0.44, 0.45, 80.0, 100.0, 50000.0),
    }
    assert set(rows) == set(btcdb.INSERT), "a new INSERT needs a row here"
    with con:
        for table, row in rows.items():
            con.execute(btcdb.INSERT[table], row)


def oi_rows(con):
    return con.execute("SELECT ts_ms, exchange, oi_btc, source FROM oi ORDER BY ts_ms").fetchall()


def test_live_open_interest_replaces_history(con):
    with con:
        con.execute(btcdb.INSERT["oi_hist"], (60000, "Bybit", 1.0, None, None, "hist"))
        con.execute(btcdb.INSERT["oi"], (60000, "Bybit", 2.0, None, None, "live"))
    assert oi_rows(con) == [(60000, "Bybit", 2.0, "live")]


def test_history_never_overwrites_live_open_interest(con):
    with con:
        con.execute(btcdb.INSERT["oi"], (60000, "Bybit", 2.0, None, None, "live"))
        con.execute(btcdb.INSERT["oi_hist"], (60000, "Bybit", 1.0, None, None, "hist"))
    assert oi_rows(con) == [(60000, "Bybit", 2.0, "live")]


def test_a_minute_written_in_two_parts_is_added_up(con):
    ins = btcdb.INSERT["flow_1m"]
    with con:
        con.execute(ins, (60000, "spot", "Coinbase", 100.0, 40.0, 60.0, 3, 50000.0))
        con.execute(ins, (60000, "spot", "Coinbase", 10.0, 20.0, -10.0, 2, 50010.0))
    row = con.execute("SELECT buy_usd, sell_usd, net_usd, trades, close FROM flow_1m").fetchone()
    assert row == (110.0, 60.0, 50.0, 5, 50010.0)   # sums, and the later close


def test_writer_writes_rows(db_path):
    w = btcdb.Writer(db_path)
    w.add("liquidations", (1, "OKX", "BTCUSDT", "SHORT", 0.1, 50000.0, 5000.0))
    w.add_many("liquidations", [(2, "OKX", "BTCUSDT", "LONG", 0.2, 50000.0, 10000.0)] * 2)
    assert w.pending == []
    assert w.con.execute("SELECT count(*) FROM liquidations").fetchone()[0] == 3


def test_writer_keeps_rows_when_the_database_cannot_open_and_retries(tmp_path, capsys):
    blocker = tmp_path / "not_a_folder"
    blocker.write_text("a file where the data folder should be")
    w = btcdb.Writer(str(blocker / "btc.db"))
    row = (1, "Gate", "BTCUSDT", "LONG", 1.0, 50000.0, 50000.0)
    w.add("liquidations", row)                       # must not raise
    assert w.pending == [("liquidations", row)]
    assert "row(s) kept for retry" in capsys.readouterr().out

    w.path = str(tmp_path / "ok" / "btc.db")          # the problem goes away
    w.flush()
    assert w.pending == []
    assert w.con.execute("SELECT count(*) FROM liquidations").fetchone()[0] == 1


def test_ms_parses_every_timestamp_format():
    assert btcdb._ms("1970-01-01 00:01") == 60_000
    assert btcdb._ms("1970-01-01 00:00:01") == 1_000
    assert btcdb._ms(" 1970-01-01 00:00:01.250 ") == 1_250


def test_import_csvs_adds_only_rows_older_than_the_database(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (data / "liquidations.csv").write_text(
        "time_utc,exchange,symbol,liquidated,qty,price,usd\n"
        "1970-01-01 00:00:01,Binance,BTCUSDT,LONG,1,100,100\n"
        "1970-01-01 00:00:09,Binance,BTCUSDT,LONG,1,100,100\n", encoding="utf-8")
    monkeypatch.setattr(btcdb, "DATA", str(data))
    monkeypatch.setattr(btcdb, "DB_PATH", str(data / "btc.db"))
    monkeypatch.setattr(btcdb.connect, "__defaults__", (str(data / "btc.db"),))
    con = btcdb.connect()
    with con:   # the logger already wrote a row at 5 s: only the CSV row before it is imported
        con.execute(btcdb.INSERT["liquidations"], (5000, "Bybit", "BTCUSDT", "SHORT", 1.0, 100.0, 100.0))
    con.close()

    btcdb.import_csvs()
    btcdb.import_csvs()     # safe to repeat

    con = btcdb.connect()
    assert [r[0] for r in con.execute("SELECT ts_ms FROM liquidations ORDER BY ts_ms")] == [1000, 5000]
    con.close()
    assert os.path.exists(data / "btc.db")


def test_a_later_part_without_a_close_keeps_the_stored_close(con):
    sql = btcdb.INSERT["flow_1m"]
    con.execute(sql, (60_000, "perp", "Binance", 100.0, 0.0, 100.0, 1, 50000.0))
    con.execute(sql, (60_000, "perp", "Binance", 0.0, 40.0, -40.0, 1, None))
    assert con.execute("SELECT buy_usd, sell_usd, trades, close FROM flow_1m").fetchone() == (100.0, 40.0, 2, 50000.0)
