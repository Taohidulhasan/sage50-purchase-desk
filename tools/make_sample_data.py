"""Builds a made-up "nightly Sage 50 copy" so the Purchase Desk server can run without Sage.

The real deployment reads files that another system writes once a night from Sage 50 (a SQLite copy of a few
Sage tables plus three JSON files). This script writes files with the same shape, filled with fictitious
products, suppliers and stock movements, dated relative to today so the reorder maths always has fresh data.

    python tools/make_sample_data.py [output_folder]      (default: ./sample_data)

Every name, code, e-mail address and number below is invented.
"""
from __future__ import annotations

import json
import math
import random
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

SUPPLIERS = [
    # ACCOUNT_REF, NAME, CONTACT_NAME, E_MAIL, TELEPHONE, CURRENCY, PAYMENT_DUE_DAYS
    ("SUNDF01", "Sundarban Frozen Exports", "Order desk", "orders@sundarban-frozen.example", "+000 0000 0001", "USD", 30),
    ("MEKAQ01", "Mekong Aqua Foods", "Sales team", "sales@mekong-aqua.example", "+000 0000 0002", "USD", 45),
    ("GANGT01", "Ganges Grain Traders", "Export desk", "export@ganges-grain.example", "+000 0000 0003", "USD", 30),
    ("NORTH01", "Northfield Asian Foods UK", "Trade desk", "trade@northfield-foods.example", "+000 0000 0004", "GBP", 30),
    ("BALTP01", "Baltic Poultry", "Orders", "orders@baltic-poultry.example", "+000 0000 0005", "EUR", 14),
]

# code, description, category (1 frozen, 2 dry), pack, supplier, cost, in stock, allocated, on order,
# base weekly sales, trend over 12 weeks, supplier on the stock record? (False = only known from the last purchase)
PRODUCTS = [
    ("FF-RUI-1K", "Rui fish whole", 1, "1kg x 10", "SUNDF01", 24.5, 150, 10, 0, 70, 0.15, True),
    ("FF-HIL-1K", "Hilsa fish whole", 1, "1kg x 10", "SUNDF01", 58.0, 1150, 20, 0, 18, -0.10, True),
    ("FF-TIL-800", "Tilapia whole", 1, "800g x 10", "MEKAQ01", 19.8, 520, 15, 0, 45, 0.05, True),
    ("FF-PAN-FIL", "Pangasius fillet", 1, "1kg x 10", "MEKAQ01", 21.2, 860, 0, 0, 28, -0.35, True),
    ("FF-PRW-26", "Black tiger prawn 26/30", 1, "1kg x 10", "SUNDF01", 96.0, 95, 10, 120, 30, 0.10, True),
    ("DR-BAS-5K", "Basmati rice", 2, "5kg x 4", "GANGT01", 22.4, 560, 20, 0, 55, 0.05, True),
    ("DR-LEN-2K", "Red lentils", 2, "2kg x 10", "GANGT01", 17.9, 210, 0, 0, 40, 0.10, True),
    ("DR-GHE-1K", "Pure ghee", 2, "1kg x 12", "NORTH01", 84.0, 45, 0, 0, 32, 0.05, True),
    ("DR-CHI-400", "Chilli powder", 2, "400g x 20", "GANGT01", 31.0, 380, 0, 0, 22, 0.0, False),
    ("DR-RSG-1K", "Rasgulla tin", 2, "1kg x 12", "NORTH01", 27.5, 150, 10, 0, 35, 0.50, True),
    ("FF-PGN-4", "Whole pigeon", 1, "4 pcs x 10", "BALTP01", 38.0, 25, 0, 0, 12, 0.10, False),
    ("FF-RUI-STK", "Rui fish steak cut", 1, "1kg x 10", "SUNDF01", 29.0, 300, 0, 0, 20, 0.0, True),
    ("DR-MUS-1L", "Mustard oil", 2, "1L x 12", "GANGT01", 19.5, 900, 0, 0, 14, -0.10, True),
    ("FF-BOAL-1K", "Boal fish", 1, "1kg x 10", "SUNDF01", 44.0, 12, 0, 0, 6, 0.0, True),
    ("DR-PUF-500", "Puffed rice", 2, "500g x 20", "GANGT01", 9.5, 60, 0, 0, 0.3, 0.0, True),
]

WEEKS = 12


def weekly_sales(base: float, trend: float, seed: int) -> list[int]:
    """12 weeks, oldest first: a base rate with a linear trend and a little wobble."""
    out = []
    for i in range(WEEKS):
        t = 1 + trend * (i - 5.5) / 11
        wobble = math.sin(seed * 7 + i * 1.9) * 0.12
        out.append(max(0, round(base * t * (1 + wobble))))
    return out


def build(folder: Path, today: date | None = None) -> Path:
    today = today or date.today()
    folder.mkdir(parents=True, exist_ok=True)
    rnd = random.Random(42)

    (folder / "sage_window.json").write_text(json.dumps({"running": False}), encoding="utf-8")

    (folder / "sage_products.json").write_text(json.dumps({"products": [
        {"stock_code": p[0], "description": p[1], "category": p[2], "unit_of_sale": p[3], "active": True}
        for p in PRODUCTS]}, indent=1), encoding="utf-8")

    (folder / "sage_stock.json").write_text(json.dumps({"items": {
        p[0]: {"qty": p[6], "free": p[6] - p[7], "description": p[1], "unit": p[3]} for p in PRODUCTS}}, indent=1),
        encoding="utf-8")

    cols = ["ACCOUNT_REF", "NAME", "CONTACT_NAME", "E_MAIL", "TELEPHONE", "CURRENCY", "PAYMENT_DUE_DAYS"]
    (folder / "sage_purchasing.json").write_text(json.dumps({
        "suppliers": [dict(zip(cols, s)) for s in SUPPLIERS],
        "stock": [{"STOCK_CODE": p[0], "SUPPLIER_REF": p[4] if p[11] else "", "LAST_PURCHASE_PRICE": None,
                   "COST_PRICE": p[5], "QTY_ON_ORDER": p[8]} for p in PRODUCTS],
    }, indent=1), encoding="utf-8")

    db = folder / "sage_mirror.sqlite"
    tmp = db.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    c = sqlite3.connect(tmp)
    c.executescript("""
        CREATE TABLE STOCK_TRAN (TRAN_NUMBER INTEGER PRIMARY KEY, STOCK_CODE TEXT, TYPE TEXT, DATE TEXT,
            QUANTITY REAL, COST_PRICE REAL, REFERENCE TEXT, ISP_REFERENCE INTEGER, RECORD_DELETED INTEGER DEFAULT 0);
        CREATE TABLE AUDIT_HEADER (TRAN_NUMBER INTEGER PRIMARY KEY, TYPE TEXT, ACCOUNT_REF TEXT, ISP_REFERENCE INTEGER,
            RECORD_DELETED INTEGER DEFAULT 0, DELETED_FLAG INTEGER DEFAULT 0);
    """)
    start = today - timedelta(weeks=WEEKS)
    tran = []
    po_no = 500
    for seed, p in enumerate(PRODUCTS, start=1):
        code, cost, sup = p[0], p[5], p[4]
        # one goods-in from the supplier about 14 weeks ago, invoiced on a purchase order (gives cost + last supplier)
        po_no += 1
        gi_day = start - timedelta(days=14 + seed)
        tran.append((code, "GI", gi_day.isoformat(), p[6] + 200, round(cost * 0.97, 2), f"PO {po_no}", po_no))
        c.execute("INSERT INTO AUDIT_HEADER (TYPE, ACCOUNT_REF, ISP_REFERENCE) VALUES ('PI', ?, ?)", (sup, po_no))
        # goods out (sales), spread over the days of each week
        weeks = weekly_sales(p[9], p[10], seed)
        if code == "DR-PUF-500":
            weeks = [2, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0]
        for w, qty in enumerate(weeks):
            days = sorted(rnd.sample(range(7), k=min(qty, 5))) if qty else []
            left = qty
            for i, dd in enumerate(days):
                q = left if i == len(days) - 1 else max(1, round(qty / len(days)))
                q = min(q, left)
                left -= q
                if q:
                    day = start + timedelta(days=w * 7 + dd)
                    if day < today:
                        tran.append((code, "GO", day.isoformat(), -q, None, f"INV {rnd.randint(10000, 99999)}", 0))
    tran.sort(key=lambda r: r[2])
    c.executemany("INSERT INTO STOCK_TRAN (STOCK_CODE, TYPE, DATE, QUANTITY, COST_PRICE, REFERENCE, ISP_REFERENCE) "
                  "VALUES (?,?,?,?,?,?,?)", tran)
    c.commit()
    c.close()
    tmp.replace(db)
    return folder


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "sample_data"
    print("sample data written to", build(out))
