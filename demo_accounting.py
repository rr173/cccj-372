#!/usr/bin/env python3
"""银行资金会计入账全流程可复跑演示（零外部依赖，标准库 + 现有 HTTP 服务）。

在临时目录起真实 HTTP 服务，演示"一次入账 + 一次更正"：
  1. 走到 FORMAL，用现有付款接口生成两条付款指令；
  2. 对账日 D1：扣款/手续费/利息流水 + 认领，封账；
  3. 会计提交其他收支分类（手续费整笔、利息整笔）；
  4. 发布第一期（截止 D1）：复式凭证 + 各科目期初/本期借贷/期末余额；
  5. 更正：发现手续费科目记错，提交修订（手续费 -> 其他费用），
     再有一笔晚到退款冲回；D2 封账后发布第二期：
     调账凭证按各科目净变化入账，各科目承接上一期期末；
  6. 重复发布同一截止日：幂等取回同一期，不重复入账。

用法（仓库根目录）：
    python3 -I demo_accounting.py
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
A = "/accounting"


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


def show_vouchers(period: dict) -> None:
    print(f"\n--- 第 {period['seq']} 期凭证（截止 {period['cutoff_day']}）---")
    for v in period["vouchers"]:
        src = v["source"]
        ref = src.get("bank_serial") or src.get("claim_id") \
            or src.get("request_no") or src.get("ref")
        print(f"  {v['voucher_no']} [{v['kind']}] 来源={src['type']}:{ref}")
        for l in v["lines"]:
            dim = (f"（{l['store']}/合作方#{l['partner_id']}）"
                   if l["account"] == "门店付款" else "")
            side = "借" if l["debit_cents"] else "贷"
            amt = l["debit_cents"] or l["credit_cents"]
            print(f"      {side} {l['account']}{dim} {amt}")
        check(v["total_debit_cents"] == v["total_credit_cents"],
              f"{v['voucher_no']} 借贷相等 "
              f"{v['total_debit_cents']} == {v['total_credit_cents']}")


def show_accounts(period: dict) -> None:
    print(f"\n--- 第 {period['seq']} 期科目余额（借方正/贷方负）---")
    print(f"  {'科目':<6} {'期初':>12} {'本期借方':>12} "
          f"{'本期贷方':>12} {'期末':>12}")
    for a in period["accounts"]:
        print(f"  {a['account']:<6} {a['opening_cents']:>12} "
              f"{a['debit_cents']:>12} {a['credit_cents']:>12} "
              f"{a['closing_cents']:>12}")
        for d in a.get("details", []):
            print(f"      └ {d['store']}/合作方#{d['partner_id']}: "
                  f"期初 {d['opening_cents']} 借 {d['debit_cents']} "
                  f"贷 {d['credit_cents']} 期末 {d['closing_cents']}")


def main() -> None:
    global BASE
    tmp = tempfile.TemporaryDirectory()
    db_path = str(Path(tmp.name) / "demo-acct.db")
    bank_dir = Path(tmp.name) / "bank"
    httpd = build_server(db_path, "127.0.0.1", 0, bank_dir=str(bank_dir))
    port = httpd.server_address[1]
    BASE = f"http://127.0.0.1:{port}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f"会计入账演示服务：{BASE}  数据库：{db_path}")

    try:
        # 1) FORMAL + 两条付款指令（明细1->P1 合作方#1，明细2->P2 合作方#2）
        call("POST", "/admin/seed", {
            "partners": [
                {"store": "S1", "partner_no": "P1", "name": "甲A"},
                {"store": "S1", "partner_no": "P2", "name": "甲B"}],
            "details": [
                {"store": "S1", "partner_no": "P1", "title": "明细1"},
                {"store": "S1", "partner_no": "P2", "title": "明细2"}]})
        call("POST", "/admin/trial/start")
        call("POST", "/admin/activate")
        for did, amt in [(1, 120000), (2, 80000)]:
            call("POST", "/finance/payables",
                 {"detail_id": did, "amount": amt})
        status, batch = call("POST", "/finance/batches",
                             {"batch_no": "BAT-DEMO", "detail_ids": [1, 2]})
        check(status == 201, "生成付款批次与 2 条指令")
        ser = {i["amount_cents"]: i["serial"]
               for i in batch["instructions"]}
        i1, i2 = ser[120000], ser[80000]

        # 2) D1：扣款 120000+80000、手续费 -600、利息 +200，认领两笔，封账
        call("POST", f"{P}/days", {"day": "2026-12-01",
                                   "opening_cents": 1_000_000,
                                   "closing_cents": 799_600})
        for body in [
                {"bank_serial": "BK-PAY-1", "type": "DEBIT",
                 "amount_cents": 120000},
                {"bank_serial": "BK-PAY-2", "type": "DEBIT",
                 "amount_cents": 80000},
                {"bank_serial": "BK-FEE", "type": "OTHER",
                 "amount_cents": -600},
                {"bank_serial": "BK-INT", "type": "OTHER",
                 "amount_cents": 200}]:
            call("POST", f"{P}/days/2026-12-01/flows", body)
        status, _ = call("POST", f"{P}/days/2026-12-01/claims", {
            "claim_id": "CLM-DEMO-1", "items": [
                {"bank_serial": "BK-PAY-1", "instruction_serial": i1,
                 "amount_cents": 120000},
                {"bank_serial": "BK-PAY-2", "instruction_serial": i2,
                 "amount_cents": 80000}]})
        check(status == 201, "认领组整组生效（两笔扣款 -> 两条指令）")
        status, sealed = call("POST", f"{P}/days/2026-12-01/seal")
        check(status == 200 and sealed["balances"]["balanced"],
              "D1 余额勾稽通过并封账")

        # 3) 会计提交其他收支分类（请求号自定，幂等）
        status, c1 = call("POST", f"{A}/classifications", {
            "request_no": "CLS-20261201-01", "bank_serial": "BK-FEE",
            "splits": [{"account": "银行手续费", "amount_cents": 600}]})
        check(status == 201, "手续费整笔分类 -> 银行手续费 600")
        status, c2 = call("POST", f"{A}/classifications", {
            "request_no": "CLS-20261201-02", "bank_serial": "BK-INT",
            "splits": [{"account": "利息收入", "amount_cents": 200}]})
        check(status == 201, "利息整笔分类 -> 利息收入 200")
        status, again = call("POST", f"{A}/classifications", {
            "request_no": "CLS-20261201-02", "bank_serial": "BK-INT",
            "splits": [{"account": "利息收入", "amount_cents": 200}]})
        check(status == 200 and again["created"] is False,
              "分类请求号原样重送返回首次回执（幂等）")

        # 4) 发布第一期（截止 D1）
        status, p1 = call("POST", f"{A}/periods",
                          {"cutoff_day": "2026-12-01"})
        check(status == 201 and p1["created"], "发布第 1 期（截止 2026-12-01）")
        show_vouchers(p1)
        show_accounts(p1)
        acc1 = {a["account"]: a for a in p1["accounts"]}
        check(acc1["银行存款"]["opening_cents"] == 1_000_000,
              "首期银行存款期初 = 首日银行期初 1,000,000")
        check(acc1["期初结转"]["opening_cents"] == -1_000_000,
              "另一方记入期初结转（贷方 -1,000,000）")
        check(acc1["银行存款"]["closing_cents"] == 799_600,
              "银行存款期末 = 截止日银行实报期末 799,600")
        check(acc1["门店付款"]["closing_cents"] == 200_000,
              "门店付款期末 200,000（两笔认领）")

        # 5) 更正一：手续费科目记错 -> 修订分类（须带上一次请求号）
        status, stale = call("POST", f"{A}/classifications", {
            "request_no": "CLS-20261202-01", "bank_serial": "BK-FEE",
            "prev_request_no": "CLS-20261201-02",
            "splits": [{"account": "其他费用", "amount_cents": 600}]})
        check(status == 409
              and stale["error"]["code"] == "class_stale_revision",
              "prev 请求号不对的过期修订被拒绝")
        status, rev = call("POST", f"{A}/classifications", {
            "request_no": "CLS-20261202-01", "bank_serial": "BK-FEE",
            "prev_request_no": "CLS-20261201-01",
            "splits": [{"account": "其他费用", "amount_cents": 600}]})
        check(status == 201, "更正受理：手续费 600 改记 其他费用 600")

        # 更正二：银行退回 BK-PAY-2 的 30,000（先冲未认领池=0 -> 冲分摊）
        call("POST", f"{P}/days", {"day": "2026-12-02",
                                   "opening_cents": 799_600,
                                   "closing_cents": 829_600})
        status, refund = call("POST", f"{P}/days/2026-12-02/flows", {
            "bank_serial": "BK-RFD-1", "type": "REFUND",
            "amount_cents": 30000, "ref_serial": "BK-PAY-2"})
        check(status == 201 and refund["clawbacks"][0]["amount_cents"]
              == 30000, "晚到退款 30,000 反序冲回 CLM-DEMO-1 的分摊")
        status, sealed2 = call("POST", f"{P}/days/2026-12-02/seal")
        check(status == 200, "D2 封账")

        # 发布第二期：调账凭证 + 退款/冲回凭证，各科目承接上一期期末
        status, p2 = call("POST", f"{A}/periods",
                          {"cutoff_day": "2026-12-02"})
        check(status == 201 and p2["created"], "发布第 2 期（截止 2026-12-02）")
        show_vouchers(p2)
        show_accounts(p2)
        acc2 = {a["account"]: a for a in p2["accounts"]}
        check(acc2["银行手续费"]["closing_cents"] == 0
              and acc2["其他费用"]["closing_cents"] == 600,
              "调账后：银行手续费 600 -> 0，其他费用 0 -> 600")
        check(acc2["门店付款"]["closing_cents"] == 170_000,
              "退款冲回后门店付款 200,000 -> 170,000")
        check(acc2["银行存款"]["closing_cents"] == 829_600,
              "银行存款期末 = D2 实报期末 829,600（退款回到银行）")
        for a in p1["accounts"]:
            b2 = acc2[a["account"]]
            check(b2["opening_cents"] == a["closing_cents"],
                  f"科目 {a['account']} 第二期期初承接上一期期末 "
                  f"{a['closing_cents']}")

        # 6) 重复发布同一截止日：幂等取回，不重复入账
        status, repub = call("POST", f"{A}/periods",
                             {"cutoff_day": "2026-12-02"})
        check(status == 200 and repub["already_published"]
              and repub["vouchers"] == p2["vouchers"],
              "重复发布同一截止日返回同一期，凭证不重复入账")
        status, fetched = call("GET", f"{A}/periods/2026-12-01")
        check(status == 200 and fetched["vouchers"] == p1["vouchers"],
              "第 1 期按截止日重复取回，内容不变")

        # 凭证 -> 原始业务记录追溯
        adj = [v for v in p2["vouchers"]
               if v["kind"] == "CLASSIFY_ADJUST"][0]
        status, v = call("GET", f"{A}/vouchers/{adj['voucher_no']}")
        show("调账凭证追溯（触发它的原始业务记录）", status, v["source"])
        check(v["source"]["type"] == "classification"
              and v["source"]["bank_serial"] == "BK-FEE"
              and v["source"]["prev_request_no"] == "CLS-20261201-01",
              "调账凭证可追溯到分类请求、上一请求号与原银行流水")

        print("\n全部演示 invariant 通过 ✔")
    finally:
        httpd.shutdown()
        httpd.server_close()
        tmp.cleanup()


if __name__ == "__main__":
    main()
