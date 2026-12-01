"""单账户银行对账流程端到端业务测试（真实 HTTP 服务 + 临时 SQLite 库）。

覆盖需求全链路：
  - 对账日开启门禁、日期链、期初=上次实报期末、同时只开一个日、幂等/冲突；
  - 银行流水录入：全账户唯一流水号幂等/改内容冲突、三类流水金额与方向校验、
    退款引用原扣款且累计不超退；
  - 认领组整组生效/拒绝、扣款与指令双上限、组内累计上限、分次扣与合扣分摊、
    认领编号幂等/内容冲突；
  - 退款先冲未认领池、再按认领生效反序（同次按提交倒序）冲有效分摊；
  - 撤回只反转尚有效分摊、撤回编号幂等/冲突、重复撤回；
  - 封账余额勾稽条件、业务差额留档、封账快照对晚到事件 immutable；
  - 三类回执/实扣差异（成功实扣不足、在途已有实扣、拒付仍有实扣）；
  - 对账不写回付款/回执状态；同义前缀路由与全局入口；日报告记录归属。

复跑方式（仓库根目录）：
    python3 -I -m unittest tests.test_reconciliation_business -v
    bash run_tests.sh   # 会一并发现本文件
"""
from __future__ import annotations

import unittest

from support import HttpFixture

P = "/reconciliation"


class ReconBusinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = HttpFixture()
        # 合作方 1=P1(S1)、2=P2(S1)；明细 1,2,3 -> P1，4 -> P2
        self.fx.formal_two_payees()

    def tearDown(self) -> None:
        self.fx.close()

    # ------------------------------------------------------------ 夹具

    def make_instructions(self, plan, batch_no="BATCH-RECON"):
        """plan: [(detail_id, amount_cents), ...]。

        返回 (by_amount, by_detail)：
          by_amount = {指令原额: serial}（要求各笔金额不同）；
          by_detail = {明细 ID: serial}（无金额歧义）。
        """
        for did, amt in plan:
            status, body = self.fx.post(
                "/finance/payables", {"detail_id": did, "amount": amt})
            assert status == 201, body
        status, batch = self.fx.post(
            "/finance/batches",
            {"batch_no": batch_no, "detail_ids": [d for d, _ in plan]})
        assert status == 201, batch
        by_amount = {i["amount_cents"]: i["serial"]
                     for i in batch["instructions"]}
        by_detail = {it["payable"]["detail_id"]: it["instruction"]["serial"]
                     for it in batch["items"] if it["instruction"]}
        return by_amount, by_detail

    def open_day(self, day="2026-12-01", opening=2_000_000,
                 closing=None, prefix=P):
        body = {"day": day, "opening_cents": opening,
                "closing_cents": opening if closing is None else closing}
        return self.fx.post(f"{prefix}/days", body)

    def add_flow(self, day, serial, ftype, amount, **extra):
        body = {"bank_serial": serial, "type": ftype,
                "amount_cents": amount}
        body.update(extra)
        return self.fx.post(f"{P}/days/{day}/flows", body)

    def claim(self, day, claim_id, items):
        return self.fx.post(
            f"{P}/days/{day}/claims",
            {"claim_id": claim_id, "items": items})

    def withdraw(self, day, withdraw_id, claim_id):
        return self.fx.post(
            f"{P}/days/{day}/withdrawals",
            {"withdraw_id": withdraw_id, "claim_id": claim_id})

    def seal(self, day):
        return self.fx.post(f"{P}/days/{day}/seal")

    def report(self, day):
        status, body = self.fx.get(f"{P}/days/{day}")
        assert status == 200, body
        return body

    def rich_day1(self):
        """构造题述标准场景并封 D1，返回关键编号与封账报告。

        指令：I1=100000(d1) I2=50000(d2) I3=30000(d3) I4=40000(d4)
        D1 流水：BK-D1-1 扣 60000、BK-D1-2 扣 80000（合扣）、
                 BK-D1-3 扣 40000、BK-D1-4 扣 25000（未认）、
                 BK-FEE OTHER -500；期初 2,000,000 -> 期末 1,794,500。
        认领 CLM-D1-1 四条（同组按序）：
                 BK-D1-1->I1 60000、BK-D1-3->I1 40000（分次扣）、
                 BK-D1-2->I2 50000、BK-D1-2->I3 30000（合扣分摊）。
        回执：I4 SUCCESS 但零认领（成功实扣不足 40000）；
              I3 REJECTED 却有 30000 实扣认领。
        """
        ser, _ = self.make_instructions(
            [(1, 100000), (2, 50000), (3, 30000), (4, 40000)])
        i1, i2, i3, i4 = (ser[100000], ser[50000],
                          ser[30000], ser[40000])
        self.fx.post("/finance/bank/callbacks",
                     {"serial": i4, "result": "SUCCESS"})
        self.fx.post("/finance/bank/callbacks",
                     {"serial": i3, "result": "REJECTED"})
        status, body = self.open_day(closing=1_794_500)
        assert status == 201, body
        for serial, ftype, amt, extra in [
                ("BK-D1-1", "DEBIT", 60000, {}),
                ("BK-D1-2", "DEBIT", 80000, {}),
                ("BK-D1-3", "DEBIT", 40000, {}),
                ("BK-D1-4", "DEBIT", 25000, {}),
                ("BK-FEE", "OTHER", -500, {})]:
            status, body = self.add_flow("2026-12-01", serial, ftype,
                                         amt, **extra)
            assert status == 201, body
        status, body = self.claim("2026-12-01", "CLM-D1-1", [
            {"bank_serial": "BK-D1-1", "instruction_serial": i1,
             "amount_cents": 60000},
            {"bank_serial": "BK-D1-3", "instruction_serial": i1,
             "amount_cents": 40000},
            {"bank_serial": "BK-D1-2", "instruction_serial": i2,
             "amount_cents": 50000},
            {"bank_serial": "BK-D1-2", "instruction_serial": i3,
             "amount_cents": 30000},
        ])
        assert status == 201, body
        status, sealed = self.seal("2026-12-01")
        assert status == 200, sealed
        assert sealed["balances"]["balanced"] is True
        return {"ser": ser, "i1": i1, "i2": i2, "i3": i3, "i4": i4,
                "sealed": sealed}

    # ------------------------------------------------------------ 1. 阶段门禁

    def test_01_recon_writes_require_formal_phase(self) -> None:
        fx = HttpFixture()
        try:
            fx.seed_typical()
            fx.start_trial()  # 停在 TRIAL，财务/对账写入口均关闭
            status, body = fx.post("/reconciliation/days",
                                   {"day": "2026-12-01",
                                    "opening_cents": 1,
                                    "closing_cents": 1})
            self.assertEqual(status, 400, body)
            self.assertEqual(body["error"]["code"], "finance_not_active")
            status, body = fx.post("/reconciliation/days/2026-12-01/flows",
                                   {"bank_serial": "X", "type": "DEBIT",
                                    "amount_cents": 1})
            self.assertEqual(status, 400)
            self.assertEqual(body["error"]["code"], "finance_not_active")
        finally:
            fx.close()

    # ------------------------------------------------------------ 2. 开账校验

    def test_02_open_day_validates_date_and_integer_balances(self) -> None:
        for bad_day in ("2026/12/01", "2026-13-01", "12-01-2026", "", None):
            status, body = self.open_day(day=bad_day if bad_day else "",
                                        opening=100, closing=100)
            self.assertEqual(status, 400, (bad_day, body))
            self.assertEqual(body["error"]["code"], "bad_request")
        for bad in (1.5, "100", True, None):
            status, body = self.fx.post(
                P + "/days",
                {"day": "2026-12-01", "opening_cents": bad,
                 "closing_cents": 100})
            self.assertEqual(status, 400, (bad, body))

    def test_03_open_day_idempotent_conflict_and_single_open(self) -> None:
        payload = {"day": "2026-12-01", "opening_cents": 1_000_000,
                   "closing_cents": 999_000}
        status, first = self.fx.post(P + "/days", payload)
        self.assertEqual(status, 201, first)
        self.assertTrue(first["created"])
        self.assertEqual(first["status"], "OPEN")
        # 原样重送：200 + created:false，同一份日报告
        status, again = self.fx.post(P + "/days", payload)
        self.assertEqual(status, 200, again)
        self.assertFalse(again["created"])
        self.assertEqual(again["created_at"], first["created_at"])
        # 改余额 -> 409
        status, body = self.fx.post(
            P + "/days", {**payload, "closing_cents": 998_000})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "recon_day_input_conflict")
        # 已有开放日时再开另一个日期 -> 409
        status, body = self.open_day(day="2026-12-02", opening=999_000,
                                     closing=999_000)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "recon_day_already_open")
        self.assertEqual(body["error"]["details"][0]["open_day"],
                         "2026-12-01")
        # 日列表只有一个日
        days = self.fx.get(P + "/days")[1]
        self.assertEqual([d["day"] for d in days], ["2026-12-01"])

    # ------------------------------------------------------------ 3. 日期链/封账

    def test_04_day_chain_order_and_opening_equals_last_closing(self) -> None:
        # 期初 100000、银行实报期末 99000（含一笔尚未录入的 1000 费用）
        self.open_day(opening=100_000, closing=99_000)
        # 无流水时勾稽不上 -> 封账被拒，日仍开放，差异结构完整
        status, body = self.seal("2026-12-01")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "balance_not_reconciled")
        bal = body["error"]["details"][0]
        self.assertEqual(bal["flow_net_cents"], 0)
        self.assertEqual(bal["computed_closing_cents"], 100_000)
        self.assertEqual(bal["difference_cents"], -1_000)
        # 补录 -1000 手续费后勾稽配平 -> 封账成功
        status, _ = self.add_flow("2026-12-01", "BK-FEE", "OTHER", -1_000)
        self.assertEqual(status, 201)
        status, sealed = self.seal("2026-12-01")
        self.assertEqual(status, 200, sealed)
        self.assertTrue(sealed["balances"]["balanced"])
        self.assertEqual(sealed["balances"]["closing_reported_cents"], 99_000)

        # 开更早的日期 -> 顺序冲突
        status, body = self.open_day(day="2026-11-30", opening=99_000,
                                     closing=99_000)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"],
                         "recon_day_order_violation")
        self.assertEqual(body["error"]["details"][0]
                         ["previous_sealed_day"], "2026-12-01")
        # 日期更晚但期初不等于上次实报期末 99000 -> 期初冲突
        status, body = self.open_day(day="2026-12-02", opening=99_999,
                                    closing=99_999)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "recon_opening_mismatch")
        self.assertEqual(
            body["error"]["details"][0]["expected_opening_cents"], 99_000)
        # 正确衔接（期初=上次实报期末）-> 成功；空日配平可直接封
        status, d2 = self.open_day(day="2026-12-02", opening=99_000,
                                   closing=99_000)
        self.assertEqual(status, 201, d2)
        status, sealed2 = self.seal("2026-12-02")
        self.assertEqual(status, 200, sealed2)
        self.assertTrue(sealed2["balances"]["balanced"])

    def test_05_balanced_day_seals_even_with_business_gaps(self) -> None:
        """算术配平即可封账；未认扣款/未核实指令/差异必须留在当日结果。"""
        ser, _ = self.make_instructions([(1, 50_000), (2, 30_000)])
        i1 = ser[50_000]
        self.fx.post("/finance/bank/callbacks",
                     {"serial": i1, "result": "SUCCESS"})
        # 期初 100000，一笔扣款 40000（不认领），期末 60000，勾稽配平
        status, _ = self.open_day(opening=100_000, closing=60_000)
        self.assertEqual(status, 201)
        status, _ = self.add_flow("2026-12-01", "BK-1", "DEBIT", 40_000)
        self.assertEqual(status, 201)
        status, sealed = self.seal("2026-12-01")
        self.assertEqual(status, 200, sealed)
        self.assertEqual(sealed["status"], "SEALED")
        self.assertTrue(sealed["balances"]["balanced"])
        # 业务差额全部留档
        debits = {d["bank_serial"]: d for d in sealed["debits"]}
        self.assertEqual(debits["BK-1"]["unclaimed_cents"], 40_000)
        instr = {i["serial"]: i for i in sealed["instructions"]}
        self.assertEqual(instr[i1]["unverified_cents"], 50_000)
        codes = {(a["code"], a["instruction_serial"])
                 for a in sealed["anomalies"]}
        self.assertIn(("receipt_success_under_deducted", i1), codes)
        # 已封账日不能再录流水/认领
        status, body = self.add_flow("2026-12-01", "BK-2", "DEBIT", 1)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "recon_day_sealed")

    # ------------------------------------------------------------ 4. 流水

    def test_06_flow_serial_unique_idempotent_conflict_and_types(self) -> None:
        self.open_day(opening=1_000_000, closing=999_000)
        status, first = self.add_flow("2026-12-01", "BK-1", "DEBIT", 10_000)
        self.assertEqual(status, 201, first)
        self.assertTrue(first["created"])
        self.assertEqual(first["flow"]["direction"], "OUT")
        # 原样重送：返回原流水、不重复入账
        status, again = self.add_flow("2026-12-01", "BK-1", "DEBIT", 10_000)
        self.assertEqual(status, 200, again)
        self.assertFalse(again["created"])
        self.assertEqual(again["flow"]["flow_id"], first["flow"]["flow_id"])
        self.assertEqual(len(self.report("2026-12-01")["flows"]), 1)
        # 同流水号改金额/类型 -> 冲突
        status, body = self.add_flow("2026-12-01", "BK-1", "DEBIT", 10_001)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "bank_serial_conflict")
        status, body = self.add_flow("2026-12-01", "BK-1", "OTHER", -10_000)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "bank_serial_conflict")
        # 类型/金额校验
        for kwargs, code in [
                (dict(serial="BK-BAD1", ftype="DEBIT", amount=0),
                 "invalid_amount"),
                (dict(serial="BK-BAD2", ftype="DEBIT", amount=-5),
                 "invalid_amount"),
                (dict(serial="BK-BAD3", ftype="OTHER", amount=0),
                 "invalid_amount"),
                (dict(serial="BK-BAD4", ftype="WHAT", amount=1),
                 "bad_request")]:
            status, body = self.add_flow(
                "2026-12-01", kwargs["serial"], kwargs["ftype"],
                kwargs["amount"])
            self.assertEqual(status, 400, kwargs)
            self.assertEqual(body["error"]["code"], code)
        # OTHER 带正负方向均可
        self.assertEqual(
            self.add_flow("2026-12-01", "BK-IN", "OTHER", 300)[0], 201)
        self.assertEqual(
            self.add_flow("2026-12-01", "BK-OUT", "OTHER", -700)[0], 201)
        out = self.report("2026-12-01")["flows"]
        by = {f["bank_serial"]: f for f in out}
        self.assertEqual(by["BK-IN"]["direction"], "IN")
        self.assertEqual(by["BK-OUT"]["direction"], "OUT")
        self.assertEqual(by["BK-OUT"]["signed_cents"], -700)

    def test_07_refund_reference_and_cumulative_cap(self) -> None:
        self.open_day(opening=1_000_000, closing=999_000)
        self.add_flow("2026-12-01", "BK-D", "DEBIT", 10_000)
        # 退款必须引用原扣款
        status, body = self.add_flow("2026-12-01", "BK-R0", "REFUND", 100,
                                     )
        self.assertEqual(status, 400)  # 缺 ref_serial
        status, body = self.add_flow("2026-12-01", "BK-RX", "REFUND", 100,
                                     ref_serial="BK-NOPE")
        self.assertEqual(status, 404)
        # 引用 OTHER 流水 -> 409
        self.add_flow("2026-12-01", "BK-O", "OTHER", -100)
        status, body = self.add_flow("2026-12-01", "BK-RO", "REFUND", 100,
                                     ref_serial="BK-O")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "ref_target_not_debit")
        # 正常退 6000
        status, r1 = self.add_flow("2026-12-01", "BK-R1", "REFUND", 6_000,
                                   ref_serial="BK-D")
        self.assertEqual(status, 201, r1)
        # 再退 5000：累计 11000 > 原额 10000 -> 409，且零副作用
        status, body = self.add_flow("2026-12-01", "BK-R2", "REFUND", 5_000,
                                     ref_serial="BK-D")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "refund_exceeds_original")
        det = body["error"]["details"][0]
        self.assertEqual(det["already_refunded_cents"], 6_000)
        self.assertEqual(det["remaining_refundable_cents"], 4_000)
        # 恰好退剩余 4000 -> 成功
        status, _ = self.add_flow("2026-12-01", "BK-R2", "REFUND", 4_000,
                                  ref_serial="BK-D")
        self.assertEqual(status, 201)
        debit = next(d for d in self.report("2026-12-01")["debits"]
                     if d["bank_serial"] == "BK-D")
        self.assertEqual(debit["refunded_cents"], 10_000)
        self.assertEqual(debit["unclaimed_cents"], 0)

    # ------------------------------------------------------------ 5. 认领

    def test_08_claim_group_all_or_nothing_with_in_group_caps(self) -> None:
        ser, _ = self.make_instructions([(1, 10_000), (2, 5_000)])
        i1, i2 = ser[10_000], ser[5_000]
        self.open_day(opening=1_000_000, closing=999_000)
        self.add_flow("2026-12-01", "BK-A", "DEBIT", 6_000)
        self.add_flow("2026-12-01", "BK-B", "DEBIT", 4_000)
        self.add_flow("2026-12-01", "BK-C", "DEBIT", 100)

        # 组内同一扣款累计超过其额度（BK-C 100，两行各 60）-> 整组拒绝
        status, body = self.claim("2026-12-01", "C-BAD-GROUP", [
            {"bank_serial": "BK-C", "instruction_serial": i1,
             "amount_cents": 60},
            {"bank_serial": "BK-C", "instruction_serial": i2,
             "amount_cents": 60},
        ])
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "claim_rejected")
        reasons = [r["reason"] for line in body["error"]["details"]
                   for r in line["reasons"]]
        self.assertIn("debit_unclaimed_exceeded", reasons)
        # 整组零写入
        rep = self.report("2026-12-01")
        self.assertEqual(rep["claims"], [])
        self.assertTrue(all(d["claimed_effective_cents"] == 0
                            for d in rep["debits"]))

        # 组内同一指令累计超过指令额度（I2=5000，两行 3000+3000）
        status, body = self.claim("2026-12-01", "C-BAD-INSTR", [
            {"bank_serial": "BK-A", "instruction_serial": i2,
             "amount_cents": 3_000},
            {"bank_serial": "BK-B", "instruction_serial": i2,
             "amount_cents": 3_000},
        ])
        self.assertEqual(status, 409)
        self.assertIn("instruction_unverified_exceeded",
                      [r["reason"] for line in body["error"]["details"]
                       for r in line["reasons"]])

        # 含未知流水/未知指令/退款类型 -> 整组拒绝
        self.add_flow("2026-12-01", "BK-R", "REFUND", 10,
                      ref_serial="BK-A")  # 先给 BK-A 一笔退款不影响本用例额度
        status, body = self.claim("2026-12-01", "C-BAD-REFS", [
            {"bank_serial": "BK-NO", "instruction_serial": i1,
             "amount_cents": 1},
            {"bank_serial": "BK-A", "instruction_serial": "PAY-0000009999",
             "amount_cents": 1},
            {"bank_serial": "BK-R", "instruction_serial": i1,
             "amount_cents": 1},
        ])
        self.assertEqual(status, 409)
        codes = {r["reason"] for line in body["error"]["details"]
                 for r in line["reasons"]}
        self.assertEqual(codes,
                         {"unknown_bank_serial", "unknown_instruction",
                          "bank_serial_not_debit"})
        self.assertEqual(self.report("2026-12-01")["claims"], [])

    def test_09_claim_caps_residual_and_takes_effect(self) -> None:
        ser, _ = self.make_instructions([(1, 10_000)])
        i1 = ser[10_000]
        self.open_day(opening=1_000_000, closing=999_000)
        self.add_flow("2026-12-01", "BK-D", "DEBIT", 10_000)
        # 首次认领 6000
        status, c1 = self.claim("2026-12-01", "C1", [
            {"bank_serial": "BK-D", "instruction_serial": i1,
             "amount_cents": 6_000}])
        self.assertEqual(status, 201, c1)
        rep = self.report("2026-12-01")
        d = next(d for d in rep["debits"] if d["bank_serial"] == "BK-D")
        ins = next(i for i in rep["instructions"] if i["serial"] == i1)
        self.assertEqual(d["unclaimed_cents"], 4_000)
        self.assertEqual(ins["unverified_cents"], 4_000)
        # 再认 5000：双边上限都只剩 4000 -> 拒绝且零追加
        status, body = self.claim("2026-12-01", "C2", [
            {"bank_serial": "BK-D", "instruction_serial": i1,
             "amount_cents": 5_000}])
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "claim_rejected")
        # 认剩余 4000 -> 全额配平
        status, c2 = self.claim("2026-12-01", "C2", [
            {"bank_serial": "BK-D", "instruction_serial": i1,
             "amount_cents": 4_000}])
        self.assertEqual(status, 201, c2)
        rep = self.report("2026-12-01")
        d = next(d for d in rep["debits"] if d["bank_serial"] == "BK-D")
        ins = next(i for i in rep["instructions"] if i["serial"] == i1)
        self.assertEqual((d["unclaimed_cents"], ins["unverified_cents"]),
                         (0, 0))
        # 已认满后任何新分摊都被拒
        status, _ = self.claim("2026-12-01", "C3", [
            {"bank_serial": "BK-D", "instruction_serial": i1,
             "amount_cents": 1}])
        self.assertEqual(status, 409)

    def test_10_installment_and_combined_split_preserve_order(self) -> None:
        """一笔指令分次扣（I1 由两笔扣款覆盖）+ 一笔合扣拆分（BK-X 拆 I2/I3）。"""
        ser, _ = self.make_instructions(
            [(1, 100_000), (2, 50_000), (3, 30_000)])
        i1, i2, i3 = ser[100_000], ser[50_000], ser[30_000]
        self.open_day(opening=1_000_000, closing=900_000)
        self.add_flow("2026-12-01", "BK-A", "DEBIT", 60_000)
        self.add_flow("2026-12-01", "BK-B", "DEBIT", 40_000)
        self.add_flow("2026-12-01", "BK-X", "DEBIT", 80_000)
        status, claim = self.claim("2026-12-01", "C-SPLIT", [
            {"bank_serial": "BK-A", "instruction_serial": i1,
             "amount_cents": 60_000},
            {"bank_serial": "BK-B", "instruction_serial": i1,
             "amount_cents": 40_000},
            {"bank_serial": "BK-X", "instruction_serial": i2,
             "amount_cents": 50_000},
            {"bank_serial": "BK-X", "instruction_serial": i3,
             "amount_cents": 30_000},
        ])
        self.assertEqual(status, 201, claim)
        # 提交顺序落为 line_seq 1..4
        self.assertEqual([it["line_seq"] for it in claim["items"]],
                         [1, 2, 3, 4])
        self.assertEqual([(it["bank_serial"], it["instruction_serial"],
                           it["amount_cents"]) for it in claim["items"]],
                         [("BK-A", i1, 60_000), ("BK-B", i1, 40_000),
                          ("BK-X", i2, 50_000), ("BK-X", i3, 30_000)])
        rep = self.report("2026-12-01")
        self.assertEqual({d["bank_serial"]: d["unclaimed_cents"]
                          for d in rep["debits"]},
                         {"BK-A": 0, "BK-B": 0, "BK-X": 0})
        self.assertEqual({i["serial"]: i["unverified_cents"]
                          for i in rep["instructions"]
                          if i["serial"] in (i1, i2, i3)},
                         {i1: 0, i2: 0, i3: 0})
        # GET 认领端点可按编号取回同一组
        status, got = self.fx.get(f"{P}/claims/C-SPLIT")
        self.assertEqual(status, 200)
        self.assertEqual(len(got["items"]), 4)

    def test_11_claim_idempotent_rerun_and_content_conflict(self) -> None:
        ser, _ = self.make_instructions([(1, 10_000)])
        i1 = ser[10_000]
        self.open_day(opening=1_000_000, closing=999_000)
        self.add_flow("2026-12-01", "BK-D", "DEBIT", 10_000)
        items = [{"bank_serial": "BK-D", "instruction_serial": i1,
                  "amount_cents": 10_000}]
        status, first = self.claim("2026-12-01", "CLM-X", items)
        self.assertEqual(status, 201)
        alloc_id = first["items"][0]["allocation_id"]
        # 原样重送 -> 200 原结果
        status, again = self.claim("2026-12-01", "CLM-X", items)
        self.assertEqual(status, 200)
        self.assertFalse(again["created"])
        self.assertEqual(again["items"][0]["allocation_id"], alloc_id)
        self.assertEqual(len(self.report("2026-12-01")["claims"]), 1)
        # 改金额 -> 冲突
        status, body = self.claim("2026-12-01", "CLM-X", [
            {"bank_serial": "BK-D", "instruction_serial": i1,
             "amount_cents": 9_999}])
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "claim_input_conflict")
        # 换顺序（内容集合相同但提交顺序改变）也算改内容 -> 冲突，
        # 因为同次认领顺序决定退款反序冲回的先后。
        # 用两条全新指令（明细 3/4，金额不同避免映射歧义）与两笔新扣款。
        ser3, by_detail3 = self.make_instructions(
            [(3, 10_000), (4, 20_000)], batch_no="B3")
        o1, o2 = ser3[10_000], ser3[20_000]
        self.assertEqual(by_detail3[3], o1)
        self.add_flow("2026-12-01", "BK-E", "DEBIT", 10_000)
        self.add_flow("2026-12-01", "BK-F", "DEBIT", 10_000)
        status, c1 = self.claim("2026-12-01", "CLM-ORDER", [
            {"bank_serial": "BK-F", "instruction_serial": o1,
             "amount_cents": 1},
            {"bank_serial": "BK-E", "instruction_serial": o2,
             "amount_cents": 1}])
        self.assertEqual(status, 201, c1)
        status, body = self.claim("2026-12-01", "CLM-ORDER", [
            {"bank_serial": "BK-E", "instruction_serial": o2,
             "amount_cents": 1},
            {"bank_serial": "BK-F", "instruction_serial": o1,
             "amount_cents": 1}])
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "claim_input_conflict")

    # ------------------------------------------------------------ 6. 退款冲回

    def test_12_refund_first_consumes_unclaimed_pool(self) -> None:
        """退款 <= 扣款未认领池时，只缩减未认领池，不冲任何分摊。"""
        ser, _ = self.make_instructions([(1, 10_000)])
        i1 = ser[10_000]
        self.open_day(opening=1_000_000, closing=999_000)
        self.add_flow("2026-12-01", "BK-D", "DEBIT", 10_000)
        self.claim("2026-12-01", "C1", [
            {"bank_serial": "BK-D", "instruction_serial": i1,
             "amount_cents": 4_000}])
        # 未认领池 = 6000；退 3000 全部由池承担
        status, rf = self.add_flow("2026-12-01", "BK-R", "REFUND", 3_000,
                                   ref_serial="BK-D")
        self.assertEqual(status, 201, rf)
        self.assertEqual(rf["clawbacks"], [])
        rep = self.report("2026-12-01")
        d = next(d for d in rep["debits"] if d["bank_serial"] == "BK-D")
        ins = next(i for i in rep["instructions"] if i["serial"] == i1)
        self.assertEqual(d["refunded_cents"], 3_000)
        self.assertEqual(d["claimed_effective_cents"], 4_000)
        self.assertEqual(d["unclaimed_cents"], 3_000)
        self.assertEqual(ins["matched_cents"], 4_000)
        self.assertEqual(ins["unverified_cents"], 6_000)
        # 冲回记录里没有 REFUND_CLAWBACK（退款流水自身在 flows 中）
        self.assertEqual(rep["reversals"], [])

    def test_13_refund_clawback_reverse_order_within_and_across_claims(self):
        """退款超过未认领池时，按认领生效反序冲分摊：
        晚认领先冲；同次认领按提交顺序倒序。"""
        ser, _ = self.make_instructions(
            [(1, 5_000), (2, 4_000), (3, 6_000)])
        ia, ib, ic = ser[5_000], ser[4_000], ser[6_000]
        self.open_day(opening=1_000_000, closing=999_000)
        # 一笔合扣扣款 10000，认领合计恰好 10000：
        self.add_flow("2026-12-01", "BK-D", "DEBIT", 10_000)
        # C1（较早生效）：两行，line1 -> IA 5000、line2 -> IC 2000
        status, c1 = self.claim("2026-12-01", "C1", [
            {"bank_serial": "BK-D", "instruction_serial": ia,
             "amount_cents": 5_000},
            {"bank_serial": "BK-D", "instruction_serial": ic,
             "amount_cents": 2_000}])
        self.assertEqual(status, 201, c1)
        # C2（较晚生效）：一行 -> IB 3000（IB 原额 4000）
        status, c2 = self.claim("2026-12-01", "C2", [
            {"bank_serial": "BK-D", "instruction_serial": ib,
             "amount_cents": 3_000}])
        self.assertEqual(status, 201, c2)
        # 未认领池=0；退款 3000 -> 反序优先级：C2（claim id 大）的 IB 行
        # 先被整笔冲掉（同次只有一行）。
        status, rf = self.add_flow("2026-12-01", "BK-R1", "REFUND", 3_000,
                                   ref_serial="BK-D")
        self.assertEqual(status, 201, rf)
        self.assertEqual(
            [(c["claim_id"], c["instruction_serial"], c["amount_cents"],
              c["line_seq"]) for c in rf["clawbacks"]],
            [("C2", ib, 3_000, 1)])
        rep = self.report("2026-12-01")
        ib_view = next(i for i in rep["instructions"] if i["serial"] == ib)
        self.assertEqual(ib_view["matched_cents"], 0)
        self.assertEqual(ib_view["unverified_cents"], 4_000)

        # 再退 7000（累计 10000 到顶）：剩余有效为 C1 的 IC 2000、IA 5000。
        # 反序且同次按提交倒序：先 C1 line2（IC 2000 冲完），
        # 再 C1 line1（IA 5000 冲完）。
        status, rf2 = self.add_flow("2026-12-01", "BK-R2", "REFUND", 7_000,
                                    ref_serial="BK-D")
        self.assertEqual(status, 201, rf2)
        self.assertEqual(
            [(c["claim_id"], c["instruction_serial"], c["amount_cents"],
              c["line_seq"]) for c in rf2["clawbacks"]],
            [("C1", ic, 2_000, 2), ("C1", ia, 5_000, 1)])
        rep = self.report("2026-12-01")
        views = {i["serial"]: i for i in rep["instructions"]}
        self.assertEqual(views[ib]["matched_cents"], 0)
        self.assertEqual(views[ic]["matched_cents"], 0)
        self.assertEqual(views[ia]["matched_cents"], 0)
        self.assertEqual((views[ia]["unverified_cents"],
                          views[ic]["unverified_cents"],
                          views[ib]["unverified_cents"]),
                         (5_000, 6_000, 4_000))
        d = next(d for d in rep["debits"] if d["bank_serial"] == "BK-D")
        self.assertEqual((d["refunded_cents"],
                          d["claimed_effective_cents"],
                          d["unclaimed_cents"]),
                         (10_000, 0, 0))
        # 冲回记录共 3 条，顺序即入账/冲回顺序
        kinds = [(r["kind"], r["amount_cents"]) for r in rep["reversals"]]
        self.assertEqual(kinds, [
            ("REFUND_CLAWBACK", 3_000),
            ("REFUND_CLAWBACK", 2_000),
            ("REFUND_CLAWBACK", 5_000)])

    # ------------------------------------------------------------ 7. 撤回

    def test_14_withdraw_reverses_only_effective_and_is_idempotent(self):
        """退款部分冲回后撤回：只反转该次认领尚有效部分；撤回编号幂等。"""
        ser, _ = self.make_instructions([(1, 4_000), (2, 6_000)])
        ib, ia = ser[4_000], ser[6_000]
        self.open_day(opening=1_000_000, closing=999_000)
        self.add_flow("2026-12-01", "BK-D", "DEBIT", 10_000)
        # C1 两行：-> IB 4000、-> IA 6000
        self.claim("2026-12-01", "C1", [
            {"bank_serial": "BK-D", "instruction_serial": ib,
             "amount_cents": 4_000},
            {"bank_serial": "BK-D", "instruction_serial": ia,
             "amount_cents": 6_000}])
        # 退款 3000：反序先冲 C1 line2（IA 6000）3000，IA 仅剩 3000 有效
        self.add_flow("2026-12-01", "BK-R", "REFUND", 3_000,
                      ref_serial="BK-D")
        # 在 D1 撤回 C1：line1 IB 仍有效 4000 全撤；line2 IA 仅余 3000 撤
        status, w = self.withdraw("2026-12-01", "W-1", "C1")
        self.assertEqual(status, 201, w)
        self.assertEqual(
            sorted((x["instruction_serial"], x["amount_cents"])
                    for x in w["reversed"]),
            sorted([(ib, 4_000), (ia, 3_000)]))
        self.assertEqual(w["total_reversed_cents"], 7_000)
        rep = self.report("2026-12-01")
        views = {i["serial"]: i for i in rep["instructions"]}
        # IB 恢复全额未核实；IA 因退款已冲 3000、撤回再恢复 3000 -> 全额
        self.assertEqual(views[ib]["unverified_cents"], 4_000)
        self.assertEqual(views[ia]["unverified_cents"], 6_000)
        d = next(d for d in rep["debits"] if d["bank_serial"] == "BK-D")
        # 退款 3000 占池；有效分摊归零；未认领池 = 10000-3000-0 = 7000
        self.assertEqual(d["unclaimed_cents"], 7_000)
        # 撤回记录两条 WITHDRAW + 一条 REFUND_CLAWBACK
        self.assertEqual(
            sorted(r["kind"] for r in rep["reversals"]),
            ["REFUND_CLAWBACK", "WITHDRAW", "WITHDRAW"])

        # 撤回原样重送 -> 200 原结果，不新增冲回
        status, again = self.withdraw("2026-12-01", "W-1", "C1")
        self.assertEqual(status, 200)
        self.assertFalse(again["created"])
        self.assertEqual(again["total_reversed_cents"], 7_000)
        self.assertEqual(len(self.report("2026-12-01")["reversals"]), 3)
        # 同撤回编号改目标 -> 冲突
        status, body = self.withdraw("2026-12-01", "W-1", "OTHER-C")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"],
                         "withdrawal_input_conflict")
        # 另一撤回编号再撤同一认领：已无有效分摊 -> 成功但金额为 0
        status, w2 = self.withdraw("2026-12-01", "W-2", "C1")
        self.assertEqual(status, 201, w2)
        self.assertEqual(w2["reversed"], [])
        self.assertEqual(w2["total_reversed_cents"], 0)
        # 撤回不存在的认领 -> 404
        status, body = self.withdraw("2026-12-01", "W-3", "GHOST")
        self.assertEqual(status, 404)

    def test_15_withdrawn_amounts_become_reclaimable(self) -> None:
        """撤回后金额重新可认领：用新认领组把撤回的错配改配到正确指令。"""
        ser, by_detail = self.make_instructions(
            [(1, 10_000), (2, 20_000)])
        i1, i2 = by_detail[1], by_detail[2]
        self.assertEqual(i1, ser[10_000])
        self.open_day(opening=1_000_000, closing=999_000)
        self.add_flow("2026-12-01", "BK-D", "DEBIT", 10_000)
        self.claim("2026-12-01", "C-WRONG", [
            {"bank_serial": "BK-D", "instruction_serial": i1,
             "amount_cents": 10_000}])
        self.withdraw("2026-12-01", "W-1", "C-WRONG")
        # 扣款与 I1 都恢复全额可认领；改认给 I2（原额 20000）
        status, c = self.claim("2026-12-01", "C-RIGHT", [
            {"bank_serial": "BK-D", "instruction_serial": i2,
             "amount_cents": 10_000}])
        self.assertEqual(status, 201, c)
        rep = self.report("2026-12-01")
        views = {i["serial"]: i for i in rep["instructions"]}
        self.assertEqual(views[i1]["matched_cents"], 0)
        self.assertEqual(views[i1]["unverified_cents"], 10_000)
        self.assertEqual(views[i2]["matched_cents"], 10_000)
        self.assertEqual(views[i2]["unverified_cents"], 10_000)
        d = next(d for d in rep["debits"] if d["bank_serial"] == "BK-D")
        self.assertEqual(d["unclaimed_cents"], 0)

    # ------------------------------------------------------------ 8. 封账快照

    def test_16_sealed_day_snapshot_immutable_to_late_events(self) -> None:
        """封账后晚到退款/撤回/新认领/回执都不改原日报告，只进后续日。"""
        ctx = self.rich_day1()
        d1 = self.report("2026-12-01")
        snapshot_anomalies = d1["anomalies"]
        snapshot_instructions = d1["instructions"]
        snapshot_debits = d1["debits"]
        snapshot_claims = d1["claims"]
        snapshot_reversals = d1["reversals"]
        self.assertEqual(len(snapshot_claims), 1)
        self.assertEqual(snapshot_reversals, [])

        # D2：衔接开账（期初=D1 实报期末 1,794,500），流水净额 +20000
        status, d2_open = self.open_day(
            day="2026-12-02", opening=1_794_500, closing=1_814_500)
        self.assertEqual(status, 201, d2_open)
        # 晚到退款（引用已封账 D1 的合扣流水）-> 反序冲掉 I3 那行 30000
        status, rf = self.add_flow(
            "2026-12-02", "BK-D2-R1", "REFUND", 30_000,
            ref_serial="BK-D1-2")
        self.assertEqual(status, 201, rf)
        self.assertEqual(rf["clawbacks"][0]["instruction_serial"], ctx["i3"])
        # 人工纠正：撤回 D1 的 CLM-D1-1（尚有效 150000；I3 行已被退款冲完）
        status, w = self.withdraw("2026-12-02", "W-D2-1", "CLM-D1-1")
        self.assertEqual(status, 201)
        self.assertEqual(w["total_reversed_cents"], 150_000)
        # D2 新扣款 + 对已封账扣款的重新认领
        self.add_flow("2026-12-02", "BK-D2-D1", "DEBIT", 10_000)
        status, c2 = self.claim("2026-12-02", "CLM-D2-1", [
            {"bank_serial": "BK-D1-4", "instruction_serial": ctx["i4"],
             "amount_cents": 25_000},
            {"bank_serial": "BK-D1-1", "instruction_serial": ctx["i4"],
             "amount_cents": 15_000},
            {"bank_serial": "BK-D2-D1", "instruction_serial": ctx["i2"],
             "amount_cents": 10_000}])
        self.assertEqual(status, 201, c2)
        # 晚到回执：I1 在封账时 PENDING，此刻补 SUCCESS
        status, cb = self.fx.post(
            "/finance/bank/callbacks",
            {"serial": ctx["i1"], "result": "SUCCESS"})
        self.assertEqual(status, 200, cb)
        # 封 D2
        status, d2sealed = self.seal("2026-12-02")
        self.assertEqual(status, 200, d2sealed)
        self.assertTrue(d2sealed["balances"]["balanced"])

        # 原 D1 结果逐段保持封账当时
        d1_after = self.report("2026-12-01")
        self.assertTrue(d1_after["frozen"])
        self.assertEqual(d1_after["status"], "SEALED")
        self.assertEqual(d1_after["anomalies"], snapshot_anomalies)
        self.assertEqual(d1_after["instructions"], snapshot_instructions)
        self.assertEqual(d1_after["debits"], snapshot_debits)
        self.assertEqual(d1_after["claims"], snapshot_claims)
        self.assertEqual(d1_after["reversals"], snapshot_reversals)
        # 快照里 I1 仍是 PENDING（晚到 SUCCESS 不回改原结果）
        i1_snap = next(i for i in d1_after["instructions"]
                       if i["serial"] == ctx["i1"])
        self.assertEqual(i1_snap["status"], "PENDING")
        self.assertEqual(i1_snap["matched_cents"], 100_000)
        # 而当前事实（overview / D2 报告）已变化
        overview = self.fx.get(f"{P}/overview")[1]
        i1_now = next(i for i in overview["instructions"]
                      if i["serial"] == ctx["i1"])
        self.assertEqual(i1_now["status"], "SUCCESS")
        self.assertEqual(i1_now["matched_cents"], 0)  # 认领已撤回
        # D2 报告记录了当日的退款冲回、撤回与认领
        d2 = self.report("2026-12-02")
        self.assertEqual([c["claim_id"] for c in d2["claims"]],
                         ["CLM-D2-1"])
        self.assertEqual(sorted(r["kind"] for r in d2["reversals"]),
                         ["REFUND_CLAWBACK", "WITHDRAW", "WITHDRAW",
                          "WITHDRAW"])
        # D2 封账时的当前事实：晚到的 I1 SUCCESS 回执 + 其认领已撤回，
        # 于是 I1 成为"成功实扣不足"；I2 仍有 10000 在途实扣。
        # （这些晚到事实只进 D2 快照，D1 原结果不变。）
        self.assertEqual(
            [(a["code"], a["instruction_serial"]) for a in d2["anomalies"]],
            [("receipt_success_under_deducted", ctx["i1"]),
             ("pending_with_actual_debit", ctx["i2"])])

    # ------------------------------------------------------------ 9. 差异分类

    def test_17_anomaly_categories_and_consistent_amounts(self) -> None:
        ser, _ = self.make_instructions(
            [(1, 100_000), (2, 50_000), (3, 30_000), (4, 40_000)])
        i_ok, i_succ_short, i_pend_part, i_rej = (
            ser[100_000], ser[50_000], ser[30_000], ser[40_000])
        self.open_day(opening=1_000_000, closing=999_000)
        self.add_flow("2026-12-01", "BK-OK", "DEBIT", 100_000)
        self.add_flow("2026-12-01", "BK-PART", "DEBIT", 20_000)
        self.add_flow("2026-12-01", "BK-REJ", "DEBIT", 40_000)
        self.claim("2026-12-01", "C", [
            {"bank_serial": "BK-OK", "instruction_serial": i_ok,
             "amount_cents": 100_000},
            {"bank_serial": "BK-PART", "instruction_serial": i_pend_part,
             "amount_cents": 20_000},
            {"bank_serial": "BK-REJ", "instruction_serial": i_rej,
             "amount_cents": 40_000}])
        # 回执：i_ok SUCCESS 且足额 -> 无差异；i_succ_short SUCCESS 零认领
        # -> 成功实扣不足；i_pend_part 保持 PENDING 有实扣；i_rej REJECTED 有实扣
        self.fx.post("/finance/bank/callbacks",
                     {"serial": i_ok, "result": "SUCCESS"})
        self.fx.post("/finance/bank/callbacks",
                     {"serial": i_succ_short, "result": "SUCCESS"})
        self.fx.post("/finance/bank/callbacks",
                     {"serial": i_rej, "result": "REJECTED"})
        ov = self.fx.get(f"{P}/overview")[1]
        anomalies = {(a["code"], a["instruction_serial"]): a
                     for a in ov["anomalies"]}
        self.assertNotIn(("receipt_success_under_deducted", i_ok), anomalies)
        a1 = anomalies[("receipt_success_under_deducted", i_succ_short)]
        self.assertEqual((a1["instruction_amount_cents"],
                          a1["matched_cents"], a1["difference_cents"]),
                         (50_000, 0, 50_000))
        a2 = anomalies[("pending_with_actual_debit", i_pend_part)]
        self.assertEqual((a2["matched_cents"], a2["difference_cents"]),
                         (20_000, 20_000))
        a3 = anomalies[("rejected_with_actual_debit", i_rej)]
        self.assertEqual((a3["matched_cents"], a3["difference_cents"]),
                         (40_000, 40_000))
        # 日报告与 overview 的差异一致
        day_anom = {(a["code"], a["instruction_serial"])
                    for a in self.report("2026-12-01")["anomalies"]}
        self.assertEqual(day_anom, set(anomalies))

    def test_18_reconciliation_never_writes_back_to_payment(self) -> None:
        ctx = self.rich_day1()
        # 对账全套操作后，付款侧指令状态/应付状态完全由付款接口决定
        batch = self.fx.get("/finance/batches/BATCH-RECON")[1]
        statuses = {i["serial"]: i["status"] for i in batch["instructions"]}
        self.assertEqual(statuses[ctx["i1"]], "PENDING")
        self.assertEqual(statuses[ctx["i2"]], "PENDING")
        self.assertEqual(statuses[ctx["i3"]], "REJECTED")
        self.assertEqual(statuses[ctx["i4"]], "SUCCESS")
        payables = {p["detail_id"]: p["status"]
                    for p in self.fx.get("/finance/payables")[1]}
        # d3 的指令被拒 -> 应付回到 OPEN；d4 指令成功 -> SETTLED；
        # d1/d2 仍 IN_FLIGHT（无预付款抵扣）
        self.assertEqual(payables[1], "IN_FLIGHT")
        self.assertEqual(payables[2], "IN_FLIGHT")
        self.assertEqual(payables[3], "OPEN")
        self.assertEqual(payables[4], "SETTLED")

    # ------------------------------------------------------------ 10. 路由/查询

    def test_19_alias_prefixes_and_global_endpoints(self) -> None:
        # /finance/reconciliation 同义前缀开账
        status, b = self.open_day(prefix="/finance/reconciliation")
        self.assertEqual(status, 201, b)
        # /recon 前缀查询日列表
        status, days = self.fx.get("/recon/days")
        self.assertEqual(status, 200)
        self.assertEqual(days[0]["day"], "2026-12-01")
        # 全局流水入口：day 放请求体
        status, b = self.fx.post(P + "/flows", {
            "day": "2026-12-01", "bank_serial": "G1",
            "type": "OTHER", "amount_cents": 1})
        self.assertEqual(status, 201, b)
        # 全局认领入口（day 缺省 -> 唯一开放日）
        ser, _ = self.make_instructions([(1, 100)], batch_no="B-ALIAS")
        self.add_flow("2026-12-01", "G-D", "DEBIT", 100)
        status, b = self.fx.post(P + "/claims", {
            "claim_id": "G-C", "items": [
                {"bank_serial": "G-D",
                 "instruction_serial": ser[100], "amount_cents": 100}]})
        self.assertEqual(status, 201, b)
        # 全局撤回入口
        status, b = self.fx.post(P + "/withdrawals", {
            "withdraw_id": "G-W", "claim_id": "G-C"})
        self.assertEqual(status, 201, b)
        # 不存在的前缀路径 -> 主路由 404
        status, b = self.fx.get("/nope/whatever")
        self.assertEqual(status, 404)
        # 命中对账前缀但子路由不存在 -> 对账 404
        status, b = self.fx.get(P + "/does-not-exist")
        self.assertEqual(status, 404)
        self.assertEqual(b["error"]["code"], "not_found")

    def test_20_global_write_without_open_day_conflicts(self) -> None:
        # 不开任何日直接走全局认领 -> 409
        ser, _ = self.make_instructions([(1, 100)], batch_no="B-NOOPEN")
        status, body = self.fx.post(P + "/claims", {
            "claim_id": "C", "items": [
                {"bank_serial": "X",
                 "instruction_serial": ser[100], "amount_cents": 1}]})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "recon_no_open_day")

    def test_21_days_list_balance_flags_and_overview_shape(self) -> None:
        self.open_day(opening=1000, closing=900)
        self.add_flow("2026-12-01", "F", "OTHER", -100)
        days = self.fx.get(P + "/days")[1]
        self.assertEqual(len(days), 1)
        d = days[0]
        self.assertEqual((d["opening_cents"], d["closing_reported_cents"],
                          d["flow_net_cents"], d["computed_closing_cents"],
                          d["balanced"], d["flow_count"]),
                         (1000, 900, -100, 900, True, 1))
        ov = self.fx.get(P + "/overview")[1]
        self.assertEqual(ov["open_day"]["day"], "2026-12-01")
        self.assertIn("debits", ov)
        self.assertIn("instructions", ov)
        self.assertIn("anomalies", ov)
        # 未知日 404
        status, body = self.fx.get(P + "/days/2099-01-01")
        self.assertEqual(status, 404)
        status, body = self.fx.get(P + "/claims/NOPE")
        self.assertEqual(status, 404)


    def test_22_idempotent_replay_to_sealed_day_path_returns_original(self) -> None:
        """自定幂等键全局唯一：原日封账后，按原 URL 原样重送
        流水/认领/撤回仍只返回原结果；新写入封账日仍被拒绝。"""
        ser, _ = self.make_instructions([(1, 1_000)])
        i1 = ser[1_000]
        self.open_day(opening=10_000, closing=9_000)  # 净流 -1000
        flow_body = {"bank_serial": "BK-1", "type": "DEBIT",
                     "amount_cents": 1_000}
        status, f1 = self.fx.post(
            f"{P}/days/2026-12-01/flows", flow_body)
        self.assertEqual(status, 201)
        claim_body = {"claim_id": "C1", "items": [
            {"bank_serial": "BK-1", "instruction_serial": i1,
             "amount_cents": 1_000}]}
        status, c1 = self.fx.post(
            f"{P}/days/2026-12-01/claims", claim_body)
        self.assertEqual(status, 201)
        alloc_id = c1["items"][0]["allocation_id"]
        w_body = {"withdraw_id": "W1", "claim_id": "C1"}
        status, w1 = self.fx.post(
            f"{P}/days/2026-12-01/withdrawals", w_body)
        self.assertEqual(status, 201)
        self.assertEqual(w1["total_reversed_cents"], 1_000)
        status, sealed = self.seal("2026-12-01")
        self.assertEqual(status, 200, sealed)

        # 封账后按原日路径原样重送三类请求 -> 全部返回原结果而非封账冲突
        status, f_rep = self.fx.post(
            f"{P}/days/2026-12-01/flows", flow_body)
        self.assertEqual(status, 200, f_rep)
        self.assertFalse(f_rep["created"])
        self.assertEqual(f_rep["flow"]["flow_id"], f1["flow"]["flow_id"])

        status, c_rep = self.fx.post(
            f"{P}/days/2026-12-01/claims", claim_body)
        self.assertEqual(status, 200, c_rep)
        self.assertFalse(c_rep["created"])
        self.assertEqual(c_rep["items"][0]["allocation_id"], alloc_id)

        status, w_rep = self.fx.post(
            f"{P}/days/2026-12-01/withdrawals", w_body)
        self.assertEqual(status, 200, w_rep)
        self.assertFalse(w_rep["created"])
        self.assertEqual(w_rep["total_reversed_cents"], 1_000)

        # 同编号改内容重送 -> 仍是内容冲突（优先级高于日落状态）
        status, body = self.fx.post(
            f"{P}/days/2026-12-01/flows",
            {**flow_body, "amount_cents": 1_001})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "bank_serial_conflict")
        # 但向封账日发起全新写入 -> 409 封账
        status, body = self.add_flow("2026-12-01", "BK-NEW", "DEBIT", 1)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "recon_day_sealed")
        # 后续日可正常衔接开账
        status, d2 = self.open_day(day="2026-12-02", opening=9_000,
                                   closing=9_000)
        self.assertEqual(status, 201, d2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
