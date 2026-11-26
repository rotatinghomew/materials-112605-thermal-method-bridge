"""互认放行服务的 HTTP 接口测试。"""
import json
from pathlib import Path
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from service import make_handler, Service

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "exchange.json"


class ServiceHttpTests(unittest.TestCase):
    def setUp(self):
        # 每个用例独立服务，避免变更/放行等状态跨用例污染。
        self.svc = Service(FIXTURE)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.svc))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def call(self, method, path, payload=None):
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode()
            headers["Content-Type"] = "application/json"
        req = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_health_and_evaluation(self):
        status, body = self.call("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        at = quote("2027-01-18T10:30:00+08:00", safe="")
        status, body = self.call(
            "GET", f"/v1/evaluations?customer=OEM-A&at={at}")
        self.assertEqual(status, 200)
        self.assertTrue(body["meets_min"])
        self.assertEqual(body["pair_count"], 2)

    def test_full_workflow_through_http(self):
        at = lambda hhmm: quote(f"2027-01-18T{hhmm}:00+08:00", safe="")

        # 认可申请与证据版本。
        status, body = self.call("POST", "/v1/recognitions", {
            "id": "RG-WEB-1", "customer": "OEM-A", "grade": "TK-9",
            "at": "2027-01-18T10:30:00+08:00"})
        self.assertEqual(status, 200)
        self.assertTrue(body["supported"])

        # 放行两张工单。
        status, wo10 = self.call("POST", "/v1/releases", {
            "work_order": "WO-10", "at": "2027-01-18T10:45:00+08:00"})
        self.assertEqual(status, 200)
        self.assertTrue(all(r["status"] == "pending_receipt"
                            for r in wo10["releases"]))
        self.assertTrue(all(r["method_kind"] == "new"
                            for r in wo10["releases"]))
        status, wo11 = self.call("POST", "/v1/releases", {
            "work_order": "WO-11", "at": "2027-01-18T10:45:00+08:00"})
        self.assertEqual(status, 200)

        # 重复申请同一批被拒。
        status, body = self.call("POST", "/v1/releases", {
            "work_order": "WO-10", "at": "2027-01-18T10:46:00+08:00"})
        self.assertEqual(status, 400)

        # 更正通知与撤回通知触发停用。
        status, body = self.call("POST", "/v1/changes", {
            "id": "C-WEB-1", "kind": "correct_report", "reference": "R12-C",
            "effective": "2027-01-18T11:00:00+08:00"})
        self.assertEqual(status, 200)
        self.assertEqual({n["batch"] for n in body["stop_notices"]},
                         {"B-1", "B-2"})
        status, body = self.call("POST", "/v1/changes", {
            "id": "C-WEB-2", "kind": "withdraw_signature", "reference": "B-V1",
            "effective": "2027-01-18T11:20:00+08:00"})
        self.assertEqual(status, 200)
        self.assertEqual({n["batch"] for n in body["stop_notices"]},
                         {"B-3", "B-4"})

        # 回执登记（模拟设备单位上报）。
        for rec in (
            {"id": "LH-W1", "batch": "B-1", "phase": "started",
             "happened": "2027-01-18T10:59:00+08:00",
             "arrived": "2027-01-18T11:19:00+08:00"},
            {"id": "LH-W2", "batch": "B-2", "phase": "no_start",
             "happened": "2027-01-18T11:00:00+08:00",
             "arrived": "2027-01-18T11:16:00+08:00"},
            {"id": "LH-W3", "batch": "B-3", "phase": "started",
             "happened": "2027-01-18T11:21:00+08:00",
             "arrived": "2027-01-18T11:40:00+08:00"},
        ):
            status, body = self.call("POST", "/v1/receipts", rec)
            self.assertEqual(status, 200)

        # 对账：B-1 保护、B-2 停用、B-3 违规开工、B-4 不确定。
        status, body = self.call("POST", "/v1/reconcile", {
            "at": "2027-01-18T11:45:00+08:00"})
        self.assertEqual(status, 200)
        outcomes = {r["batch"]: r["outcome"] for r in body["reconciled"]}
        self.assertEqual(outcomes, {"B-1": "protected", "B-2": "stopped",
                                    "B-3": "irregular_start"})
        self.assertEqual([u["batch"] for u in body["uncertain"]], ["B-4"])

        # 许可状态查询。
        status, body = self.call(
            "GET", f"/v1/signatures/A-V1?at={at('11:45')}")
        self.assertEqual(body["state"], "stale")
        status, body = self.call(
            "GET", f"/v1/signatures/B-V1?at={at('11:45')}")
        self.assertEqual(body["state"], "withdrawn")

        # 更正确认不符合约定时被拒绝。
        status, body = self.call("POST", "/v1/confirmations", {
            "id": "CF-WEB-1", "signature": "A-V1", "report": "R12-C",
            "at": "2027-01-18T11:05:00+08:00"})
        self.assertEqual(status, 400)

        # 客户隔离视图。
        status, view_a = self.call(
            "GET", f"/v1/customers/OEM-A/work-orders/WO-10?at={at('11:45')}")
        self.assertEqual(status, 200)
        self.assertEqual({r["batch"] for r in view_a["releases"]},
                         {"B-1", "B-2"})
        status, body = self.call(
            "GET", f"/v1/customers/OEM-B/work-orders/WO-10?at={at('11:45')}")
        self.assertEqual(status, 400)
        status, view_b = self.call(
            "GET", f"/v1/customers/OEM-B/work-orders/WO-11?at={at('11:45')}")
        self.assertEqual({u["batch"] for u in view_b["uncertain_batches"]},
                         {"B-4"})

    def test_rejudge_reports_gaps(self):
        at = quote("2027-01-18T11:05:00+08:00", safe="")
        self.call("POST", "/v1/changes", {
            "id": "C-WEB-9", "kind": "correct_report", "reference": "R12-C",
            "effective": "2027-01-18T11:00:00+08:00"})
        status, body = self.call(
            "GET", f"/v1/rejudge?customer=OEM-A&at={at}")
        self.assertEqual(status, 200)
        self.assertFalse(body["evaluation"]["meets_min"])
        gap = next(g for g in body["evaluation"]["gaps"]
                   if g["sample"] == "SP-12")
        self.assertEqual(gap["reason"], "GAP_EXCEEDED")

    def test_bad_requests(self):
        status, body = self.call("GET", "/v1/evaluations?customer=OEM-A")
        self.assertEqual(status, 400)
        status, body = self.call("POST", "/v1/reports", {"id": "X"})
        self.assertEqual(status, 400)
        status, body = self.call("GET", "/nope")
        self.assertEqual(status, 404)
        status, body = self.call("POST", "/v1/releases",
                                 {"work_order": "GHOST",
                                  "at": "2027-01-18T10:45:00+08:00"})
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
