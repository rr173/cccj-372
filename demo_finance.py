#!/usr/bin/env python3
"""财务付款流程端到端演示（零外部依赖，标准库即可）。

脚本会在临时目录起真实 HTTP 服务，完整演示：
  1. 种子数据 -> 试行 -> 正式启用（财务入口仅 FORMAL 开放）
  2. 登记应付（明细 ID + 金额，正整数分）与预付款（到账单号 + 合作方 ID）
  3. 生成付款批次：抵扣顺序、当场结清、付款指令、本地银行 JSON 请求
  4. 银行分次/乱序回传成功与拒付；重复/相反/未知流水的处理
  5. 预付款余额与批次抵扣来源查询

用法：
    python3 -I demo_finance.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from contract_switch.http_app import build_server  # noqa: E402

BASE = ""


def call(method: str, path: str, body=None) -> tuple[int, object]:
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(BASE + path, data=data,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def show(title: str, status: int, payload: object) -> None:
    print(f"\n=== {title} -> HTTP {status}")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main() -> None:
    global BASE
    tmp = tempfile.TemporaryDirectory()
    db_path = str(Path(tmp.name) / "demo.db")
    bank_dir = Path(tmp.name) / "bank"
    httpd = build_server(db_path, "127.0.0.1", 0, bank_dir=str(bank_dir))
    port = httpd.server_address[1]
    BASE = f"http://127.0.0.1:{port}"
    import threading
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f"演示服务已启动：{BASE}\n银行 JSON 目录：{bank_dir}")

    try:
        # 1) 走到 FORMAL
        call("POST", "/admin/seed", {
            "partners": [
                {"store": "S1", "partner_no": "P1", "name": "甲A"},
                {"store": "S1", "partner_no": "P2", "name": "甲B"}],
            "details": [
                {"store": "S1", "partner_no": "P1", "title": "明细1"},
                {"store": "S1", "partner_no": "P1", "title": "明细2"},
                {"store": "S1", "partner_no": "P2", "title": "明细3"}],
        })
        call("POST", "/admin/trial/start")
        show("启用正式契约", *call("POST", "/admin/activate"))

        # 2) 登记：合作方 id 1=P1, 2=P2；明细 id 1,2->P1，3->P2
        show("登记预付款 B1（P1，1000 分）", *call(
            "POST", "/finance/prepayments",
            {"bill_no": "BILL-001", "partner_id": 1, "amount": 1000}))
        show("登记预付款 B2（P1，500 分）", *call(
            "POST", "/finance/prepayments",
            {"bill_no": "BILL-002", "partner_id": 1, "amount": 500}))
        show("登记应付：明细1 = 800 分", *call(
            "POST", "/finance/payables",
            {"detail_id": 1, "amount": 800}))
        show("登记应付：明细2 = 900 分", *call(
            "POST", "/finance/payables",
            {"detail_id": 2, "amount": 900}))
        show("登记应付：明细3 = 300 分（P2，无预付款）", *call(
            "POST", "/finance/payables",
            {"detail_id": 3, "amount": 300}))
        show("原样重送明细1应付（幂等，HTTP 200）", *call(
            "POST", "/finance/payables",
            {"detail_id": 1, "amount": 800}))
        show("改金额重送（冲突 409）", *call(
            "POST", "/finance/payables",
            {"detail_id": 1, "amount": 801}))

        # 3) 批次：明细 1、2 同属 P1，按 ID 升序；预付款按登记先后抵扣
        show("生成批次 BAT-2026-001", *call(
            "POST", "/finance/batches",
            {"batch_no": "BAT-2026-001", "detail_ids": [2, 1, 3]}))
        show("同批次号原样重送（返回原批次，HTTP 200）", *call(
            "POST", "/finance/batches",
            {"batch_no": "BAT-2026-001",
             "detail_ids": [1, 2, 3]}))
        show("同批次号换一组明细（冲突 409）", *call(
            "POST", "/finance/batches",
            {"batch_no": "BAT-2026-001", "detail_ids": [1]}))
        show("取回发给银行的 JSON 请求",
             *call("GET", "/finance/batches/BAT-2026-001/bank-request"))
        print(f"\n银行请求文件已写入：{bank_dir}")

        # 4) 银行回传（乱序、分次）
        batch = call("GET", "/finance/batches/BAT-2026-001")[1]
        serials = {i["amount_cents"]: i["serial"]
                   for i in batch["instructions"]}
        # 明细3 全额银行支付 300 -> 成功
        show("银行回传：明细3 指令 SUCCESS", *call(
            "POST", "/finance/bank/callbacks",
            {"serial": serials[300], "result": "SUCCESS"}))
        # 明细2 银行欠款 200 -> 拒付（释放占用，明细2 可重新入批）
        show("银行回传：明细2 指令 REJECTED", *call(
            "POST", "/finance/bank/callbacks",
            {"serial": serials[200], "result": "REJECTED"}))
        show("相同拒付重复送达（不再入账）", *call(
            "POST", "/finance/bank/callbacks",
            {"serial": serials[200], "result": "REJECTED"}))
        show("对已拒付流水送相反结果 SUCCESS（拒绝 409）", *call(
            "POST", "/finance/bank/callbacks",
            {"serial": serials[200], "result": "SUCCESS"}))
        show("未知流水（404，整次无副作用）", *call(
            "POST", "/finance/bank/callbacks",
            {"serial": "PAY-0000000000", "result": "SUCCESS"}))

        # 明细2 重新入新批次
        show("拒付后明细2 重新入批 BAT-2026-002", *call(
            "POST", "/finance/batches",
            {"batch_no": "BAT-2026-002", "detail_ids": [2]}))
        batch2 = call("GET", "/finance/batches/BAT-2026-002")[1]
        new_serial = batch2["instructions"][0]["serial"]
        show("新批次指令 SUCCESS（旧流水不影响新批次）", *call(
            "POST", "/finance/bank/callbacks",
            {"serial": new_serial, "result": "SUCCESS"}))

        # 5) 查询
        show("预付款余额（可用/在途/已抵扣）",
             *call("GET", "/finance/prepayments"))
        show("批次 BAT-2026-001 抵扣来源与结果",
             *call("GET", "/finance/batches/BAT-2026-001"))
        show("全部应付状态", *call("GET", "/finance/payables"))
    finally:
        httpd.shutdown()
        httpd.server_close()
        tmp.cleanup()
    print("\n演示完成。")


if __name__ == "__main__":
    main()
