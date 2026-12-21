"""Purchase Desk server: a small, dependency-free web server for the purchasing dashboard (web/index.html).

It never connects to Sage 50 itself. In the original deployment the company's main dashboard took a read-only
copy of Sage once a night (a SQLite file of a few Sage tables plus three JSON files). This server turns that
copy into three CSV feeds the page imports, and stores the page's shared working state (order requests,
purchase orders, settings) in one JSON file.

Without a configured Sage folder it runs in demo mode: it builds a made-up copy with tools/make_sample_data.py.

Routes:
  GET  /                         the page
  GET  /api/info                 {"demo": true|false}
  GET  /api/state                shared state (state.json) or {}
  POST /api/state                replaces the shared state (atomic write, one backup per day, last 90 kept)
  GET  /sage/suppliers.csv       supplier accounts
  GET  /sage/products.csv        products with stock, allocated, on order, supplier and last cost
  GET  /sage/stock_activity.csv  stock movements of the last 12 weeks (GO = goods out drives demand)
  GET  /health

Settings (environment variables):
  PURCHASE_DESK_PORT        default 8100
  PURCHASE_DESK_HOST        default 127.0.0.1 (use 0.0.0.0 to serve the office network)
  PURCHASE_DESK_SAGE_DATA   folder with the nightly Sage copy; unset = demo mode with ./sample_data
  PURCHASE_DESK_DATA        folder for state.json, backups and the log; default ./data
"""
from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
from datetime import date, datetime, timedelta
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("PURCHASE_DESK_PORT", "8100"))
HOST = os.environ.get("PURCHASE_DESK_HOST", "127.0.0.1")
DATA = Path(os.environ.get("PURCHASE_DESK_DATA", HERE / "data"))
DEMO = not os.environ.get("PURCHASE_DESK_SAGE_DATA")
SAGE_DATA = HERE / "sample_data" if DEMO else Path(os.environ["PURCHASE_DESK_SAGE_DATA"])

BACKUPS = DATA / "backups"
STATE = DATA / "state.json"
LOG = DATA / "server.log"
PAGE = HERE / "web" / "index.html"
MIRROR = SAGE_DATA / "sage_mirror.sqlite"          # last night's copy of Sage tables, opened read-only
STOCK_JSON = SAGE_DATA / "sage_stock.json"         # stock levels per product
PRODUCTS_JSON = SAGE_DATA / "sage_products.json"   # product list (category, unit, active)
PURCHASING_JSON = SAGE_DATA / "sage_purchasing.json"   # suppliers + stock purchasing fields
WINDOW_STATUS = SAGE_DATA / "sage_window.json"     # {"running": true} while the nightly copy is being replaced
ACTIVITY_WEEKS = 12
CACHE_SECONDS = 600
MAX_BODY = 25 * 1024 * 1024
KEEP_BACKUPS = 90

_state_lock = threading.Lock()
_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, float, bytes]] = {}   # name -> (built_at, source_mtime, csv bytes)


def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n"
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


# ------------------------------------------------------------------ CSV builders (read-only)
def _csv(header: list[str], rows) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


class WindowBusy(Exception):
    """The nightly copy is being swapped in right now."""


def window_running() -> bool:
    try:
        return bool(json.loads(WINDOW_STATUS.read_text(encoding="utf-8")).get("running"))
    except (OSError, ValueError):
        return False


@contextlib.contextmanager
def _mirror():
    """Opens the nightly copy read-only and always closes it again: on Windows an open handle stops the nightly
    job from replacing the file ("Access is denied"), so no connection is ever kept between requests."""
    if not MIRROR.exists():
        raise FileNotFoundError("the nightly Sage copy is not there yet")
    if window_running():
        raise WindowBusy("the nightly Sage copy is being updated")
    c = sqlite3.connect("file:" + MIRROR.as_posix() + "?mode=ro", uri=True, timeout=30)
    try:
        yield c
    finally:
        c.close()


SUP_COLS = ["ACCOUNT_REF", "NAME", "CONTACT_NAME", "E_MAIL", "TELEPHONE", "CURRENCY", "PAYMENT_DUE_DAYS"]


def _purchasing() -> dict:
    if not PURCHASING_JSON.exists():
        return {}
    try:
        return json.loads(PURCHASING_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log(f"purchasing copy unreadable: {e!r}")
        return {}


def build_suppliers() -> bytes:
    rows = [[s.get(c, "") if s.get(c) is not None else "" for c in SUP_COLS]
            for s in _purchasing().get("suppliers", [])]
    return _csv(SUP_COLS, rows)


def _num(v):
    if v is None or v == "":
        return ""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    return int(f) if f == int(f) else round(f, 4)


def last_purchase_suppliers(c) -> dict[str, str]:
    """Stock code -> supplier account of its newest Goods In whose order was invoiced.

    Sage keeps the purchase order number in ISP_REFERENCE on both the Goods In stock movement (STOCK_TRAN, type GI)
    and the purchase invoice (AUDIT_HEADER, type PI), so joining the two finds who supplied a product last time.
    Used when the product record itself has no supplier. Orders invoiced to more than one account are skipped."""
    acc: dict[int, set] = {}
    for ref, a in c.execute("SELECT ISP_REFERENCE, ACCOUNT_REF FROM AUDIT_HEADER WHERE TYPE='PI' AND ISP_REFERENCE > 0 "
                            "AND COALESCE(RECORD_DELETED,0)=0 AND COALESCE(DELETED_FLAG,0)=0"):
        if a:
            acc.setdefault(int(ref), set()).add(a.strip())
    out: dict[str, str] = {}
    for code, ref in c.execute("SELECT STOCK_CODE, ISP_REFERENCE FROM STOCK_TRAN WHERE TYPE='GI' AND ISP_REFERENCE > 0 "
                               "AND COALESCE(RECORD_DELETED,0)=0 ORDER BY DATE, TRAN_NUMBER"):
        a = acc.get(int(ref))
        if a and len(a) == 1:
            out[code] = next(iter(a))
    return out


def build_products() -> bytes:
    stock = json.loads(STOCK_JSON.read_text(encoding="utf-8")).get("items", {})
    plist = json.loads(PRODUCTS_JSON.read_text(encoding="utf-8")).get("products", [])
    info = {p.get("stock_code"): p for p in plist if p.get("stock_code")}
    # Cost price: the latest Goods In (GI, else adjustment in AI) cost per product.
    # GR is "goods returned" in Sage, so it is not used.
    with _mirror() as c:
        q = ("SELECT STOCK_CODE, TYPE, COST_PRICE FROM STOCK_TRAN WHERE COST_PRICE > 0 AND TYPE IN ('GI','AI') "
             "AND COALESCE(RECORD_DELETED,0)=0 ORDER BY DATE, TRAN_NUMBER")
        best: dict[str, tuple[int, float]] = {}
        rank = {"AI": 0, "GI": 1}
        for code, typ, cp in c.execute(q):
            r = rank.get(typ, 0)
            prev = best.get(code)
            if prev is None or r >= prev[0]:
                best[code] = (r, cp)
        cost = {k: v[1] for k, v in best.items()}
        last_sup = last_purchase_suppliers(c)
    buy = {k.get("STOCK_CODE"): k for k in _purchasing().get("stock", []) if k.get("STOCK_CODE")}
    rows = []
    for code in sorted(set(info) | set(stock)):
        p, s = info.get(code, {}), stock.get(code, {})
        if p and p.get("active") is False:
            continue
        qty, free = s.get("qty"), s.get("free")
        alloc = (float(qty) - float(free)) if qty is not None and free is not None else ""
        b = buy.get(code, {})
        cp = next((x for x in (b.get("LAST_PURCHASE_PRICE"), cost.get(code), b.get("COST_PRICE"))
                   if isinstance(x, (int, float)) and x > 0), None)
        rows.append([code, p.get("description") or s.get("description") or "", _num(p.get("category")),
                     p.get("unit_of_sale") or s.get("unit") or "", _num(qty), _num(alloc),
                     _num(b.get("QTY_ON_ORDER")), b.get("SUPPLIER_REF") or last_sup.get(code, ""), _num(cp),
                     "stock" if b.get("SUPPLIER_REF") else "last purchase" if code in last_sup else "none"])
    return _csv(["STOCK_CODE", "DESCRIPTION", "STOCK_CAT", "UNIT_OF_SALE", "QTY_IN_STOCK", "QTY_ALLOCATED",
                 "QTY_ON_ORDER", "SUPPLIER_REF", "COST_PRICE", "SUPPLIER_SOURCE"], rows)


def build_activity() -> bytes:
    since = (date.today() - timedelta(weeks=ACTIVITY_WEEKS)).isoformat()
    with _mirror() as c:
        rows = [[code, str(d)[:10], typ, _num(qty), ref or ""] for code, d, typ, qty, ref in c.execute(
            "SELECT STOCK_CODE, DATE, TYPE, QUANTITY, REFERENCE FROM STOCK_TRAN WHERE DATE >= ? "
            "AND COALESCE(RECORD_DELETED,0)=0 ORDER BY DATE, TRAN_NUMBER", (since,))]
    return _csv(["STOCK_CODE", "DATE", "TYPE", "QUANTITY", "REFERENCE"], rows)


BUILDERS = {
    "suppliers.csv": (build_suppliers, [PURCHASING_JSON]),
    "products.csv": (build_products, [STOCK_JSON, PRODUCTS_JSON, MIRROR, PURCHASING_JSON]),
    "stock_activity.csv": (build_activity, [MIRROR]),
}


def get_csv(name: str) -> tuple[bytes, float]:
    """Cached per source-file mtime; while the nightly copy is being replaced, the last good CSV is served."""
    fn, sources = BUILDERS[name]
    mtime = max((p.stat().st_mtime for p in sources if p.exists()), default=time.time())
    with _cache_lock:
        hit = _cache.get(name)
        if hit and hit[1] == mtime and time.time() - hit[0] < CACHE_SECONDS:
            return hit[2], mtime
    try:
        body = fn()
    except WindowBusy:
        if hit:
            return hit[2], hit[1]
        raise
    with _cache_lock:
        _cache[name] = (time.time(), mtime, body)
    return body, mtime


# ------------------------------------------------------------------ shared state
def save_state(raw: bytes) -> None:
    obj = json.loads(raw.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("state must be a JSON object")
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    with _state_lock:
        if STATE.exists():
            daily = BACKUPS / f"state-{date.today():%Y%m%d}.json"
            if not daily.exists():
                shutil.copy2(STATE, daily)
                for f in sorted(BACKUPS.glob("state-*.json"))[:-KEEP_BACKUPS]:
                    f.unlink(missing_ok=True)
        tmp = STATE.with_suffix(".json.tmp")
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE)   # atomic: readers see the old or the new file, never half of one


def load_state() -> bytes:
    with _state_lock:
        return STATE.read_bytes() if STATE.exists() else b"{}"


# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "PurchaseDesk/1"

    def log_message(self, fmt, *args):
        log(f"{self.client_address[0]} {fmt % args}")

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _err(self, code: int, msg: str):
        self._send(code, json.dumps({"error": msg}).encode(), "application/json")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        try:
            if path in ("/", "/index.html"):
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if path == "/api/state":
                return self._send(200, load_state(), "application/json")
            if path == "/api/info":
                return self._send(200, json.dumps({"demo": DEMO}).encode(), "application/json")
            if path == "/health":
                return self._send(200, b'{"ok":true}', "application/json")
            if path.startswith("/sage/") and path[6:] in BUILDERS:
                body, mtime = get_csv(path[6:])
                return self._send(200, body, "text/csv; charset=utf-8",
                                  {"Last-Modified": formatdate(mtime, usegmt=True)})
            return self._err(404, "not found")
        except Exception as e:  # noqa: BLE001
            log(f"ERROR GET {path}: {e!r}")
            return self._err(503 if isinstance(e, (FileNotFoundError, WindowBusy)) else 500, str(e))

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path != "/api/state":
            return self._err(404, "not found")
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                return self._err(413 if n > MAX_BODY else 400, "bad body size")
            save_state(self.rfile.read(n))
            return self._send(200, b'{"ok":true}', "application/json")
        except (ValueError, UnicodeDecodeError) as e:
            return self._err(400, f"not valid JSON: {e}")
        except Exception as e:  # noqa: BLE001
            log(f"ERROR POST state: {e!r}")
            return self._err(500, str(e))


def prepare() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    BACKUPS.mkdir(parents=True, exist_ok=True)
    if DEMO:
        sys.path.insert(0, str(HERE / "tools"))
        import make_sample_data   # noqa: E402  (only needed in demo mode)
        make_sample_data.build(SAGE_DATA)


def main():
    prepare()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    log(f"start on {HOST}:{PORT} ({'demo data' if DEMO else SAGE_DATA}; python {sys.version.split()[0]})")
    print(f"Purchase Desk on http://{'localhost' if HOST in ('127.0.0.1', '0.0.0.0') else HOST}:{PORT}/"
          f"{'  (demo data)' if DEMO else ''}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
