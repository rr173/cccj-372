"""银行资金会计入账端到端业务测试（真实 HTTP 服务 + 临时 SQLite 库）。

覆盖需求全链路：
  - 期间发布：截止日须已封账、首期从最早对账日连续纳入、同一截止日幂等、
    截止日只能顺序向后、失败发布不占用期间或分类；
  - 首期期初：首日银行期初 -> 银行存款，对方记期初结转，其余科目零开始；
    后续期承接上一期期末；余额借方正、贷方负；
  - 资金凭证：扣款/退款/其他收支/认领/退款冲回/撤回冲回的借贷方向与金额，
    每张凭证借贷相等且可追到原始业务记录；回执不触发凭证；
  - 门店付款明细账按原付款登记时的门店+合作方 ID 归属，改号/改引用不改变；
  - 其他收支分类：整笔分类、多科目拆分合计=原流水绝对值、方向限定科目、
    请求号幂等/冲突、修订链（prev_request_no）、过期修订拒绝、
    首次分类转账、修订净变化调账、零变化只留记录、不记银行存款、
    晚于截止的流水分类留待后期、已入账分类及凭证可查；
  - 已发布期间按截止日重复取回内容一致。

复跑方式（仓库根目录）：
    python3 -I -m unittest tests.test_accounting_business -v
    bash run_tests.sh
"""
from __future__ import annotations

import unittest

from support import HttpFixture

A = "/accounting"
P = "/reconciliation"

# 科目
BANK, UNCLAIMED, STORE_PAY = "银行存款", "待认领付款", "门店付款"
UNCLASSIFIED = "待分类收支"
INTEREST, OTHER_INC = "利息收入", "其他收入"
FEE, OTHER_EXP = "银行手续费", "其他费用"
OPENING_EQUITY = "期初结转"


class AccountingBusinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = HttpFixture()
        # 合作方 1=P1(S1)、2=P2(S1)；明细 1,2,3 -> P1，4 -> P2
        self.fx.formal_two_payees()

    def tearDown(self) -> None:
        self.fx.close()

    # ------------------------------------------------------------ 夹具

    def make_instructions(self, plan, batch_no="BAT-A"):
        """plan: [(detail_id, amount)] -> {amount: serial}（金额需互不相同）。"""
        for did, amt in plan:
            status, body = self.fx.post(
                "/finance/payables", {"detail_id": did, "amount": amt})
            assert status == 201, body
        status, batch = self.fx.post(
            "/finance/batches",
            {"batch_no": batch_no, "detail_ids": [d for d, _ in plan]})
        assert status == 201, batch
        return {i["amount_cents"]: i["serial"]
                for i in batch["instructions"]}

    def open_day(self, day, opening, closing):
        status, body = self.fx.post(f"{P}/days", {
            "day": day, "opening_cents": opening, "closing_cents": closing})
        assert status == 201, body
        return body

    def flow(self, day, serial, ftype, amount, **extra):
        body = {"bank_serial": serial, "type": ftype, "amount_cents": amount}
        body.update(extra)
        status, out = self.fx.post(f"{P}/days/{day}/flows", body)
        assert status == 201, out
        return out

    def claim(self, day, claim_id, items):
        status, out = self.fx.post(
            f"{P}/days/{day}/claims", {"claim_id": claim_id, "items": items})
        assert status == 201, out
        return out

    def seal(self, day):
        status, out = self.fx.post(f"{P}/days/{day}/seal")
        assert status == 200 and out["balances"]["balanced"], out
        return out

    def publish(self, cutoff):
        return self.fx.post(f"{A}/periods", {"cutoff_day": cutoff})

    def period(self, cutoff):
        status, body = self.fx.get(f"{A}/periods/{cutoff}")
        assert status == 200, body
        return body

    def classify(self, request_no, bank_serial, splits, prev=None):
        body = {"request_no": request_no, "bank_serial": bank_serial,
                "splits": [{"account": a, "amount_cents": c}
                           for a, c in splits]}
        if prev is not None:
            body["prev_request_no"] = prev
        return self.fx.post(f"{A}/classifications", body)

    @staticmethod
    def accounts_of(period_view):
        return {a["account"]: a for a in period_view["accounts"]}

    @staticmethod
    def vouchers_of(period_view, kind=None):
        vs = period_view["vouchers"]
        if kind is not None:
            vs = [v for v in vs if v["kind"] == kind]
        return vs

    def assert_balanced(self, period_view):
        """每张凭证借贷相等；全科目合计 期初=期末=0、借=贷。"""
        for v in period_view["vouchers"]:
            self.assertEqual(v["total_debit_cents"],
                             v["total_credit_cents"], v)
            self.assertGreater(v["total_debit_cents"], 0, v)
            for line in v["lines"]:
                self.assertTrue(
                    (line["debit_cents"] > 0) != (line["credit_cents"] > 0),
                    line)
        t = period_view["totals"]
        self.assertEqual(t["opening_cents"], 0)
        self.assertEqual(t["closing_cents"], 0)
        self.assertEqual(t["debit_cents"], t["credit_cents"])
        for a in period_view["accounts"]:
            self.assertEqual(
                a["closing_cents"],
                a["opening_cents"] + a["debit_cents"] - a["credit_cents"], a)

    # ------------------------------------------------------------ 1. 首期全量入账

    def build_two_days(self):
        """构造两个封账日（题述标准场景的会计版）。

        指令：I1=100000(d1/P1) I2=50000(d2/P1) I3=30000(d3/P1) I4=40000(d4/P2)
        D1 2026-12-01：期初 2,000,000
          流水 BK-A 扣60000、BK-B 合扣80000、BK-C 扣40000、BK-FEE OTHER -500
          认领 CLM-1：BK-A->I1 60000、BK-B->I2 50000、BK-B->I3 30000
          期末 1,819,500
        D2 2026-12-02：期初 1,819,500
          退款 BK-R1 20000(ref BK-B)：BK-B 池=0 -> 反序冲 CLM-1 line3 20000
          撤回 WDR-1 撤 CLM-1：再冲 line1 60000、line2 50000、line3 余 10000
          利息 BK-INT OTHER +300；期末 1,839,800
        """
        ser = self.make_instructions(
            [(1, 100000), (2, 50000), (3, 30000), (4, 40000)])
        i1, i2, i3 = ser[100000], ser[50000], ser[30000]
        # 回执不改变资金凭证：I4 回执成功（无实扣）、I3 回执拒付（有实扣）
        self.fx.post("/finance/bank/callbacks",
                     {"serial": ser[40000], "result": "SUCCESS"})
        self.fx.post("/finance/bank/callbacks",
                     {"serial": i3, "result": "REJECTED"})

        self.open_day("2026-12-01", 2_000_000, 1_819_500)
        self.flow("2026-12-01", "BK-A", "DEBIT", 60000)
        self.flow("2026-12-01", "BK-B", "DEBIT", 80000)
        self.flow("2026-12-01", "BK-C", "DEBIT", 40000)
        self.flow("2026-12-01", "BK-FEE", "OTHER", -500)
        self.claim("2026-12-01", "CLM-1", [
            {"bank_serial": "BK-A", "instruction_serial": i1,
             "amount_cents": 60000},
            {"bank_serial": "BK-B", "instruction_serial": i2,
             "amount_cents": 50000},
            {"bank_serial": "BK-B", "instruction_serial": i3,
             "amount_cents": 30000}])
        self.seal("2026-12-01")

        self.open_day("2026-12-02", 1_819_500, 1_839_800)
        status, refund = self.fx.post(
            f"{P}/days/2026-12-02/flows",
            {"bank_serial": "BK-R1", "type": "REFUND",
             "amount_cents": 20000, "ref_serial": "BK-B"})
        assert status == 201, refund
        self.assertEqual(len(refund["clawbacks"]), 1)
        self.assertEqual(refund["clawbacks"][0]["amount_cents"], 20000)
        status, wd = self.fx.post(
            f"{P}/days/2026-12-02/withdrawals",
            {"withdraw_id": "WDR-1", "claim_id": "CLM-1"})
        assert status == 201, wd
        self.assertEqual(wd["total_reversed_cents"], 120000)
        self.flow("2026-12-02", "BK-INT", "OTHER", 300)
        self.seal("2026-12-02")
        return {"i1": i1, "i2": i2, "i3": i3}

    def test_01_first_period_full_posting(self):
        self.build_two_days()
        # 分类：手续费整笔、利息整笔
        status, c1 = self.classify("CLS-1", "BK-FEE", [(FEE, 500)])
        self.assertEqual(status, 201, c1)
        status, c2 = self.classify("CLS-2", "BK-INT", [(INTEREST, 300)])
        self.assertEqual(status, 201, c2)

        status, p1 = self.publish("2026-12-02")
        self.assertEqual(status, 201, p1)
        self.assertTrue(p1["created"])
        self.assertEqual(p1["seq"], 1)
        self.assertEqual(p1["days"], ["2026-12-01", "2026-12-02"])
        self.assert_balanced(p1)

        kinds = [v["kind"] for v in p1["vouchers"]]
        self.assertEqual(kinds, [
            "BANK_DEBIT", "BANK_DEBIT", "BANK_DEBIT",   # BK-A/B/C
            "BANK_OTHER",                                # BK-FEE
            "CLAIM",                                     # CLM-1
            "BANK_REFUND",                               # BK-R1
            "BANK_OTHER",                                # BK-INT
            "REVERSAL_CLAWBACK",                         # 退款冲回 20000
            "REVERSAL_WITHDRAW", "REVERSAL_WITHDRAW",
            "REVERSAL_WITHDRAW",                         # 撤回 60000/50000/10000
            "CLASSIFY", "CLASSIFY"])                     # CLS-1/CLS-2

        # 扣款：借 待认领付款 / 贷 银行存款
        v = self.vouchers_of(p1, "BANK_DEBIT")[0]
        self.assertEqual(
            [(l["account"], l["debit_cents"], l["credit_cents"])
             for l in v["lines"]],
            [(UNCLAIMED, 60000, 0), (BANK, 0, 60000)])
        self.assertEqual(v["source"]["bank_serial"], "BK-A")
        self.assertEqual(v["source"]["flow_type"], "DEBIT")

        # 其他支出：借 待分类收支 / 贷 银行存款；其他收入方向相反
        fee_v = [v for v in self.vouchers_of(p1, "BANK_OTHER")
                 if v["source"]["bank_serial"] == "BK-FEE"][0]
        self.assertEqual(
            [(l["account"], l["debit_cents"], l["credit_cents"])
             for l in fee_v["lines"]],
            [(UNCLASSIFIED, 500, 0), (BANK, 0, 500)])
        int_v = [v for v in self.vouchers_of(p1, "BANK_OTHER")
                 if v["source"]["bank_serial"] == "BK-INT"][0]
        self.assertEqual(
            [(l["account"], l["debit_cents"], l["credit_cents"])
             for l in int_v["lines"]],
            [(BANK, 300, 0), (UNCLASSIFIED, 0, 300)])

        # 认领：借 门店付款(门店+合作方明细) / 贷 待认领付款
        claim_v = self.vouchers_of(p1, "CLAIM")[0]
        self.assertEqual(claim_v["source"]["claim_id"], "CLM-1")
        store_lines = [l for l in claim_v["lines"]
                       if l["account"] == STORE_PAY]
        self.assertEqual(
            [(l["store"], l["partner_id"], l["debit_cents"])
             for l in store_lines],
            [("S1", 1, 60000), ("S1", 1, 50000), ("S1", 1, 30000)])
        self.assertEqual(claim_v["total_debit_cents"], 140000)

        # 退款：借 银行存款 / 贷 待认领付款
        rv = self.vouchers_of(p1, "BANK_REFUND")[0]
        self.assertEqual(rv["source"]["bank_serial"], "BK-R1")
        self.assertEqual(rv["source"]["ref_serial"], "BK-B")
        self.assertEqual(
            [(l["account"], l["debit_cents"], l["credit_cents"])
             for l in rv["lines"]],
            [(BANK, 20000, 0), (UNCLAIMED, 0, 20000)])

        # 退款冲回：借 待认领付款 / 贷 门店付款（原分摊归属 d3->P1）
        claw = self.vouchers_of(p1, "REVERSAL_CLAWBACK")[0]
        self.assertEqual(claw["source"]["kind"], "REFUND_CLAWBACK")
        self.assertEqual(claw["source"]["refund_serial"], "BK-R1")
        self.assertEqual(claw["source"]["claim_id"], "CLM-1")
        self.assertEqual(claw["source"]["line_seq"], 3)
        self.assertEqual(
            [(l["account"], l["debit_cents"], l["credit_cents"],
              l["store"], l["partner_id"]) for l in claw["lines"]],
            [(UNCLAIMED, 20000, 0, None, None),
             (STORE_PAY, 0, 20000, "S1", 1)])

        # 撤回冲回三行：60000/50000/10000，归属均为 S1/P1
        wds = self.vouchers_of(p1, "REVERSAL_WITHDRAW")
        self.assertEqual([v["source"]["amount_cents"] for v in wds],
                         [60000, 50000, 10000])
        for v in wds:
            self.assertEqual(v["source"]["withdraw_id"], "WDR-1")
            credit = [l for l in v["lines"] if l["account"] == STORE_PAY][0]
            self.assertEqual((credit["store"], credit["partner_id"]),
                             ("S1", 1))

        # 首次分类：待分类收支 -> 指定科目，不记银行存款
        cls_v = [v for v in self.vouchers_of(p1, "CLASSIFY")
                 if v["source"]["request_no"] == "CLS-1"][0]
        self.assertEqual(
            [(l["account"], l["debit_cents"], l["credit_cents"])
             for l in cls_v["lines"]],
            [(FEE, 500, 0), (UNCLASSIFIED, 0, 500)])
        cls2_v = [v for v in self.vouchers_of(p1, "CLASSIFY")
                  if v["source"]["request_no"] == "CLS-2"][0]
        self.assertEqual(
            [(l["account"], l["debit_cents"], l["credit_cents"])
             for l in cls2_v["lines"]],
            [(UNCLASSIFIED, 300, 0), (INTEREST, 0, 300)])
        for v in self.vouchers_of(p1, "CLASSIFY"):
            for l in v["lines"]:
                self.assertNotEqual(l["account"], BANK)

        # 科目余额
        acc = self.accounts_of(p1)
        # 银行存款：期初=首日银行期初；期末=截止日实报期末
        self.assertEqual(acc[BANK]["opening_cents"], 2_000_000)
        self.assertEqual(acc[BANK]["debit_cents"], 20000 + 300)
        self.assertEqual(acc[BANK]["credit_cents"], 180000 + 500)
        self.assertEqual(acc[BANK]["closing_cents"], 1_839_800)
        # 期初结转：首期另一方
        self.assertEqual(acc[OPENING_EQUITY]["opening_cents"], -2_000_000)
        self.assertEqual(acc[OPENING_EQUITY]["closing_cents"], -2_000_000)
        # 待认领付款 = 全部扣款未认领池：BK-A 60000 + BK-B 60000 + BK-C 40000
        self.assertEqual(acc[UNCLAIMED]["opening_cents"], 0)
        self.assertEqual(acc[UNCLAIMED]["closing_cents"], 160000)
        # 门店付款：认领 140000 - 冲回 20000 - 撤回 120000 = 0
        self.assertEqual(acc[STORE_PAY]["debit_cents"], 140000)
        self.assertEqual(acc[STORE_PAY]["credit_cents"], 140000)
        self.assertEqual(acc[STORE_PAY]["closing_cents"], 0)
        # 明细账：S1/P1 与 S1/P2（I4=40000 未认领，无门店付款）
        details = {(d["store"], d["partner_id"]): d
                   for d in acc[STORE_PAY]["details"]}
        self.assertEqual(details[("S1", 1)]["debit_cents"], 140000)
        self.assertEqual(details[("S1", 1)]["closing_cents"], 0)
        # 待分类收支：+500(支出) -500(分类) +(-300 收入) +300(分类) = 0
        self.assertEqual(acc[UNCLASSIFIED]["closing_cents"], 0)
        self.assertEqual(acc[FEE]["closing_cents"], 500)
        self.assertEqual(acc[INTEREST]["closing_cents"], -300)  # 贷方余额为负

        # 分类入账标记
        self.assertEqual(p1["classifications_posted"], ["CLS-1", "CLS-2"])
        status, c1_after = self.fx.get(f"{A}/classifications/CLS-1")
        self.assertTrue(c1_after["posted"])
        self.assertEqual(c1_after["period_cutoff_day"], "2026-12-02")
        self.assertEqual(c1_after["voucher_no"], cls_v["voucher_no"])

        # 与对账侧交叉核对：待认领付款期末 == 全部扣款未认领池合计
        status, ov = self.fx.get(f"{P}/overview")
        self.assertEqual(
            sum(d["unclaimed_cents"] for d in ov["debits"]), 160000)

    # ------------------------------------------------------------ 2. 后续期承接

    def test_02_second_period_inherits_closing(self):
        self.build_two_days()
        self.classify("CLS-1", "BK-FEE", [(FEE, 500)])
        self.classify("CLS-2", "BK-INT", [(INTEREST, 300)])
        status, p1 = self.publish("2026-12-02")
        self.assertEqual(status, 201, p1)

        # D3：新扣款 70000 中的 40000 认领给 I4（S1/P2），手续费零变化修订留痕
        i4 = [it for it in self.fx.get(
            "/finance/batches/BAT-A")[1]["items"]
            if it["payable"]["detail_id"] == 4][0]["instruction"]["serial"]
        self.open_day("2026-12-03", 1_839_800, 1_769_800)
        self.flow("2026-12-03", "BK-D", "DEBIT", 70000)
        self.claim("2026-12-03", "CLM-2", [
            {"bank_serial": "BK-D", "instruction_serial": i4,
             "amount_cents": 40000}])
        self.seal("2026-12-03")

        # 期间发布后提交的分类（追溯 D1 流水）+ 零变化修订
        status, c3 = self.classify("CLS-3", "BK-FEE", [(FEE, 500)],
                                   prev="CLS-1")
        self.assertEqual(status, 201, c3)
        status, p2 = self.publish("2026-12-03")
        self.assertEqual(status, 201, p2)
        self.assertEqual(p2["seq"], 2)
        self.assertEqual(p2["days"], ["2026-12-03"])
        self.assert_balanced(p2)

        acc1 = self.accounts_of(p1)
        acc2 = self.accounts_of(p2)
        # 每个科目：本期期初 == 上期期末
        for a in acc1:
            self.assertEqual(acc2[a]["opening_cents"],
                             acc1[a]["closing_cents"], a)
        # 门店付款明细账同样承接
        d1 = {(d["store"], d["partner_id"]): d
              for d in acc1[STORE_PAY]["details"]}
        d2 = {(d["store"], d["partner_id"]): d
              for d in acc2[STORE_PAY]["details"]}
        for k in d1:
            self.assertEqual(d2[k]["opening_cents"],
                             d1[k]["closing_cents"], k)
        # 本期新认领 I4 -> S1/P2 明细账 40000
        self.assertEqual(d2[("S1", 2)]["debit_cents"], 40000)
        self.assertEqual(d2[("S1", 2)]["closing_cents"], 40000)
        # 零变化修订只留分类记录、不产生凭证
        kinds = [v["kind"] for v in p2["vouchers"]]
        self.assertNotIn("CLASSIFY_ADJUST", kinds)
        self.assertNotIn("CLASSIFY", kinds)
        self.assertEqual(p2["classifications_posted"], ["CLS-3"])
        status, c3_after = self.fx.get(f"{A}/classifications/CLS-3")
        self.assertTrue(c3_after["posted"])
        self.assertIsNone(c3_after["voucher_no"])
        self.assertEqual(c3_after["period_cutoff_day"], "2026-12-03")
        # 银行存款期末 == D3 实报期末
        self.assertEqual(acc2[BANK]["closing_cents"], 1_769_800)

    # ------------------------------------------------------------ 3. 幂等与门禁

    def test_03_republish_same_cutoff_is_idempotent(self):
        self.build_two_days()
        self.classify("CLS-1", "BK-FEE", [(FEE, 500)])
        self.classify("CLS-2", "BK-INT", [(INTEREST, 300)])
        status, p1 = self.publish("2026-12-02")
        self.assertEqual(status, 201, p1)

        status, again = self.publish("2026-12-02")
        self.assertEqual(status, 200, again)
        self.assertFalse(again["created"])
        self.assertTrue(again["already_published"])
        # 凭证与科目余额完全一致
        self.assertEqual(again["vouchers"], p1["vouchers"])
        self.assertEqual(again["accounts"], p1["accounts"])
        # 数据库里仍只有一期、凭证数不变
        status, periods = self.fx.get(f"{A}/periods")
        self.assertEqual(len(periods), 1)
        self.assertEqual(periods[0]["voucher_count"],
                         len(p1["vouchers"]))

    def test_04_publish_guards(self):
        self.build_two_days()
        # 截止日必须已封账
        self.open_day("2026-12-03", 1_839_800, 1_839_800)
        status, body = self.publish("2026-12-03")
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "period_cutoff_unsealed")
        # 失败发布不占用期间
        status, periods = self.fx.get(f"{A}/periods")
        self.assertEqual(periods, [])
        # 不存在的截止日
        status, body = self.publish("2026-12-09")
        self.assertEqual(status, 404, body)
        # 非法日期格式
        status, body = self.publish("20261203")
        self.assertEqual(status, 400, body)
        # 封账后发布成功；之后更早日截止被拒绝
        self.seal("2026-12-03")
        status, p1 = self.publish("2026-12-03")
        self.assertEqual(status, 201, p1)
        status, body = self.publish("2026-12-02")
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "period_cutoff_not_forward")
        status, body = self.publish("2026-12-01")
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "period_cutoff_not_forward")

    def test_05_requires_formal_phase(self):
        fx = HttpFixture()
        try:
            fx.seed_typical()
            status, body = fx.post(f"{A}/periods",
                                   {"cutoff_day": "2026-12-01"})
            self.assertEqual(status, 400, body)
            self.assertEqual(body["error"]["code"], "finance_not_active")
            status, body = fx.post(f"{A}/classifications", {
                "request_no": "X", "bank_serial": "Y",
                "splits": [{"account": FEE, "amount_cents": 1}]})
            self.assertEqual(status, 400, body)
            self.assertEqual(body["error"]["code"], "finance_not_active")
        finally:
            fx.close()

    # ------------------------------------------------------------ 6. 分类规则

    def test_06_classification_validation(self):
        self.build_two_days()
        # 未封账日的 OTHER 不能分类
        self.open_day("2026-12-03", 1_839_800, 1_839_200)
        self.flow("2026-12-03", "BK-LATE", "OTHER", -600)
        status, body = self.classify("CLS-L", "BK-LATE", [(FEE, 600)])
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "class_flow_day_unsealed")
        self.seal("2026-12-03")

        # 流水不存在 / 非 OTHER
        status, body = self.classify("CLS-X", "BK-NOPE", [(FEE, 1)])
        self.assertEqual(status, 404, body)
        status, body = self.classify("CLS-X", "BK-A", [(FEE, 1)])
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "class_target_not_other")

        # 拆分合计必须等于原流水绝对值
        status, body = self.classify("CLS-X", "BK-FEE", [(FEE, 400)])
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "class_split_mismatch")
        # 方向科目限定：流出不能分到收入科目
        status, body = self.classify("CLS-X", "BK-FEE", [(INTEREST, 500)])
        self.assertEqual(status, 400, body)
        # 流入不能分到费用科目
        status, body = self.classify("CLS-X", "BK-INT", [(FEE, 300)])
        self.assertEqual(status, 400, body)
        # 未知科目 / 非正金额 / 空拆分
        status, body = self.classify("CLS-X", "BK-FEE", [("老板腰包", 500)])
        self.assertEqual(status, 400, body)
        status, body = self.classify("CLS-X", "BK-FEE", [(FEE, 0)])
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"]["code"], "invalid_amount")
        status, body = self.fx.post(f"{A}/classifications", {
            "request_no": "CLS-X", "bank_serial": "BK-FEE", "splits": []})
        self.assertEqual(status, 400, body)

        # 多科目拆分（合计=500）成功；同号异内容冲突；原样重送返回首次回执
        status, c1 = self.classify("CLS-1", "BK-FEE",
                                   [(FEE, 300), (OTHER_EXP, 200)])
        self.assertEqual(status, 201, c1)
        self.assertEqual(c1["total_cents"], 500)
        status, body = self.classify("CLS-1", "BK-FEE", [(FEE, 500)])
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"],
                         "classification_input_conflict")
        status, again = self.classify("CLS-1", "BK-FEE",
                                      [(OTHER_EXP, 200), (FEE, 300)])
        self.assertEqual(status, 200, again)
        self.assertFalse(again["created"])
        self.assertEqual(again["splits"], c1["splits"])

        # 首次分类不应带 prev；修订必须带 prev；过期修订拒绝
        status, body = self.classify("CLS-9", "BK-INT", [(INTEREST, 300)],
                                     prev="CLS-1")
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "class_stale_revision")
        status, body = self.classify("CLS-10", "BK-FEE",
                                     [(FEE, 100), (OTHER_EXP, 400)])
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "class_stale_revision")
        status, body = self.classify("CLS-10", "BK-FEE",
                                     [(FEE, 100), (OTHER_EXP, 400)],
                                     prev="CLS-999")
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "class_stale_revision")
        self.assertEqual(
            body["error"]["details"][0]["expected_prev_request_no"], "CLS-1")

    def test_07_revision_adjustment_voucher(self):
        self.build_two_days()
        self.classify("CLS-1", "BK-FEE", [(FEE, 500)])
        status, p1 = self.publish("2026-12-02")
        self.assertEqual(status, 201, p1)

        # 修订：手续费 500 -> 手续费 200 + 其他费用 300（跨科目净变化）
        status, c2 = self.classify("CLS-2", "BK-FEE",
                                   [(FEE, 200), (OTHER_EXP, 300)],
                                   prev="CLS-1")
        self.assertEqual(status, 201, c2)
        # 再修订：利息 300 收入改 其他收入（贷方科目间调整）
        self.classify("CLS-3", "BK-INT", [(INTEREST, 300)])
        status, p1b = self.publish("2026-12-02")  # 幂等，不影响
        self.assertEqual(status, 200, p1b)
        status, c4 = self.classify("CLS-4", "BK-INT", [(OTHER_INC, 300)],
                                   prev="CLS-3")

        self.open_day("2026-12-03", 1_839_800, 1_839_800)
        self.seal("2026-12-03")
        status, p2 = self.publish("2026-12-03")
        self.assertEqual(status, 201, p2)
        self.assert_balanced(p2)

        adjusts = self.vouchers_of(p2, "CLASSIFY_ADJUST")
        self.assertEqual(len(adjusts), 2)
        # 费用科目：借方性质，增加记借、减少记贷
        a1 = [v for v in adjusts
              if v["source"]["request_no"] == "CLS-2"][0]
        self.assertEqual(
            {(l["account"], l["debit_cents"], l["credit_cents"])
             for l in a1["lines"]},
            {(FEE, 0, 300), (OTHER_EXP, 300, 0)})
        # 收入科目：贷方性质，增加记贷、减少记借
        a2 = [v for v in adjusts
              if v["source"]["request_no"] == "CLS-4"][0]
        self.assertEqual(
            {(l["account"], l["debit_cents"], l["credit_cents"])
             for l in a2["lines"]},
            {(INTEREST, 300, 0), (OTHER_INC, 0, 300)})
        # 调账不记银行存款、不记待分类收支
        for v in adjusts:
            for l in v["lines"]:
                self.assertNotIn(l["account"], (BANK, UNCLASSIFIED))

        acc = self.accounts_of(p2)
        self.assertEqual(acc[FEE]["closing_cents"], 200)
        self.assertEqual(acc[OTHER_EXP]["closing_cents"], 300)
        self.assertEqual(acc[INTEREST]["closing_cents"], 0)
        self.assertEqual(acc[OTHER_INC]["closing_cents"], -300)
        # 已入账分类及其凭证仍可查
        for req in ("CLS-1", "CLS-2", "CLS-3", "CLS-4"):
            status, c = self.fx.get(f"{A}/classifications/{req}")
            self.assertEqual(status, 200, c)
            self.assertTrue(c["posted"], c)
        status, c2_after = self.fx.get(f"{A}/classifications/CLS-2")
        self.assertEqual(c2_after["voucher_no"], a1["voucher_no"])
        status, v = self.fx.get(f"{A}/vouchers/{a1['voucher_no']}")
        self.assertEqual(status, 200, v)
        self.assertEqual(v["source"]["bank_serial"], "BK-FEE")
        # 分类列表：全部 / 按流水过滤
        status, all_cls = self.fx.get(f"{A}/classifications")
        self.assertEqual(status, 200, all_cls)
        self.assertEqual([c["request_no"] for c in all_cls],
                         ["CLS-1", "CLS-2", "CLS-3", "CLS-4"])
        status, fee_cls = self.fx.get(
            f"{A}/classifications?bank_serial=BK-FEE")
        self.assertEqual([c["request_no"] for c in fee_cls],
                         ["CLS-1", "CLS-2"])

    def test_08_classification_waits_for_its_flow_period(self):
        """晚于本期截止的流水及其分类留待后期；追溯旧流水的分类计入最近期。"""
        self.build_two_days()
        self.classify("CLS-1", "BK-FEE", [(FEE, 500)])
        # D3 有一笔新 OTHER，封账后立即分类，但本期截止 D2 不含它
        self.open_day("2026-12-03", 1_839_800, 1_838_800)
        self.flow("2026-12-03", "BK-LATE", "OTHER", -1000)
        self.seal("2026-12-03")
        status, cl = self.classify("CLS-LATE", "BK-LATE",
                                   [(OTHER_EXP, 1000)])
        self.assertEqual(status, 201, cl)

        status, p1 = self.publish("2026-12-02")
        self.assertEqual(status, 201, p1)
        # BK-INT 未分类 -> 待分类收支留 -300；BK-LATE 及其分类不进本期
        self.assertEqual(p1["classifications_posted"], ["CLS-1"])
        acc = self.accounts_of(p1)
        self.assertEqual(acc[UNCLASSIFIED]["closing_cents"], -300)
        self.assertEqual(acc[BANK]["closing_cents"], 1_839_800)
        status, cl_after = self.fx.get(f"{A}/classifications/CLS-LATE")
        self.assertFalse(cl_after["posted"])

        # 下一期（截止 D3）纳入 BK-LATE 的流水凭证与分类凭证
        status, p2 = self.publish("2026-12-03")
        self.assertEqual(status, 201, p2)
        kinds = [v["kind"] for v in p2["vouchers"]]
        self.assertEqual(kinds, ["BANK_OTHER", "CLASSIFY"])
        self.assertEqual(p2["classifications_posted"], ["CLS-LATE"])
        acc2 = self.accounts_of(p2)
        self.assertEqual(acc2[UNCLASSIFIED]["closing_cents"], -300)
        self.assertEqual(acc2[OTHER_EXP]["closing_cents"], 1000)
        self.assertEqual(acc2[BANK]["closing_cents"], 1_838_800)

    # ------------------------------------------------------------ 9. 归属快照与回执

    def test_09_attribution_snapshot_immune_to_renumber(self):
        """认领/冲回按原付款登记时的门店+合作方 ID 记明细账；
        之后合作方改号、明细改引用、回执到达都不改变归属、不触发凭证。"""
        ser = self.make_instructions([(1, 100000), (4, 40000)])
        i1, i4 = ser[100000], ser[40000]
        # 登记后整笔变更：P1 改号 P1X、明细 1-4 全部改引用（终态合法）
        status, p1row = self.fx.get("/stores/S1/partners/P1")
        self.assertEqual(status, 200, p1row)
        status, chg = self.fx.post("/changes", {
            "partner_renumbers": [
                {"id": p1row["id"], "partner_no": "P1X"}],
            "detail_references": [
                {"id": d, "partner_no": "P1X"} for d in (1, 2, 3, 4)]})
        self.assertEqual(status, 200, chg)

        self.open_day("2026-12-01", 1_000_000, 860_000)
        self.flow("2026-12-01", "BK-1", "DEBIT", 100000)
        self.flow("2026-12-01", "BK-2", "DEBIT", 40000)
        self.claim("2026-12-01", "CLM-1", [
            {"bank_serial": "BK-1", "instruction_serial": i1,
             "amount_cents": 100000},
            {"bank_serial": "BK-2", "instruction_serial": i4,
             "amount_cents": 40000}])
        self.seal("2026-12-01")
        # 封账后回执才到达：不触发任何资金凭证
        self.fx.post("/finance/bank/callbacks",
                     {"serial": i1, "result": "SUCCESS"})
        self.fx.post("/finance/bank/callbacks",
                     {"serial": i4, "result": "SUCCESS"})

        status, p = self.publish("2026-12-01")
        self.assertEqual(status, 201, p)
        kinds = [v["kind"] for v in p["vouchers"]]
        self.assertEqual(kinds, ["BANK_DEBIT", "BANK_DEBIT", "CLAIM"])
        claim_v = self.vouchers_of(p, "CLAIM")[0]
        got = [(l["store"], l["partner_id"], l["debit_cents"])
               for l in claim_v["lines"] if l["account"] == STORE_PAY]
        # 归属仍是登记时的合作方 ID（1=P1、2=P2），与改号无关
        self.assertEqual(got, [("S1", 1, 100000), ("S1", 2, 40000)])

    # ------------------------------------------------------------ 10. 取回与追溯

    def test_10_period_retrieval_is_stable(self):
        self.build_two_days()
        self.classify("CLS-1", "BK-FEE", [(FEE, 500)])
        self.classify("CLS-2", "BK-INT", [(INTEREST, 300)])
        status, p1 = self.publish("2026-12-02")
        self.assertEqual(status, 201, p1)
        # 按截止日重复取回：内容逐字节一致
        g1 = self.period("2026-12-02")
        g2 = self.period("2026-12-02")
        self.assertEqual(g1, g2)
        self.assertEqual(g1["vouchers"], p1["vouchers"])
        self.assertEqual(g1["accounts"], p1["accounts"])
        # 晚到事件（D3 流水）不改写已发布期间
        self.open_day("2026-12-03", 1_839_800, 1_839_000)
        self.flow("2026-12-03", "BK-X", "OTHER", -800)
        g3 = self.period("2026-12-02")
        self.assertEqual(g3, g1)
        # 未发布截止日 404
        status, body = self.fx.get(f"{A}/periods/2026-12-03")
        self.assertEqual(status, 404, body)
        # 期间列表
        status, lst = self.fx.get(f"{A}/periods")
        self.assertEqual(len(lst), 1)
        self.assertEqual(lst[0]["cutoff_day"], "2026-12-02")
        self.assertEqual(lst[0]["voucher_count"], len(p1["vouchers"]))
        # 凭证可追溯：JV 号 -> 原始业务记录 -> 对账侧接口可查
        v0 = g1["vouchers"][0]
        status, v = self.fx.get(f"{A}/vouchers/{v0['voucher_no']}")
        self.assertEqual(status, 200, v)
        self.assertEqual(v["source"]["type"], "flow")
        serial = v["source"]["bank_serial"]
        status, day = self.fx.get(f"{P}/days/2026-12-01")
        self.assertIn(serial, [f["bank_serial"] for f in day["flows"]])
        claim_v = [v for v in g1["vouchers"] if v["kind"] == "CLAIM"][0]
        status, c = self.fx.get(
            f"{P}/claims/{claim_v['source']['claim_id']}")
        self.assertEqual(status, 200, c)
        # 未知凭证 404
        status, body = self.fx.get(f"{A}/vouchers/JV-9999999999")
        self.assertEqual(status, 404, body)

    def test_11_empty_period_and_accounts_overview(self):
        """无业务的对账日也能成期（零凭证），科目余额原样承接。"""
        self.build_two_days()
        self.classify("CLS-1", "BK-FEE", [(FEE, 500)])
        self.classify("CLS-2", "BK-INT", [(INTEREST, 300)])
        self.publish("2026-12-02")
        self.open_day("2026-12-03", 1_839_800, 1_839_800)
        self.seal("2026-12-03")
        status, p2 = self.publish("2026-12-03")
        self.assertEqual(status, 201, p2)
        self.assertEqual(p2["vouchers"], [])
        acc = self.accounts_of(p2)
        self.assertEqual(acc[BANK]["opening_cents"], 1_839_800)
        self.assertEqual(acc[BANK]["closing_cents"], 1_839_800)
        # 科目总览 = 最近一期期末
        status, ov = self.fx.get(f"{A}/accounts")
        self.assertEqual(status, 200, ov)
        self.assertEqual(ov["last_period_cutoff_day"], "2026-12-03")
        got = {a["account"]: a["closing_cents"] for a in ov["accounts"]}
        self.assertEqual(got[BANK], 1_839_800)
        self.assertEqual(got[FEE], 500)
        self.assertEqual(got[OPENING_EQUITY], -2_000_000)
        self.assertEqual(
            ov["store_payment_details"],
            [{"account": STORE_PAY, "store": "S1", "partner_id": 1,
              "closing_cents": 0}])

    def test_12_first_period_opening_equity(self):
        """首期：首日银行期初 -> 银行存款期初，对方记期初结转，其余科目零。"""
        self.open_day("2026-12-01", 777_700, 777_700)
        self.seal("2026-12-01")
        status, p1 = self.publish("2026-12-01")
        self.assertEqual(status, 201, p1)
        acc = self.accounts_of(p1)
        self.assertEqual(acc[BANK]["opening_cents"], 777_700)
        self.assertEqual(acc[OPENING_EQUITY]["opening_cents"], -777_700)
        for a in (UNCLAIMED, STORE_PAY, UNCLASSIFIED, INTEREST,
                  OTHER_INC, FEE, OTHER_EXP):
            self.assertEqual(acc[a]["opening_cents"], 0, a)
        self.assert_balanced(p1)


if __name__ == "__main__":
    unittest.main()
