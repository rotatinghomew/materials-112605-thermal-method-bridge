"""面向实验室、质量组与客户对接系统的互认放行服务。

只依赖标准库。启动时可载入交换资料作为种子，随后通过 HTTP 接收
实验室上报、质量组操作与产线回执。所有需要按时间线判定的接口都显式
接收带时区的业务时间，服务端不拿当前时钟代替业务时间。
"""
import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit, urlencode
from urllib.request import urlopen
from urllib.error import URLError

import domain
from domain import (
    Store, DomainError, load_fixture, parse_time,
    add_method, add_sample, add_customer, add_work_order, add_report, add_receipt,
    create_recognition, evaluate_pairs, rejudge, create_signature,
    signature_state, request_confirmation, decide_confirmation,
    create_release, register_change, reconcile, close_recheck, customer_view,
    uncertain_batches,
)

DEFAULT_DATA = Path(__file__).with_name("fixtures") / "exchange.json"


class Service:
    def __init__(self, data_path=None):
        self.store = Store()
        self.lock = Lock()
        if data_path is not None:
            data = json.loads(data_path.read_text(encoding="utf-8"))
            load_fixture(self.store, data)


def _body(handler):
    try:
        length = int(handler.headers.get("Content-Length", "0"))
        if not 0 < length <= 1_048_576:
            raise ValueError
        payload = json.loads(handler.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError
        return payload
    except (ValueError, UnicodeError, json.JSONDecodeError):
        raise DomainError("请求须为 JSON 对象")


def make_handler(service):
    class ApiHandler(BaseHTTPRequestHandler):
        def reply(self, status, payload):
            data = json.dumps(payload, ensure_ascii=False, default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            target = urlsplit(self.path)
            parts = [p for p in target.path.split("/") if p]
            try:
                if target.path == "/health":
                    self.reply(200, {"status": "ok"})
                    return
                with service.lock:
                    if len(parts) == 3 and parts[:2] == ["v1", "signatures"]:
                        at = _require_query(target, "at")
                        self.reply(200, signature_state(service.store, parts[2], at))
                        return
                    if (len(parts) == 5 and parts[:2] == ["v1", "customers"]
                            and parts[3] == "work-orders"):
                        at = _require_query(target, "at")
                        self.reply(200, customer_view(
                            service.store, parts[2], parts[4], at))
                        return
                    if parts == ["v1", "rejudge"]:
                        query = _queries(target)
                        self.reply(200, rejudge(service.store,
                                                _need(query, "customer"),
                                                _need(query, "at")))
                        return
                    if parts == ["v1", "evaluations"]:
                        query = _queries(target)
                        self.reply(200, evaluate_pairs(
                            service.store, _need(query, "customer"),
                            _need(query, "at")))
                        return
                    if parts == ["v1", "uncertain-batches"]:
                        query = _queries(target)
                        self.reply(200, uncertain_batches(
                            service.store, _need(query, "at")))
                        return
                self.reply(404, {"message": "路径不存在"})
            except DomainError as exc:
                self.reply(400, {"message": str(exc)})

        def do_POST(self):
            target = urlsplit(self.path)
            parts = [p for p in target.path.split("/") if p]
            try:
                payload = _body(self)
                with service.lock:
                    result = self._route(parts, target, payload)
                if result is None:
                    self.reply(404, {"message": "路径不存在"})
                else:
                    self.reply(200, result)
            except DomainError as exc:
                self.reply(400, {"message": str(exc)})

        def _route(self, parts, target, payload):
            store = service.store
            if parts == ["v1", "methods"]:
                return add_method(store, payload)
            if parts == ["v1", "samples"]:
                return add_sample(store, payload)
            if parts == ["v1", "customers"]:
                return add_customer(store, payload)
            if parts == ["v1", "work-orders"]:
                return add_work_order(store, payload)
            if parts == ["v1", "reports"]:
                stage = payload.pop("stage", domain.STAGE_ISSUED)
                return add_report(store, payload, stage=stage,
                                  arrived=payload.pop("arrived", None))
            if parts == ["v1", "receipts"]:
                return add_receipt(store, payload)
            if parts == ["v1", "recognitions"]:
                return create_recognition(store, payload)
            if parts == ["v1", "signatures"]:
                return create_signature(store, payload)
            if parts == ["v1", "confirmations"]:
                return request_confirmation(store, payload)
            if (len(parts) == 4 and parts[0] == "v1"
                    and parts[1] == "confirmations"
                    and parts[3] == "decisions"):
                return decide_confirmation(store, parts[2],
                                           bool(payload.get("confirmed")),
                                           parse_time(payload["at"]))
            if parts == ["v1", "changes"]:
                return register_change(store, payload)
            if parts == ["v1", "releases"]:
                return create_release(store, payload["work_order"],
                                      parse_time(payload["at"]))
            if parts == ["v1", "reconcile"]:
                return reconcile(store, parse_time(payload["at"]))
            if (len(parts) == 4 and parts[:2] == ["v1", "rechecks"]
                    and parts[3] == "close"):
                return close_recheck(store, parts[2], parse_time(payload["at"]))
            if parts == ["v1", "partner", "sync"]:
                return sync_partner(service, payload)
            return None

        def log_message(self, format, *args):
            pass

    return ApiHandler


def _queries(target):
    from urllib.parse import parse_qs
    query = parse_qs(target.query)
    flat = {k: v[-1] for k, v in query.items()}
    if "at" in flat:
        flat["at"] = parse_time(flat["at"]).isoformat()
    return flat


def _require_query(target, key):
    flat = _queries(target)
    if key not in flat:
        raise DomainError(f"缺少查询参数 {key}")
    return flat[key]


def _need(query, key):
    if key not in query:
        raise DomainError(f"缺少查询参数 {key}")
    return query[key]


def sync_partner(service, payload):
    """从对接方回执服务拉取 at 之前可查见的回执并登记；503 不产生假回执。"""
    url = payload["url"].rstrip("/")
    at = parse_time(payload["at"]).isoformat()
    query = urlencode({"at": at})
    try:
        with urlopen(f"{url}/v1/receipts?{query}", timeout=5) as resp:
            data = json.loads(resp.read().decode())
    except URLError as exc:
        raise DomainError(f"对接方回执暂不可用：{exc.reason}")
    ingested = []
    for rec in data.get("receipts", []):
        ingested.append(add_receipt(service.store, rec)["id"])
    return {"synced": ingested}


def main():
    parser = argparse.ArgumentParser(description="导热垫互认与试产放行服务")
    parser.add_argument("--port", type=int, default=8088, help="回环地址端口，0 表示自动分配")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA,
                        help="启动载入的交换资料，传空路径可跳过")
    parser.add_argument("--empty", action="store_true", help="不载入种子数据")
    args = parser.parse_args()

    service = Service(None if args.empty else args.data)
    with ThreadingHTTPServer(("127.0.0.1", args.port),
                            make_handler(service)) as server:
        print(f"http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
