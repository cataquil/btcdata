# btcdata: BTC liquidation, order-flow and open-interest logger

[![tests](https://github.com/cataquil/btcdata/actions/workflows/tests.yml/badge.svg)](https://github.com/cataquil/btcdata/actions/workflows/tests.yml)

Background loggers that record Bitcoin derivatives market data from public exchange APIs into a local
SQLite database, a small local web server with two live dashboards, and research scripts that rebuild
historical order books around liquidation flushes.

No exchange accounts or API keys are needed. Everything uses public websocket/REST endpoints and
free public data files.

## What it collects

| Script | What | Sources |
|---|---|---|
| `liq_stream.py` | Every liquidation (executed) | Binance, Bybit, OKX, Gate, Bitget, Hyperliquid |
| `spot_monitor.py` | Large taker orders (spot ≥ $10k, perp ≥ $100k) and per-minute taker buy/sell volume (CVD) for spot and perp | Coinbase, Binance, Bybit, Hyperliquid (spot); Binance, Bybit, OKX, Gate, Bitget, Hyperliquid (perp) |
| `hl_liq_levels.py` | Hyperliquid liquidation-level map built from real wallet positions (leaderboard + active traders), every 5 min | Hyperliquid |
| `oi_logger.py` | BTC perp open interest every minute, plus 5-minute history backfill | Binance, Bybit, OKX, Gate, Bitget, Hyperliquid |
| `poly_recorder.py` | Best bid/ask of the 5-minute BTC Up/Down market every few seconds (read-only) | Polymarket, Binance |
| `research/check_capture.py` | Hourly check of our per-minute volume against each exchange's candles, repairing missing or short minutes where possible | all venues above |
| `btc_server.py` | Local web server for the dashboards (read-only on the database) | `data/btc.db` |

Everything is written to `data/btc.db` (SQLite, WAL mode). See the docstring at the top of `btcdb.py`
for the tables. Most loggers also write CSV copies into `data/`.

### Dashboards (served by `btc_server.py`)

- **BTC Flow**, http://localhost:8000: price, liquidations, spot/perp CVD and open interest, with
  1m/5m/15m/1h/4h bars, history from the database plus live websocket feeds in the browser.
- **Liquidation map**, http://localhost:8000/map: Hyperliquid liquidation levels above and below price.

The server binds to `127.0.0.1` only, so nothing is exposed to the network.

## Requirements

- **Python 3.12** (what it is developed and tested on; 3.10+ will probably work).
- **Windows 10/11** for the service scripts in `services/` (PowerShell). The Python scripts are
  cross-platform. Keeping the PC awake (`keep_awake.py`) is Windows-only and does nothing elsewhere.
- **curl** on PATH (built into Windows 10+), used by the order-book research scripts.
- **Network access to the exchanges.** Binance and Bybit block connections from some countries,
  including the US (HTTP 451/403). From there those feeds stay empty unless you connect through a
  region they serve. The loggers keep retrying, so they start working once access is available.

## Setup

```powershell
git clone <this repo> btcdata
cd btcdata
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
code .                                # open in VS Code
```

VS Code picks up `.venv` automatically (`.vscode/settings.json`). The **Run and Debug** panel has a
launch configuration for each script.

The `data/` and `logs/` folders and the database are created on first run.

## Running

### All services in the background (Windows)

```powershell
.\services\services.ps1 start            # start all seven (hidden windows)
.\services\services.ps1 status           # running?, uptime, last log line, errors
.\services\services.ps1 restart btc_server
.\services\services.ps1 logs oi_logger
.\services\services.ps1 stop
```

If PowerShell blocks scripts: `powershell -ExecutionPolicy Bypass -File .\services\services.ps1 status`.

`services.ps1` uses `$env:BTC_PYTHON` if set, else `.venv\Scripts\python.exe`, else `python` on PATH.
Logs go to `logs/`, and each start keeps the previous log under a timestamped name.

To start the services automatically one minute after Windows sign-in (Task Scheduler):

```powershell
powershell -ExecutionPolicy Bypass -File .\services\install_autostart.ps1          # install
powershell -ExecutionPolicy Bypass -File .\services\install_autostart.ps1 -Remove  # uninstall
```

### Individually (any OS)

```bash
python liq_stream.py BTCUSDT --csv data/liquidations.csv
python spot_monitor.py --csv --quiet
python hl_liq_levels.py --range-pct 50
python oi_logger.py
python poly_recorder.py
python research/check_capture.py --every 60
python btc_server.py            # then open http://localhost:8000
```

Each script's options are in the docstring at its top (`python <script> --help` works for most).

### Terminal tools

- `perp_monitor.py`: color-coded tape of large perp trades on six exchanges (prints only, no logging).
- `spot_monitor.py` without `--quiet` prints the spot tape the same way.

## Order-book research (`quotes/`)

Scripts that rebuild the BTC perp order book around a liquidation flush from the exchanges' free
daily recordings, and compare flushes with each other.

| Script | Purpose |
|---|---|
| `quote_history.py` | Bybit 200-level book (≈100 ms updates) → bid/ask/depth CSV at any step |
| `okx_quote_history.py` | OKX 400-level book → same columns |
| `fetch_sample.py` | Collect Bybit + OKX + Binance depth for one window into `quotes/samples/<name>/` (rerun until each exchange has posted the day) |
| `grab_sample.py` | Older version of the above that polls until the files exist. Don't run it at the same time as `fetch_sample.py` for the same day |
| `compare_samples.py` | Measure every sample the same way (liquidations, CVD, OI change, price impact per $ sold, bid refill ratio, book imbalance, bounce) → `quotes/samples/comparison.md` |
| `iceberg.py` | Replays the raw Bybit book against Bybit trades to find levels that reload after being hit (iceberg / absorption). Used by `compare_samples.py` |

The exchanges post each UTC day's files a few hours after it ends. The raw downloads are large
(Bybit about 0.3–0.4 GB/day, OKX about 0.6–1.1 GB/day compressed) and kept in `quotes/raw/`, which git ignores.

Notes:
- Bybit's recording holds only the nearest 200 price levels (about $20 each side of BTC), so its
  "0.5%" depth columns are really the whole visible book.
- Flow and open-interest measures need the loggers to have been running at the time of the sample.

## Tests

```powershell
pip install -r requirements-dev.txt
python -m pytest                 # all tests, about a second
python -m pytest --cov           # with a coverage report
python -m pytest tests/test_iceberg.py -v
```

VS Code: the **Testing** panel (flask icon) finds the tests automatically.

The tests never touch the network. `pytest-socket` blocks every connection except to this machine,
and the websocket feeds run against a fake socket (`tests/conftest.py`) that replays saved exchange
messages from `tests/fixtures/`. What is covered:

| File | Checks |
|---|---|
| `test_btcdb.py` | schema, open-interest live-vs-history precedence, two-part minutes adding up, the Writer keeping rows when the database can't be opened, CSV import |
| `test_liq_stream.py` | each venue's liquidation side and size (Binance, OKX contracts, Gate negative size, Bitget USDT amount), OKX replay de-duplication, CSV/database rows |
| `test_spot_monitor.py` | Coinbase maker→taker side flip, OKX/Gate contract sizes, Bitget snapshot skipping, fill grouping, per-minute totals, Binance gap filling |
| `test_capture_repair.py` | short and missing minutes are repaired, never lowered, backed up first; the service resumes from its checkpoint |
| `test_oi_logger.py` | every venue's open-interest parsing, missing prices, failing venues, Binance history windows (≤ 500 points), Bybit cursor paging |
| `test_iceberg.py` | a made-up book where one level reloads (iceberg), one just shrinks, and one price is never shown (flash) |
| `test_compare_samples.py` | flush / low / retest detection and labelling, the 20-minute and 0.25% rules |

When an exchange changes its message format, add the new message to `tests/fixtures/` and a test for it.

## `dashboard/`

`build_history.py` and `build_sheet.py` build a spreadsheet from the CSVs and logs, for upload to
Google Sheets. `dashboard/out/hl_btc_history.csv` holds Hyperliquid map history from before the
database existed and is used by the `/map` page.

## Project layout

```
btc_server.py  btc_flow.html  liq_map.html     web server + the two pages
btcdb.py                                       SQLite schema and writer shared by the loggers
liq_stream.py  spot_monitor.py  hl_liq_levels.py  oi_logger.py   loggers
poly_recorder.py                               Polymarket order-book logger
research/                                      capture check and repair, OI divergence study
perp_monitor.py                                terminal tape
keep_awake.py                                  stops Windows sleeping while loggers run
services/                                      start/stop/status + autostart (PowerShell)
quotes/                                        order-book research
dashboard/                                     spreadsheet export
data/  logs/                                   created at runtime (git-ignored)
```

## Changes

See [CHANGELOG.md](CHANGELOG.md).

## License

MIT. See [LICENSE](LICENSE).

## Disclaimer

For research and education. Exchange data can be incomplete: Binance, OKX and Bitget throttle
their liquidation feeds, and the Hyperliquid map only covers the wallets it scans. Nothing here is
trading advice.
