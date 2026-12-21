"""Build BTC Liquidations workbook from the local CSVs (for upload/convert to Google Sheets)."""
import csv
import sys
from datetime import datetime, timezone

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.comments import Comment

SRC = sys.argv[1]
OUT = sys.argv[2]
now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

HDR_FILL = PatternFill("solid", fgColor="1F3864")
HDR_FONT = Font(name="Arial", bold=True, color="FFFFFF")
BASE = Font(name="Arial")
USD = '$#,##0;($#,##0);"-"'
DT = "yyyy-mm-dd hh:mm:ss"


def read(name):
    with open(f"{SRC}/{name}", newline="", encoding="utf-8") as fh:
        return list(csv.reader(fh))


def num(v):
    try:
        return float(v)
    except ValueError:
        return v


def header(ws, row, cols):
    for i, h in enumerate(cols, 1):
        c = ws.cell(row=row, column=i, value=h)
        c.fill, c.font = HDR_FILL, HDR_FONT
        c.alignment = Alignment(horizontal="center", wrap_text=True)


def data_tab(wb, title, fname, headers, kinds, widths, note):
    ws = wb.create_sheet(title)
    rows = read(fname)[1:]
    header(ws, 1, headers)
    for r in rows:
        out = []
        for v, k in zip(r, kinds):
            if k == "dt":
                out.append(datetime.strptime(v, "%Y-%m-%d %H:%M:%S"))
            elif k == "txt":
                out.append(v)
            else:
                out.append(num(v))
        ws.append(out)
    for j, k in enumerate(kinds, 1):
        fmt = {"dt": DT, "usd": USD, "px": "#,##0.0", "qty": "0.0000", "pct": '0.00"%"',
               "int": "#,##0"}.get(k)
        for i in range(2, len(rows) + 2):
            ws.cell(row=i, column=j).font = BASE
            if fmt:
                ws.cell(row=i, column=j).number_format = fmt
    for j, w in enumerate(widths, 1):
        ws.column_dimensions[ws.cell(row=1, column=j).column_letter].width = w
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    ws["A1"].comment = Comment(note, "Claude")
    return len(rows)


wb = Workbook()
summ = wb.active
summ.title = "Summary"

n_liq = data_tab(
    wb, "Liquidations", "liquidations.csv",
    ["Time (UTC)", "Exchange", "Symbol", "Side liquidated", "Qty (BTC)", "Price ($)", "Value ($)"],
    ["dt", "txt", "txt", "txt", "qty", "px", "usd"], [20, 11, 11, 15, 11, 12, 12],
    f"Source: liquidations.csv (liq_stream.py: Binance forceOrder, Bybit allLiquidation, Hyperliquid HLP vault fills via websocket), {0} rows, copied {now}.")
n_lvl = data_tab(
    wb, "Liq Levels", "hl_btc_levels.csv",
    ["Bucket low ($)", "Bucket high ($)", "Side", "Liquidation value ($)", "Wallets", "Distance from price"],
    ["px", "px", "txt", "usd", "int", "pct"], [14, 14, 9, 20, 9, 18],
    f"Source: hl_btc_levels.csv (hl_liq_levels.py, Hyperliquid clearinghouseState per wallet), copied {now}.")
n_risk = data_tab(
    wb, "At Risk", "hl_btc_at_risk.csv",
    ["Wallet", "Side", "Size (BTC)", "Entry ($)", "Liq price ($)", "Distance from price",
     "Liquidation value ($)", "Leverage", "Account value ($)"],
    ["txt", "txt", "qty", "px", "px", "pct", "usd", "txt", "usd"], [44, 8, 11, 11, 12, 18, 20, 13, 17],
    f"Source: hl_btc_at_risk.csv (positions within 5% of liquidation), copied {now}.")
n_pos = data_tab(
    wb, "Positions", "hl_btc_positions.csv",
    ["Wallet", "Side", "Size (BTC)", "Entry ($)", "Liq price ($)", "Position value ($)",
     "Leverage", "Account value ($)", "Scanned (UTC)"],
    ["txt", "txt", "qty", "px", "px", "usd", "txt", "usd", "dt"], [44, 8, 12, 11, 12, 18, 13, 17, 20],
    f"Source: hl_btc_positions.csv (every BTC position found on scanned Hyperliquid wallets), copied {now}.")
# fix row counts in the Liquidations note
wb["Liquidations"]["A1"].comment = Comment(
    wb["Liquidations"]["A1"].comment.text.replace("{0} rows", f"{n_liq} rows").replace(" 0 rows", f" {n_liq} rows"),
    "Claude")

# ---- Summary (all formulas over the data tabs) ----
s = summ
s["A1"] = "BTC liquidations: Binance, Bybit and Hyperliquid"
s["A1"].font = Font(name="Arial", bold=True, size=14)
s["A2"] = f"Snapshot of the local logs taken {now}. It does not update by itself yet."
s["A2"].font = Font(name="Arial", italic=True, color="595959")

s["A4"] = "Executed liquidations (Liquidations tab)"
s["A4"].font = Font(name="Arial", bold=True)
header(s, 5, ["Exchange", "Longs liquidated ($)", "Shorts liquidated ($)", "Long count", "Short count"])
L = "Liquidations"
for i, ex in enumerate(["Binance", "Bybit", "HL-bkstp", "HL-mkt"], 6):
    s[f"A{i}"] = ex
    s[f"B{i}"] = f'=SUMIFS({L}!$G$2:$G,{L}!$B$2:$B,$A{i},{L}!$D$2:$D,"LONG")'
    s[f"C{i}"] = f'=SUMIFS({L}!$G$2:$G,{L}!$B$2:$B,$A{i},{L}!$D$2:$D,"SHORT")'
    s[f"D{i}"] = f'=COUNTIFS({L}!$B$2:$B,$A{i},{L}!$D$2:$D,"LONG")'
    s[f"E{i}"] = f'=COUNTIFS({L}!$B$2:$B,$A{i},{L}!$D$2:$D,"SHORT")'
s["A10"] = "Total"
for col in "BCDE":
    s[f"{col}10"] = f"=SUM({col}6:{col}9)"
s["A10"].font = Font(name="Arial", bold=True)
s["A11"] = "First liquidation logged (UTC)"
s["B11"] = f"=MIN({L}!$A$2:$A)"
s["A12"] = "Last liquidation logged (UTC)"
s["B12"] = f"=MAX({L}!$A$2:$A)"

s["A14"] = "Hyperliquid liquidation levels (Liq Levels tab)"
s["A14"].font = Font(name="Arial", bold=True)
header(s, 15, ["Side", "Total liquidation value ($)", "Largest bucket ($)", "Bucket low ($)",
               "Bucket high ($)", "Distance from price"])
V = "'Liq Levels'"
for i, side in [(16, "LONG"), (17, "SHORT")]:
    s[f"A{i}"] = side
    s[f"B{i}"] = f"=SUMIFS({V}!$D$2:$D,{V}!$C$2:$C,$A{i})"
    s[f"C{i}"] = f"=MAXIFS({V}!$D$2:$D,{V}!$C$2:$C,$A{i})"
    s[f"D{i}"] = f"=INDEX({V}!$A$2:$A,MATCH(1,({V}!$C$2:$C=$A{i})*({V}!$D$2:$D=$C{i}),0))"
    s[f"E{i}"] = f"=INDEX({V}!$B$2:$B,MATCH(1,({V}!$C$2:$C=$A{i})*({V}!$D$2:$D=$C{i}),0))"
    s[f"F{i}"] = f"=INDEX({V}!$F$2:$F,MATCH(1,({V}!$C$2:$C=$A{i})*({V}!$D$2:$D=$C{i}),0))"
s["A18"] = "LONG = longs liquidated below price; SHORT = shorts liquidated above price."
s["A18"].font = Font(name="Arial", italic=True, color="595959")

s["A20"] = "Positions close to liquidation (At Risk tab)"
s["A20"].font = Font(name="Arial", bold=True)
s["A21"] = "Within 5% of liquidation price"
s["B21"] = "=COUNTA('At Risk'!$A$2:$A)"
s["A22"] = "Within 1% of liquidation price"
s["B22"] = "=COUNTIFS('At Risk'!$F$2:$F,\">=-1\",'At Risk'!$F$2:$F,\"<=1\")"
s["A23"] = "Value within 1% of liquidation ($)"
s["B23"] = "=SUMIFS('At Risk'!$G$2:$G,'At Risk'!$F$2:$F,\">=-1\",'At Risk'!$F$2:$F,\"<=1\")"

for row in s.iter_rows(min_row=6, max_row=23):
    for c in row:
        if c.row in (15,):
            continue
        if c.font is None or not c.font.bold:
            c.font = Font(name="Arial", bold=c.font.bold if c.font else False,
                          italic=c.font.italic if c.font else False,
                          color=c.font.color if c.font else None)
for i in list(range(6, 11)):
    for col in "BC":
        s[f"{col}{i}"].number_format = USD
    for col in "DE":
        s[f"{col}{i}"].number_format = "#,##0"
for c in ("B11", "B12"):
    s[c].number_format = DT
for i in (16, 17):
    s[f"B{i}"].number_format = USD
    s[f"C{i}"].number_format = USD
    s[f"D{i}"].number_format = "#,##0"
    s[f"E{i}"].number_format = "#,##0"
    s[f"F{i}"].number_format = '0.00"%"'
s["B23"].number_format = USD
s.column_dimensions["A"].width = 34
for col in "BCDEF":
    s.column_dimensions[col].width = 20

# ---- Data Sources ----
ds = wb.create_sheet("Data Sources")
header(ds, 1, ["Written to", "Source", "Object", "Obtained via", "Query or request", "Parameters",
               "Run at", "Row count", "Changes after retrieval", "Notes"])
rows = [
    (f"Liquidations!A1:G{n_liq+1}", "Binance, Bybit, Hyperliquid websockets", "liquidations.csv",
     "liq_stream.py, run locally", "Executed BTC liquidations", "BTCUSDT, min $0", now, n_liq,
     "Headers renamed", "HL rows are HLP vault fills only"),
    (f"'Liq Levels'!A1:F{n_lvl+1}", "Hyperliquid info API", "hl_btc_levels.csv",
     "hl_liq_levels.py, run locally", "BTC liquidation value by $250 price bucket",
     "wallets >= $100k + BTC traders, +/-15% range", now, n_lvl, "Headers renamed", ""),
    (f"'At Risk'!A1:I{n_risk+1}", "Hyperliquid info API", "hl_btc_at_risk.csv",
     "hl_liq_levels.py, run locally", "BTC positions within 5% of liquidation", "", now, n_risk,
     "Headers renamed", ""),
    (f"Positions!A1:I{n_pos+1}", "Hyperliquid info API", "hl_btc_positions.csv",
     "hl_liq_levels.py, run locally", "All BTC positions on scanned wallets", "", now, n_pos,
     "Headers renamed", ""),
]
for r in rows:
    ds.append(r)
for j, w in enumerate([24, 30, 22, 26, 36, 30, 20, 10, 22, 30], 1):
    ds.column_dimensions[ds.cell(row=1, column=j).column_letter].width = w

wb.save(OUT)
print(n_liq, n_lvl, n_risk, n_pos)
