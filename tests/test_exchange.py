"""核对交换资料中的实体引用与原始回执顺序。"""
from datetime import datetime
import json
from pathlib import Path
import unittest

from partner import parse_time as time

ROOT = Path(__file__).resolve().parents[1]


class ExchangeTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads((ROOT / "fixtures" / "exchange.json").read_text(encoding="utf-8"))

    def test_record_identity(self):
        for name, collection in self.data.items():
            with self.subTest(collection=name):
                ids = [rec["id"] for rec in collection]
                self.assertTrue(ids)
                self.assertTrue(all(isinstance(i, str) and i for i in ids))
                self.assertEqual(len(ids), len(set(ids)))
                self.assertTrue(all(set(x) == set(collection[0]) for x in collection))

    def test_receipt_clocks(self):
        for rec in self.data["receipts"]:
            with self.subTest(receipt=rec["id"]):
                self.assertLessEqual(time(rec["happened"]), time(rec["arrived"]))
        with self.assertRaises(ValueError):
            time(datetime(2027, 1, 18).isoformat())

    def test_related_records(self):
        def row(collection, key):
            return next(rec for rec in self.data[collection] if rec["id"] == key)
        assert row("reports","R12-C")["supersedes"] == "R12-N"
        assert row("reports","R12-N")["sample"] == row("reports","R12-O")["sample"]
        assert row("reports","R12-N")["method"] != row("reports","R12-O")["method"]
        assert row("reports","R12-C")["value"] != row("reports","R12-N")["value"]
        assert "R12-N" in row("signatures","A-V1")["reports"]
        assert row("customers","OEM-A")["partial"] != row("customers","OEM-B")["partial"]
        batches = {x[0] for request in self.data["requests"] for x in request["lines"]}
        assert all(x["batch"] in batches for x in self.data["receipts"])
        assert time(row("receipts","LH-01")["happened"]) < time(row("changes","C-1")["effective"]) < time(row("receipts","LH-01")["arrived"])
