"""本地 HTTP 服务：仅依赖标准库 http.server。

路由（JSON 收发）
----------------
管理类
  POST /admin/seed                 种子载入旧数据（仅 LEGACY）
  POST /admin/trial/start          开始试行、冻结违规（LEGACY -> TRIAL）
  POST /admin/activate             启用正式契约（TRIAL -> FORMAL）
  GET  /admin/violations           解释剩余阻碍正式启用的旧关系

合作方
  POST /partners                   新建合作方
  GET  /stores/{store}/partners    按门店列合作方（试行/正式均可用）
  GET  /stores/{store}/partners/{no}   按门店+编号查合作方
  GET  /partners/by-no/{no}        全局编号查合作方（仅 FORMAL）
  PATCH /partners/{id}             合作方改号
  DELETE /partners/{id}

明细
  POST /details                    新建明细
  GET  /stores/{store}/details     按门店列明细（可带 ?partner_no=）
  GET  /stores/{store}/details/{id}  按门店查明细（门店隔离）
  PATCH /details/{id}              明细改引用
  DELETE /details/{id}

整笔变更
  POST /changes                    批量改号/改引用/新建，按终态整体校验
"""
from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from .service import ContractError, ContractService


class _Handler(BaseHTTPRequestHandler):
    server_version = "ContractSwitch/1.0"

    # 由 build_server 注入
    service: ContractService

    def log_message(self, fmt: str, *args: Any) -> None:  # 安静一点
        return

    # ---------------------------------------------------------- 收发工具

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ContractError("bad_json", f"请求体不是合法 JSON: {exc}",
                                status=400) from exc
        if not isinstance(data, dict):
            raise ContractError("bad_request", "请求体必须是 JSON 对象",
                                status=400)
        return data

    def _run(self, fn: Callable[[], Any], status: int = 200) -> None:
        try:
            result = fn()
        except ContractError as exc:
            self._send_json(
                {"error": {"code": exc.code, "message": exc.message,
                           "details": exc.details}},
                exc.status)
            return
        self._send_json(result if result is not None else {"status": "ok"},
                        status)

    # ---------------------------------------------------------- 路由

    def _route(self, method: str) -> None:
        path = self.path.split("?", 1)[0]
        svc = self.service
        body = self._read_json if method in ("POST", "PATCH", "PUT") \
            else lambda: {}

        def match(pattern: str) -> re.Match[str] | None:
            return re.fullmatch(pattern, path)

        try:
            data = body()
        except ContractError as exc:
            self._send_json(
                {"error": {"code": exc.code, "message": exc.message,
                           "details": exc.details}}, exc.status)
            return

        # --- 管理类
        if method == "POST" and path == "/admin/seed":
            return self._run(lambda: svc.seed_legacy(data))
        if method == "POST" and path == "/admin/trial/start":
            return self._run(svc.start_trial)
        if method == "POST" and path == "/admin/activate":
            return self._run(svc.activate)
        if method == "GET" and path == "/admin/violations":
            return self._run(svc.violations_overview)

        # --- 合作方
        if method == "POST" and path == "/partners":
            return self._run(lambda: svc.create_partner(data), 201)
        m = match(r"/stores/([^/]+)/partners/([^/]+)")
        if method == "GET" and m:
            return self._run(lambda: svc.get_partner_by_store_no(
                m.group(1), m.group(2)))
        m = match(r"/stores/([^/]+)/partners")
        if method == "GET" and m:
            return self._run(lambda: svc.list_partners(m.group(1)))
        m = match(r"/partners/by-no/([^/]+)")
        if method == "GET" and m:
            return self._run(lambda: svc.get_partner_by_global_no(m.group(1)))
        m = match(r"/partners/(\d+)")
        if method == "PATCH" and m:
            pid = int(m.group(1))
            return self._run(lambda: svc.renumber_partner(pid, data))
        if method == "DELETE" and m:
            pid = int(m.group(1))
            return self._run(lambda: svc.delete_partner(pid))

        # --- 明细
        if method == "POST" and path == "/details":
            return self._run(lambda: svc.create_detail(data), 201)
        m = match(r"/stores/([^/]+)/details/(\d+)")
        if method == "GET" and m:
            return self._run(lambda: svc.get_detail(
                m.group(1), int(m.group(2))))
        m = match(r"/stores/([^/]+)/details")
        if method == "GET" and m:
            store = m.group(1)
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            partner_no = None
            for pair in qs.split("&"):
                if pair.startswith("partner_no=") and len(pair) > 11:
                    partner_no = pair.split("=", 1)[1]
            return self._run(
                lambda: svc.list_details(store, partner_no))
        m = match(r"/details/(\d+)")
        if method == "PATCH" and m:
            did = int(m.group(1))
            return self._run(lambda: svc.re_reference_detail(did, data))
        if method == "DELETE" and m:
            did = int(m.group(1))
            return self._run(lambda: svc.delete_detail(did))

        # --- 整笔变更
        if method == "POST" and path == "/changes":
            return self._run(lambda: svc.apply_change_set(data))

        self._send_json(
            {"error": {"code": "not_found",
                       "message": f"没有匹配的路由: {method} {path}",
                       "details": []}}, 404)

    def do_GET(self) -> None:
        self._route("GET")

    def do_POST(self) -> None:
        self._route("POST")

    def do_PATCH(self) -> None:
        self._route("PATCH")

    def do_DELETE(self) -> None:
        self._route("DELETE")


def build_server(db_path: str, host: str = "127.0.0.1",
                 port: int = 8080) -> ThreadingHTTPServer:
    service = ContractService(db_path)
    handler = type("BoundHandler", (_Handler,), {"service": service})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.service = service  # type: ignore[attr-defined]
    return httpd


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="编号契约切换试行后端")
    parser.add_argument("--db", default="./data/contract.db",
                        help="SQLite 数据库路径（默认 ./data/contract.db）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    httpd = build_server(args.db, args.host, args.port)
    print(f"服务已启动: http://{args.host}:{args.port}  数据库: {args.db}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
