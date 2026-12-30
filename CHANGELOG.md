# Changelog

## 2026-12-30

### Data capture
- **Binance gap filling** (`spot_monitor.py`): Binance numbers its trades, so skipped trades are now noticed and fetched
  from its REST API, and duplicates after a reconnect are ignored. Before this, dropped connections in busy minutes had
  cost about 9% of Binance perp volume (measured 2026-12-23). Gaps over 200,000 trades are left to the capture check.
- **More patient connections**: Binance feeds wait 60 seconds for a ping reply before reconnecting.
- **Closing prices kept**: a late or repaired part of a minute no longer replaces the close already stored (`btcdb.py`).

### New services (now seven)
- **`capture_check`** (`research/check_capture.py`): every hour, compares our per-minute volume with each exchange's own
  candles and repairs missing or short minutes. It backs up the original rows first and never lowers a minute's volume.
  Hyperliquid can't be repaired; Bybit is repaired from its daily files, after the UTC day ends.
- **`poly_recorder`** (`poly_recorder.py`): records the order book of Polymarket's 5-minute BTC Up/Down market with
  Binance's price, into the new `poly_book` table. Read-only: no account, no orders.

### Research (`research/`)
- `trade_repair.py`: rebuilds missed minutes from the exchanges' trade history (used by `capture_check`).

### Tests and housekeeping
- 13 new tests for gap filling and capture repair (61 in total).
- README updated for the seven services, and this changelog added.
