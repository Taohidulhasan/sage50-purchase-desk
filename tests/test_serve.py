"""Tests for the Purchase Desk server, run against freshly generated sample data.

    python -m unittest discover -s tests
"""
from __future__ import annotations

import csv
import importlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import make_sample_data  # noqa: E402

TMP = tempfile.TemporaryDirectory()
SAGE = Path(TMP.name) / "sage"
make_sample_data.build(SAGE)
os.environ["PURCHASE_DESK_SAGE_DATA"] = str(SAGE)
os.environ["PURCHASE_DESK_DATA"] = str(Path(TMP.name) / "data")
serve = importlib.import_module("serve")
serve.prepare()


def rows(body: bytes) -> list[dict]:
    return list(csv.DictReader(io.StringIO(body.decode("utf-8-sig"))))


class CsvFeeds(unittest.TestCase):
    def test_products_cover_every_product(self):
        got = rows(serve.build_products())
        self.assertEqual(len(got), len(make_sample_data.PRODUCTS))

    def test_supplier_falls_back_to_last_purchase(self):
        got = {r["STOCK_CODE"]: r for r in rows(serve.build_products())}
        self.assertEqual(got["DR-CHI-400"]["SUPPLIER_REF"], "GANGT01")
        self.assertEqual(got["DR-CHI-400"]["SUPPLIER_SOURCE"], "last purchase")
        self.assertEqual(got["FF-RUI-1K"]["SUPPLIER_SOURCE"], "stock")

    def test_cost_is_latest_goods_in(self):
        got = {r["STOCK_CODE"]: r for r in rows(serve.build_products())}
        self.assertAlmostEqual(float(got["DR-GHE-1K"]["COST_PRICE"]), round(84.0 * 0.97, 2))

    def test_allocated_is_stock_minus_free(self):
        got = {r["STOCK_CODE"]: r for r in rows(serve.build_products())}
        self.assertEqual(got["FF-RUI-1K"]["QTY_ALLOCATED"], "10")

    def test_activity_has_goods_out_in_window(self):
        got = rows(serve.build_activity())
        self.assertTrue(any(r["TYPE"] == "GO" for r in got))
        self.assertFalse(any(r["TYPE"] == "GI" for r in got), "goods-in is older than 12 weeks in the sample")

    def test_busy_window_serves_last_good_copy(self):
        first, _ = serve.get_csv("stock_activity.csv")
        serve.WINDOW_STATUS.write_text('{"running": true}', encoding="utf-8")
        try:
            serve._cache["stock_activity.csv"] = (0, serve._cache["stock_activity.csv"][1], first)  # force a rebuild
            again, _ = serve.get_csv("stock_activity.csv")
            self.assertEqual(again, first)
        finally:
            serve.WINDOW_STATUS.write_text('{"running": false}', encoding="utf-8")


class State(unittest.TestCase):
    def test_round_trip(self):
        serve.save_state(json.dumps({"v": 1, "requests": []}).encode())
        self.assertEqual(json.loads(serve.load_state()), {"v": 1, "requests": []})

    def test_rejects_non_object(self):
        with self.assertRaises(ValueError):
            serve.save_state(b"[1,2]")


class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = serve.ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_page_and_feeds(self):
        for path, kind in [("/", "text/html"), ("/sage/products.csv", "text/csv"), ("/api/info", "application/json")]:
            with urllib.request.urlopen(self.base + path) as r:
                self.assertEqual(r.status, 200)
                self.assertIn(kind, r.headers["Content-Type"])

    def test_post_state(self):
        req = urllib.request.Request(self.base + "/api/state", data=b'{"v":1}', method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.status, 200)
        with urllib.request.urlopen(self.base + "/api/state") as r:
            self.assertEqual(json.loads(r.read()), {"v": 1})


if __name__ == "__main__":
    unittest.main()
