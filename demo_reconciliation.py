#!/usr/bin/env python3
"""单账户银行对账全流程可复跑演示（零外部依赖，标准库 + 现有 HTTP 服务）。

在临时目录起真实 HTTP 服务，串起题述全部关键规则：
  1. 种子 -> 试行 -> 正式启用（对账写入口仅 FORMAL 开放）；
  2. 用现有付款接口登记应付、生成付款指令，并制造"回执与实扣不一致"；
  3. 开启对账日 D1，登记银行期初/期末，录入扣款/退款/其他收支；
  4. 一次认领组同时演示"一笔付款分次扣"与"合扣再分摊"，整组生效；
  5. 余额勾稽通过后封账，三类回执/实扣差异与未认差额留在当日快照；
  6. 后续工作日 D2：晚到退款按"先冲未认领池、再反序冲分摊"冲回、
     撤回错配认领、把差额改配到正确指令、晚到回执；
  7. 对比已封账 D1 的冻结原结果与 D2 当前事实，证明快照不被晚到事件改写。

用法（仓库根目录）：
    python3 -I demo_reconciliation.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from contract_switch.http_app import build_server  # noqa: E402

BASE = ""
P = "/reconciliation"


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


def show(title: str, status: int, payload: object, limit: int | None = None):
    print(f"\n=== {title} -> HTTP {status}")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if limit and len(text) > limit:
        text = text[:limit] + "\n...(截断，完整内容见 GET 接口)"
    print(text)


def check(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(f"演示 invariant 失败: {msg}")
    print(f"  ✓ {msg}")


def main() -> None:
    global BASE
    tmp = tempfile.TemporaryDirectory()
    db_path = str(Path(tmp.name) / "demo-recon.db")
    bank_dir = Path(tmp.name) / "bank"
    httpd = build_server(db_path, "127.0.0.1", 0, bank_dir=str(bank_dir))
    port = httpd.server_address[1]
    BASE = f"http://127.0.0.1:{port}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f"对账演示服务：{BASE}  数据库：{db_path}")

    try:
        # 1) 走到 FORMAL
        call("POST", "/admin/seed", {
            "partners": [
                {"store": "S1", "partner_no": "P1", "name": "甲A"},
                {"store": "S1", "partner_no": "P2", "name": "甲B"}],
            "details": [
                {"store": "S1", "partner_no": "P1", "title": "明细1"},
                {"store": "S1", "partner_no": "P1", "title": "明细2"},
                {"store": "S1", "partner_no": "P1", "title": "明细3"},
                {"store": "S1", "partner_no": "P2", "title": "明细4"}]})
        call("POST", "/admin/trial/start")
        show("启用正式契约", *call("POST", "/admin/activate"))

        # 2) 现有付款接口：4 笔应付 -> 1 个批次 4 条指令
        for did, amt in [(1, 100000), (2, 50000), (3, 30000), (4, 40000)]:
            call("POST", "/finance/payables",
                 {"detail_id": did, "amount": amt})
        status, batch = call("POST", "/finance/batches",
                             {"batch_no": "BAT-RECON-001",
                              "detail_ids": [1, 2, 3, 4]})
        check(status == 201, "生成付款批次与 4 条指令")
        ser = {i["amount_cents"]: i["serial"]
               for i in batch["instructions"]}
        i1, i2, i3, i4 = (ser[100000], ser[50000],
                          ser[30000], ser[40000])
        print(f"  指令：I1={i1}(100000) I2={i2}(50000) "
              f"I3={i3}(30000) I4={i4}(40000)")

        # 回执与实际扣款故意不一致：I4 回执成功但暂无实扣；I3 回执拒付
        call("POST", "/finance/bank/callbacks",
             {"serial": i4, "result": "SUCCESS"})
        call("POST", "/finance/bank/callbacks",
             {"serial": i3, "result": "REJECTED"})

        # 3) 开启 D1（2026-12-01）：期初 2,000,000，实报期末 1,794,500
        status, d1_open = call("POST", f"{P}/days", {
            "day": "2026-12-01", "opening_cents": 2_000_000,
            "closing_cents": 1_794_500})
        check(status == 201 and d1_open["created"], "开启对账日 D1")

        # 4) 录入 D1 银行流水（金额整数分；流水号全账户唯一）
        flows = [
            ("BK-20261201-01", "DEBIT", 60_000, None),   # 扣款 A
            ("BK-20261201-02", "DEBIT", 80_000, None),   # 合扣 B（对应 I2+I3）
            ("BK-20261201-03", "DEBIT", 40_000, None),   # 扣款 C（与 A 分次覆盖 I1）
            ("BK-20261201-04", "DEBIT", 25_000, None),   # 未认扣款，留差额
            ("BK-20261201-FEE", "OTHER", -500, None),     # 手续费（其他支出）
        ]
        for serial, typ, amt, ref in flows:
            body = {"bank_serial": serial, "type": typ, "amount_cents": amt}
            if ref:
                body["ref_serial"] = ref
            status, out = call("POST", f"{P}/days/2026-12-01/flows", body)
            check(status == 201, f"录入流水 {serial} ({typ} {amt})")
        # 流水号原样重送 -> 幂等
        status, again = call("POST", f"{P}/days/2026-12-01/flows",
                             {"bank_serial": "BK-20261201-FEE",
                              "type": "OTHER", "amount_cents": -500})
        check(status == 200 and again["created"] is False,
              "银行流水号原样重送返回原结果（幂等）")

        # 5) 一次认领组：整组生效；顺序即提交顺序
        claim_items = [
            {"bank_serial": "BK-20261201-01", "instruction_serial": i1,
             "amount_cents": 60_000},   # 分次扣 I1 第一笔
            {"bank_serial": "BK-20261201-03", "instruction_serial": i1,
             "amount_cents": 40_000},   # 分次扣 I1 第二笔 -> I1 全额核实
            {"bank_serial": "BK-20261201-02", "instruction_serial": i2,
             "amount_cents": 50_000},   # 合扣 B 分摊给 I2
            {"bank_serial": "BK-20261201-02", "instruction_serial": i3,
             "amount_cents": 30_000},   # 合扣 B 分摊给 I3
        ]
        status, claim = call("POST", f"{P}/days/2026-12-01/claims",
                             {"claim_id": "CLM-20261201-01",
                              "items": claim_items})
        check(status == 201 and claim["effective_cents"] == 180_000,
              "认领组 4 条分摊整组生效（合计 180000 分）")
        # 同认领编号原样重送
        status, claim2 = call("POST", f"{P}/days/2026-12-01/claims",
                              {"claim_id": "CLM-20261201-01",
                               "items": claim_items})
        check(status == 200 and claim2["created"] is False,
              "认领编号原样重送返回原结果")
        # 改内容 -> 冲突
        status, conflict = call("POST", f"{P}/days/2026-12-01/claims",
                                {"claim_id": "CLM-20261201-01",
                                 "items": [{**claim_items[0],
                                            "amount_cents": 60_001}]})
        check(status == 409
              and conflict["error"]["code"] == "claim_input_conflict",
              "认领编号改内容报 409 冲突")

        # 6) 封账 D1：余额勾稽 + 业务差额留档
        status, sealed = call("POST", f"{P}/days/2026-12-01/seal")
        check(status == 200 and sealed["balances"]["balanced"],
              "D1 期初+流水勾稽到实报期末，封账成功")
        show("D1 封账报告（余额/差异摘要）", 200, {
            "day": sealed["day"], "status": sealed["status"],
            "balances": sealed["balances"],
            "unclaimed_debits": [
                {"bank_serial": d["bank_serial"],
                 "unclaimed_cents": d["unclaimed_cents"]}
                for d in sealed["debits"] if d["unclaimed_cents"] > 0],
            "unverified_instructions": [
                {"serial": i["serial"], "status": i["status"],
                 "unverified_cents": i["unverified_cents"]}
                for i in sealed["instructions"]
                if i["unverified_cents"] > 0],
            "anomalies": sealed["anomalies"],
        }, limit=4000)
        check({a["code"] for a in sealed["anomalies"]} == {
            "pending_with_actual_debit",
            "rejected_with_actual_debit",
            "receipt_success_under_deducted"},
            "D1 列明三类回执/实扣差异")

        # 7) D2（2026-12-02）：期初必须 = D1 实报期末 1,794,500
        status, d2 = call("POST", f"{P}/days", {
            "day": "2026-12-02", "opening_cents": 1_794_500,
            "closing_cents": 1_814_500})
        check(status == 201, "开启 D2，期初衔接 D1 实报期末")

        # 晚到退款 30000，引用 D1 的合扣流水 BK-...-02（原 80000）：
        # 该扣款已全额认领、未认领池为 0 -> 按反序冲掉同组最后一行
        # （BK-02 -> I3 的 30000）。
        status, refund = call("POST", f"{P}/days/2026-12-02/flows", {
            "bank_serial": "BK-20261202-R1", "type": "REFUND",
            "amount_cents": 30_000,
            "ref_serial": "BK-20261201-02"})
        check(status == 201, "D2 录入晚到退款")
        check(len(refund["clawbacks"]) == 1
              and refund["clawbacks"][0]["instruction_serial"] == i3
              and refund["clawbacks"][0]["amount_cents"] == 30_000,
              "退款反序冲回 I3 分摊 30000（先冲未认领池，不足才冲分摊）")
        show("退款冲回记录", 200, refund["clawbacks"])

        # 人工纠正：撤回 D1 的 CLM-...-01；I3 那行已被退款冲完，
        # 只撤回尚有效的 3 行共 150000。
        status, wd = call("POST", f"{P}/days/2026-12-02/withdrawals",
                          {"withdraw_id": "WDR-20261202-01",
                           "claim_id": "CLM-20261201-01"})
        check(status == 201 and wd["total_reversed_cents"] == 150_000,
              "撤回错配认领：仅反转尚有效分摊 150000")
        # 撤回编号重送幂等
        status, wd2 = call("POST", f"{P}/days/2026-12-02/withdrawals",
                           {"withdraw_id": "WDR-20261202-01",
                            "claim_id": "CLM-20261201-01"})
        check(status == 200 and wd2["created"] is False,
              "撤回请求原样重送返回原结果")

        # D2 新扣款 10000；把留下的差额改配：
        # BK-D1-04 未认 25000 + BK-D1-01 撤回后余 15000 -> I4（原额 40000，
        # 回执成功但此前零实扣）；新扣款 BK-D2-01 10000 -> I2（仍欠 40000）。
        call("POST", f"{P}/days/2026-12-02/flows", {
            "bank_serial": "BK-20261202-01", "type": "DEBIT",
            "amount_cents": 10_000})
        status, c2 = call("POST", f"{P}/days/2026-12-02/claims",
                          {"claim_id": "CLM-20261202-01", "items": [
                              {"bank_serial": "BK-20261201-04",
                               "instruction_serial": i4,
                               "amount_cents": 25_000},
                              {"bank_serial": "BK-20261201-01",
                               "instruction_serial": i4,
                               "amount_cents": 15_000},
                              {"bank_serial": "BK-20261202-01",
                               "instruction_serial": i2,
                               "amount_cents": 10_000}]})
        check(status == 201 and c2["effective_cents"] == 50_000,
              "D2 新认领组把差额改配到正确指令（合计 50000）")

        # 晚到回执：I1 封账时 PENDING，此刻银行回 SUCCESS
        call("POST", "/finance/bank/callbacks",
             {"serial": i1, "result": "SUCCESS"})

        # D2 流水净额 = 退款 +30000 - 新扣款 10000 = +20000，
        # 期初 1,794,500 -> 期末 1,814,500，配平封账。
        status, d2sealed = call("POST", f"{P}/days/2026-12-02/seal")
        check(status == 200 and d2sealed["balances"]["balanced"],
              "D2 余额勾稽并封账")

        # 8) 快照对比：D1 原结果不变；当前事实/D2 已演进
        status, d1_after = call("GET", f"{P}/days/2026-12-01")
        check(d1_after["frozen"] is True
              and [a["code"] for a in d1_after["anomalies"]]
              == ["pending_with_actual_debit",
                  "pending_with_actual_debit",
                  "rejected_with_actual_debit",
                  "receipt_success_under_deducted"],
              "D1 封账快照保持封账当时的四类记录，晚到事件不改原结果")
        i1_snap = next(i for i in d1_after["instructions"]
                       if i["serial"] == i1)
        check(i1_snap["status"] == "PENDING"
              and i1_snap["matched_cents"] == 100_000,
              "D1 快照中 I1 仍是封账时的 PENDING+足额实扣")
        status, overview = call("GET", f"{P}/overview")
        i4_now = next(i for i in overview["instructions"]
                      if i["serial"] == i4)
        check(i4_now["matched_cents"] == 40_000
              and i4_now["unverified_cents"] == 0,
              "当前事实：I4 已由 D2 改配足额核实")
        show("D2 封账报告差异与冲回", 200, {
            "balances": d2sealed["balances"],
            "claims": [c["claim_id"] for c in d2sealed["claims"]],
            "reversals": [
                {"kind": r["kind"], "amount_cents": r["amount_cents"],
                 "claim_id": r["claim_id"],
                 "bank_serial": r["bank_serial"],
                 "instruction_serial": r["instruction_serial"]}
                for r in d2sealed["reversals"]],
            "anomalies": [
                {"code": a["code"], "instruction_serial": a["instruction_serial"],
                 "difference_cents": a["difference_cents"]}
                for a in d2sealed["anomalies"]],
        }, limit=4000)

        print("\n演示完成：对账日 D1/D2 均已封账，快照可查、差额可续办、"
              "重启后仍可续办（见 tests/test_reconciliation_concurrency.py）。")
    finally:
        httpd.shutdown()
        httpd.server_close()
        tmp.cleanup()


if __name__ == "__main__":
    main()
