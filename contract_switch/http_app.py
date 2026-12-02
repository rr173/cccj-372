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

财务付款流程（仅 FORMAL 阶段开放写入口）
  POST /finance/payables           按明细 ID 登记应付（收款人首次登记快照）
  GET  /finance/payables           列全部应付及状态
  POST /finance/prepayments        按到账单号登记可抵扣预付款
  GET  /finance/prepayments        列预付款可用/在途/已抵扣
  GET  /finance/prepayments/bills/{bill_no}
  POST /finance/batches            提交批次号 + 明细 ID 组，生成批次与付款指令
  GET  /finance/batches/{batch_no}                  取回批次（幂等）
  GET  /finance/batches/{batch_no}/bank-request      取回发给银行的 JSON 请求
  POST /finance/bank/callbacks     银行回传流水结果（单条或批量）

银行对账（单账户，JSON；主前缀 /reconciliation，
  另挂 /finance/reconciliation 与 /recon 同义前缀）
  POST /reconciliation/days                 开启对账日 {day,opening_cents,closing_cents}
  GET  /reconciliation/days                 对账日列表（余额配平状态）
  GET  /reconciliation/days/{day}           日报告（开放日当前事实/封账日冻结快照）
  POST /reconciliation/days/{day}/seal      封账（余额勾稽通过才允许）
  POST /reconciliation/days/{day}/flows     录入银行流水（流水号全局唯一、幂等）
  POST /reconciliation/days/{day}/claims    提交认领组（claim_id + items 整组生效）
  POST /reconciliation/days/{day}/withdrawals  撤回一次认领（withdraw_id 幂等）
  POST /reconciliation/flows|claims|withdrawals  同上，day 可放请求体；缺省取唯一开放日
  GET  /reconciliation/claims/{claim_no}    取回一次认领及其分摊
  GET  /reconciliation/overview             当前全局：开放日、扣款未认领、指令未核实、差异

银行资金会计入账（JSON；主前缀 /accounting，另挂 /finance/accounting）
  POST /accounting/periods             发布一期 {cutoff_day}（截止日须已封账；同截止日幂等）
  GET  /accounting/periods             期间列表
  GET  /accounting/periods/{cutoff_day}  取回已发布期间（凭证+各科目期初/发生/期末）
  POST /accounting/classifications     其他收支分类/修订 {request_no, bank_serial, prev_request_no?, splits}
  GET  /accounting/classifications[?bank_serial=]   分类列表（可按流水过滤）
  GET  /accounting/classifications/{request_no}     取回一次分类及其入账凭证
  GET  /accounting/vouchers/{voucher_no}  取回凭证分录与触发它的原始业务记录
  GET  /accounting/accounts            科目表与最近一期期末余额（含门店付款明细账）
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

    def _run(self, fn: Callable[[], Any], status: int = 200,
             status_fn: Callable[[Any], int] | None = None) -> None:
        try:
            result = fn()
        except ContractError as exc:
            self._send_json(
                {"error": {"code": exc.code, "message": exc.message,
                           "details": exc.details}},
                exc.status)
            return
        code = status_fn(result) if status_fn else status
        self._send_json(result if result is not None else {"status": "ok"},
                        code)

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

        # --- 财务付款流程
        fin = svc.finance
        if method == "POST" and path == "/finance/payables":
            return self._run(
                lambda: fin.register_payable(data),
                status_fn=lambda r: 201 if r.get("created") else 200)
        if method == "GET" and path == "/finance/payables":
            return self._run(fin.list_payables)
        if method == "POST" and path == "/finance/prepayments":
            return self._run(
                lambda: fin.register_prepayment(data),
                status_fn=lambda r: 201 if r.get("created") else 200)
        m = match(r"/finance/prepayments/bills/([^/]+)")
        if method == "GET" and m:
            return self._run(lambda: fin.get_prepayment(m.group(1)))
        if method == "GET" and path == "/finance/prepayments":
            return self._run(fin.list_prepayments)
        if method == "POST" and path == "/finance/batches":
            return self._run(
                lambda: fin.create_batch(data),
                status_fn=lambda r: 201 if r.get("created") else 200)
        m = match(r"/finance/batches/([^/]+)/bank-request")
        if method == "GET" and m:
            return self._run(lambda: fin.bank_request(m.group(1)))
        m = match(r"/finance/batches/([^/]+)")
        if method == "GET" and m:
            return self._run(lambda: fin.get_batch(m.group(1)))
        if method == "POST" and path == "/finance/bank/callbacks":
            return self._run(lambda: fin.bank_callback(data))

        # --- 单账户银行对账（/reconciliation 及其同义前缀）---
        if self._route_reconciliation(method, path, data):
            return

        # --- 银行资金会计入账（/accounting 及其同义前缀）---
        if self._route_accounting(method, path, data):
            return

        self._send_json(
            {"error": {"code": "not_found",
                       "message": f"没有匹配的路由: {method} {path}",
                       "details": []}}, 404)

    # ---------------------------------------------------------- 银行对账路由

    RECON_PREFIXES = ("/reconciliation", "/finance/reconciliation", "/recon")

    def _route_reconciliation(self, method: str, path: str,
                              data: dict[str, Any]) -> bool:
        """匹配对账路由。命中前缀即由本方法负责响应并返回 True；
        前缀不命中返回 False，交回主路由。"""
        rc = self.service.recon
        rest: str | None = None
        for prefix in self.RECON_PREFIXES:
            if path == prefix:
                rest = "/"
                break
            if path.startswith(prefix + "/"):
                rest = path[len(prefix):]
                break
        if rest is None:
            return False

        def match(pattern: str) -> re.Match[str] | None:
            return re.fullmatch(pattern, rest or "")

        def run(fn: Callable[[], Any],
                status_fn: Callable[[Any], int] | None = None) -> bool:
            # _run 已完成响应发送（含 ContractError -> 错误 JSON）；
            # 这里只向主路由报告"已处理"，避免再落到底层 404 写第二个响应。
            self._run(fn, status_fn=status_fn)
            return True

        created_status = lambda r: 201 if r.get("created") else 200

        # 对账日
        if method == "POST" and rest == "/days":
            return run(lambda: rc.open_day(data), created_status)
        if method == "GET" and rest == "/days":
            return run(rc.list_days)
        m = match(r"/days/([^/]+)/seal")
        if method == "POST" and m:
            return run(lambda: rc.seal_day(m.group(1)))
        m = match(r"/days/([^/]+)/flows")
        if method == "POST" and m:
            return run(lambda: rc.add_flow(m.group(1), data), created_status)
        m = match(r"/days/([^/]+)/claims")
        if method == "POST" and m:
            return run(lambda: rc.submit_claim(m.group(1), data),
                       created_status)
        m = match(r"/days/([^/]+)/withdrawals")
        if method == "POST" and m:
            return run(lambda: rc.withdraw_claim(m.group(1), data),
                       created_status)
        m = match(r"/days/([^/]+)")
        if method == "GET" and m:
            return run(lambda: rc.get_day(m.group(1)))

        # 不带日路径的写入口：day 可在请求体中，缺省取唯一开放日
        if method == "POST" and rest == "/flows":
            return run(lambda: rc.add_flow(data.get("day"), data),
                       created_status)
        if method == "POST" and rest == "/claims":
            return run(lambda: rc.submit_claim(data.get("day"), data),
                       created_status)
        if method == "POST" and rest == "/withdrawals":
            return run(lambda: rc.withdraw_claim(data.get("day"), data),
                       created_status)
        m = match(r"/claims/([^/]+)")
        if method == "GET" and m:
            return run(lambda: rc.get_claim(m.group(1)))
        if method == "GET" and rest == "/overview":
            return run(rc.overview)

        self._send_json(
            {"error": {"code": "not_found",
                       "message": f"没有匹配的对账路由: {method} {path}",
                       "details": []}}, 404)
        return True

    # ---------------------------------------------------------- 会计入账路由

    ACCT_PREFIXES = ("/accounting", "/finance/accounting")

    def _route_accounting(self, method: str, path: str,
                          data: dict[str, Any]) -> bool:
        """匹配会计入账路由。命中前缀即由本方法负责响应并返回 True。"""
        ac = self.service.accounting
        rest: str | None = None
        for prefix in self.ACCT_PREFIXES:
            if path == prefix:
                rest = "/"
                break
            if path.startswith(prefix + "/"):
                rest = path[len(prefix):]
                break
        if rest is None:
            return False

        def match(pattern: str) -> re.Match[str] | None:
            return re.fullmatch(pattern, rest or "")

        def run(fn: Callable[[], Any],
                status_fn: Callable[[Any], int] | None = None) -> bool:
            self._run(fn, status_fn=status_fn)
            return True

        created_status = lambda r: 201 if r.get("created") else 200

        # 期间发布与取回
        if method == "POST" and rest == "/periods":
            return run(lambda: ac.publish_period(data), created_status)
        if method == "GET" and rest == "/periods":
            return run(ac.list_periods)
        m = match(r"/periods/([^/]+)")
        if method == "GET" and m:
            return run(lambda: ac.get_period(m.group(1)))

        # 其他收支分类（提交/修订、按请求号或流水号取回）
        if method == "POST" and rest == "/classifications":
            return run(lambda: ac.submit_classification(data),
                       created_status)
        if method == "GET" and rest == "/classifications":
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            bank_serial = None
            for pair in qs.split("&"):
                if pair.startswith("bank_serial=") and len(pair) > 12:
                    bank_serial = pair.split("=", 1)[1]
            return run(lambda: ac.list_classifications(bank_serial))
        m = match(r"/classifications/([^/]+)")
        if method == "GET" and m:
            return run(lambda: ac.get_classification(m.group(1)))

        # 凭证与科目
        m = match(r"/vouchers/([^/]+)")
        if method == "GET" and m:
            return run(lambda: ac.get_voucher(m.group(1)))
        if method == "GET" and rest == "/accounts":
            return run(ac.accounts_overview)

        self._send_json(
            {"error": {"code": "not_found",
                       "message": f"没有匹配的会计路由: {method} {path}",
                       "details": []}}, 404)
        return True

    def do_GET(self) -> None:
        self._route("GET")

    def do_POST(self) -> None:
        self._route("POST")

    def do_PATCH(self) -> None:
        self._route("PATCH")

    def do_DELETE(self) -> None:
        self._route("DELETE")


def build_server(db_path: str, host: str = "127.0.0.1",
                 port: int = 8080,
                 bank_dir: str = "./data/bank") -> ThreadingHTTPServer:
    service = ContractService(db_path, bank_dir=bank_dir)
    handler = type("BoundHandler", (_Handler,), {"service": service})

    class _Server(ThreadingHTTPServer):
        # 默认 backlog 只有 5，并发开批/回传时大量短连接会撑爆监听队列
        # 导致 Connection reset；放大到与并发压力匹配（须在 listen 前覆盖）。
        request_queue_size = 128
        daemon_threads = True

    httpd = _Server((host, port), handler)
    httpd.service = service  # type: ignore[attr-defined]
    return httpd


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="编号契约切换试行后端")
    parser.add_argument("--db", default="./data/contract.db",
                        help="SQLite 数据库路径（默认 ./data/contract.db）")
    parser.add_argument("--bank-dir", default="./data/bank",
                        help="银行交互 JSON 文件目录（默认 ./data/bank）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    httpd = build_server(args.db, args.host, args.port,
                         bank_dir=args.bank_dir)
    print(f"服务已启动: http://{args.host}:{args.port}  数据库: {args.db}")
    print(f"银行 JSON 目录: {args.bank_dir}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
