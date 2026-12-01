"""财务付款流程端到端测试（真实 HTTP 服务 + 临时 SQLite 库）。

覆盖：
  登记幂等/冲突与收款人快照、金额校验；
  批次抵扣顺序、当场结清与付款指令、批次幂等/冲突、整批失败零占用；
  银行分次乱序回传、重复/相反/未知流水、拒付释放后重入批、旧流水不影响新批次；
  预付款余额查询、批次抵扣来源查询、FORMAL 阶段门禁、删除保护。

复跑方式（仓库根目录）：
    python3 -I -m unittest tests.test_finance_business -v
"""
from __future__ import annotations

import unittest

from support import HttpFixture


class FinanceBusinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = HttpFixture()
        self.fx.formal_two_payees()  # 合作方 1=P1, 2=P2；明细 1,2,3->P1，4->P2

    def tearDown(self) -> None:
        self.fx.close()

    # ------------------------------------------------ 1. 阶段门禁与入参

    def test_01_finance_writes_require_formal_phase(self) -> None:
        fx = HttpFixture()
        try:
            fx.seed_typical()
            # TRIAL 阶段财务写入口全部关闭
            fx.start_trial()
            for path, payload in (
                ("/finance/payables", {"detail_id": 1, "amount": 100}),
                ("/finance/prepayments",
                 {"bill_no": "B1", "partner_id": 1, "amount": 100}),
                ("/finance/batches",
                 {"batch_no": "X", "detail_ids": [1]}),
            ):
                status, body = fx.post(path, payload)
                self.assertEqual(status, 400, body)
                self.assertEqual(body["error"]["code"],
                                 "finance_not_active")
        finally:
            fx.close()

    def test_02_amount_must_be_positive_integer_cents(self) -> None:
        for bad in (0, -100, 1.5, "100", True, None):
            status, body = self.fx.post(
                "/finance/payables", {"detail_id": 1, "amount": bad})
            self.assertEqual(status, 400, (bad, body))
        status, body = self.fx.post(
            "/finance/prepayments",
            {"bill_no": "B", "partner_id": 1, "amount": 0})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_amount")

    # ------------------------------------------------ 2. 应付登记

    def test_03_payable_registration_snapshots_payee_and_is_idempotent(self) -> None:
        status, body = self.fx.post(
            "/finance/payables", {"detail_id": 1, "amount": 600})
        self.assertEqual(status, 201, body)
        self.assertEqual(body["status"], "OPEN")
        self.assertEqual(body["payee"], {
            "partner_id": 1, "store": "S1",
            "partner_no": "P1", "name": "甲A"})
        payable_id = body["payable_id"]

        # 原样重送：返回同一条记录，不新建
        status, again = self.fx.post(
            "/finance/payables", {"detail_id": 1, "amount": 600})
        self.assertEqual(status, 200)
        self.assertEqual(again["payable_id"], payable_id)
        self.assertEqual(len(self.fx.get("/finance/payables")[1]), 1)

    def test_04_payable_amount_change_conflicts(self) -> None:
        self.fx.post("/finance/payables", {"detail_id": 1, "amount": 600})
        status, body = self.fx.post(
            "/finance/payables", {"detail_id": 1, "amount": 601})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "payable_input_conflict")
        self.assertEqual(body["error"]["details"][0]["registered_amount"], 600)

    def test_05_payee_immutable_after_renumber_or_rereference(self) -> None:
        # 登记时明细 1 引用 P1（合作方 id=1）
        status, pay = self.fx.post(
            "/finance/payables", {"detail_id": 1, "amount": 500})
        self.assertEqual(status, 201)
        # 之后整笔变更：合作方 1 改号 P1->P1-NEW，三条 P1 明细跟随新号，
        # 其中明细 1 额外改引用到 P2。同一请求按终态校验，不留孤儿。
        status, body = self.fx.post("/changes", {
            "partner_renumbers": [{"id": 1, "partner_no": "P1-NEW"}],
            "detail_references": [
                {"id": 1, "partner_no": "P2"},
                {"id": 2, "partner_no": "P1-NEW"},
                {"id": 3, "partner_no": "P1-NEW"}],
        })
        self.assertEqual(status, 200, body)
        payables = self.fx.get("/finance/payables")[1]
        only = payables[0]
        self.assertEqual(only["payee"]["partner_id"], 1)  # 仍是首次认定的收款人
        self.assertEqual(only["payee"]["partner_no"], "P1")  # 快照保留旧号
        self.assertEqual(only["amount_cents"], 500)

    def test_06_register_payable_unknown_detail_is_404(self) -> None:
        status, body = self.fx.post(
            "/finance/payables", {"detail_id": 999, "amount": 100})
        self.assertEqual(status, 404)

    # ------------------------------------------------ 3. 预付款登记

    def test_07_prepayment_idempotent_and_conflict(self) -> None:
        payload = {"bill_no": "BILL-1", "partner_id": 1, "amount": 1000}
        status, first = self.fx.post("/finance/prepayments", payload)
        self.assertEqual(status, 201)
        self.assertEqual(first["available_cents"], 1000)
        # 原样重送
        status, again = self.fx.post("/finance/prepayments", payload)
        self.assertEqual(status, 200)
        self.assertEqual(again["prepayment_id"], first["prepayment_id"])
        # 同一到账单号改金额/收款人 -> 冲突
        status, body = self.fx.post(
            "/finance/prepayments",
            {"bill_no": "BILL-1", "partner_id": 1, "amount": 999})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"],
                         "prepayment_input_conflict")
        status, body = self.fx.post(
            "/finance/prepayments",
            {"bill_no": "BILL-1", "partner_id": 2, "amount": 1000})
        self.assertEqual(status, 409)

    # ------------------------------------------------ 4. 批次抵扣

    def _register(self, payable_amounts, prepayments):
        for did, amt in payable_amounts.items():
            status, body = self.fx.post(
                "/finance/payables", {"detail_id": did, "amount": amt})
            assert status == 201, body
        for bill, partner_id, amt in prepayments:
            status, body = self.fx.post("/finance/prepayments", {
                "bill_no": bill, "partner_id": partner_id, "amount": amt})
            assert status == 201, body

    def test_08_full_deduction_settles_on_the_spot_without_instruction(self) -> None:
        self._register({1: 500}, [("B1", 1, 500)])
        status, batch = self.fx.post(
            "/finance/batches", {"batch_no": "BAT-1", "detail_ids": [1]})
        self.assertEqual(status, 201, batch)
        item = batch["items"][0]
        self.assertEqual(item["bank_due_cents"], 0)
        self.assertIsNone(item["instruction"])
        self.assertEqual(item["payable"]["status"], "SETTLED")
        self.assertEqual(item["deduction_sources"], [
            {"allocation_id": 1, "bill_no": "B1", "prepayment_id": 1,
             "amount_cents": 500, "status": "DEDUCTED"}])
        self.assertEqual(batch["instructions"], [])
        # 无在途指令，批次当场即为 SETTLED
        self.assertEqual(batch["status"], "SETTLED")
        # 预付款全额已抵扣、无在途
        pp = self.fx.get("/finance/prepayments/bills/B1")[1]
        self.assertEqual((pp["available_cents"], pp["in_flight_cents"],
                          pp["deducted_cents"]), (0, 0, 500))

    def test_09_partial_deduction_holds_share_and_creates_instruction(self) -> None:
        self._register({1: 800}, [("B1", 1, 300)])
        status, batch = self.fx.post(
            "/finance/batches", {"batch_no": "BAT-1", "detail_ids": [1]})
        self.assertEqual(status, 201)
        item = batch["items"][0]
        self.assertEqual(item["bank_due_cents"], 500)
        self.assertEqual(item["instruction"]["amount_cents"], 500)
        self.assertEqual(item["instruction"]["status"], "PENDING")
        self.assertTrue(item["instruction"]["serial"].startswith("PAY-"))
        # 在途期间份额 HELD、不可再用
        pp = self.fx.get("/finance/prepayments/bills/B1")[1]
        self.assertEqual((pp["available_cents"], pp["in_flight_cents"],
                          pp["deducted_cents"]), (0, 300, 0))
        self.assertEqual(item["deduction_sources"][0]["status"], "HELD")
        # 银行请求 JSON 可取回
        status, req = self.fx.get("/finance/batches/BAT-1/bank-request")
        self.assertEqual(status, 200)
        self.assertEqual(req["instructions"][0]["serial"],
                         item["instruction"]["serial"])
        self.assertEqual(req["instructions"][0]["amount_cents"], 500)

    def test_10_allocation_order_detail_id_then_prepayment_registration(self) -> None:
        # P1 两笔预付款按登记先后：B1=100、B2=300；明细 1=200、明细 2=350
        self._register({1: 200, 2: 350}, [("B1", 1, 100), ("B2", 1, 300)])
        # 入参故意乱序，服务仍按明细 ID 升序抵扣
        status, batch = self.fx.post(
            "/finance/batches", {"batch_no": "BAT-1", "detail_ids": [2, 1]})
        self.assertEqual(status, 201, batch)
        i1, i2 = batch["items"]  # seq 按 detail_id 升序
        self.assertEqual([i1["payable"]["detail_id"],
                          i2["payable"]["detail_id"]], [1, 2])
        # 明细1：B1 取 100 + B2 取 100，银行欠 0，当场结清
        self.assertEqual(
            [(s["bill_no"], s["amount_cents"]) for s in i1["deduction_sources"]],
            [("B1", 100), ("B2", 100)])
        self.assertEqual(i1["bank_due_cents"], 0)
        # 明细2：B2 仅剩 200 全取，银行欠 150
        self.assertEqual(
            [(s["bill_no"], s["amount_cents"]) for s in i2["deduction_sources"]],
            [("B2", 200)])
        self.assertEqual(i2["bank_due_cents"], 150)
        self.assertEqual(len(batch["instructions"]), 1)

    def test_11_prepayments_are_partitioned_by_payee(self) -> None:
        # P1 的预付款不能拿去抵扣 P2 的应付
        self._register({4: 100}, [("B1", 1, 1000)])
        status, batch = self.fx.post(
            "/finance/batches", {"batch_no": "BAT-1", "detail_ids": [4]})
        self.assertEqual(status, 201)
        item = batch["items"][0]
        self.assertEqual(item["deduction_sources"], [])
        self.assertEqual(item["bank_due_cents"], 100)
        pp = self.fx.get("/finance/prepayments/bills/B1")[1]
        self.assertEqual(pp["available_cents"], 1000)  # 一分未动

    def test_12_in_flight_share_cannot_be_reused_by_another_batch(self) -> None:
        self._register({1: 500, 2: 500}, [("B1", 1, 500)])
        status, _ = self.fx.post(
            "/finance/batches", {"batch_no": "BAT-1", "detail_ids": [1]})
        self.assertEqual(status, 201)  # B1 的 500 全部 HELD
        # 第二批：明细 2 同属 P1，但预付款可用为 0，只能全额走银行
        status, batch = self.fx.post(
            "/finance/batches", {"batch_no": "BAT-2", "detail_ids": [2]})
        self.assertEqual(status, 201)
        item = batch["items"][0]
        self.assertEqual(item["deduction_sources"], [])
        self.assertEqual(item["bank_due_cents"], 500)

    # ------------------------------------------------ 5. 批次校验与幂等

    def test_13_batch_rejects_unregistered_or_busy_details_as_a_whole(self) -> None:
        self._register({1: 100}, [("B1", 1, 100)])
        # 明细 2 未登记应付
        status, body = self.fx.post(
            "/finance/batches", {"batch_no": "BAT-1", "detail_ids": [1, 2]})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "batch_rejected")
        self.assertEqual(body["error"]["details"][0]["reason"],
                         "payable_not_registered")
        # 整批失败：批次不存在、预付款一分未占用
        status, _ = self.fx.get("/finance/batches/BAT-1")
        self.assertEqual(status, 404)
        pp = self.fx.get("/finance/prepayments/bills/B1")[1]
        self.assertEqual(pp["available_cents"], 100)

        # 明细 1 入批在途后，再把它放进新批次 -> 冲突
        self.fx.post(
            "/finance/batches", {"batch_no": "BAT-2", "detail_ids": [1]})
        status, body = self.fx.post(
            "/finance/batches", {"batch_no": "BAT-3", "detail_ids": [1]})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["details"][0]["reason"], "not_open")

    def test_14_batch_idempotent_rereturn_and_input_conflict(self) -> None:
        self._register({1: 100, 2: 200}, [])
        status, first = self.fx.post(
            "/finance/batches",
            {"batch_no": "BAT-1", "detail_ids": [2, 1]})
        self.assertEqual(status, 201)
        # 同批次号同组明细（顺序不同但集合相同）-> 原批次
        status, again = self.fx.post(
            "/finance/batches",
            {"batch_no": "BAT-1", "detail_ids": [1, 2]})
        self.assertEqual(status, 200)
        self.assertFalse(again["created"])
        self.assertEqual(again["created_at"], first["created_at"])
        self.assertEqual(
            [i["serial"] for i in again["instructions"]],
            [i["serial"] for i in first["instructions"]])
        # 同批次号另一组明细 -> 冲突
        status, body = self.fx.post(
            "/finance/batches", {"batch_no": "BAT-1", "detail_ids": [1]})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "batch_input_conflict")

    def test_15_duplicate_detail_ids_and_empty_batch_are_400(self) -> None:
        status, body = self.fx.post(
            "/finance/batches", {"batch_no": "B", "detail_ids": [1, 1]})
        self.assertEqual(status, 400)
        status, body = self.fx.post(
            "/finance/batches", {"batch_no": "B", "detail_ids": []})
        self.assertEqual(status, 400)

    # ------------------------------------------------ 6. 银行回传

    def _serial_of(self, batch_no: str, detail_id: int) -> str:
        batch = self.fx.get(f"/finance/batches/{batch_no}")[1]
        item = next(i for i in batch["items"]
                    if i["payable"]["detail_id"] == detail_id)
        return item["instruction"]["serial"]

    def test_16_success_deducts_held_and_settles(self) -> None:
        self._register({1: 800}, [("B1", 1, 300)])
        self.fx.post(
            "/finance/batches", {"batch_no": "BAT-1", "detail_ids": [1]})
        serial = self._serial_of("BAT-1", 1)
        status, body = self.fx.post(
            "/finance/bank/callbacks", {"serial": serial, "result": "SUCCESS"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["results"][0]["effect"], "applied")
        pay = self.fx.get("/finance/payables")[1][0]
        self.assertEqual(pay["status"], "SETTLED")
        pp = self.fx.get("/finance/prepayments/bills/B1")[1]
        self.assertEqual((pp["available_cents"], pp["in_flight_cents"],
                          pp["deducted_cents"]), (0, 0, 300))
        batch = self.fx.get("/finance/batches/BAT-1")[1]
        self.assertEqual(batch["status"], "SETTLED")
        self.assertEqual(batch["instructions"][0]["status"], "SUCCESS")

    def test_17_rejection_releases_hold_and_detail_can_rebatch(self) -> None:
        self._register({1: 800}, [("B1", 1, 300)])
        self.fx.post(
            "/finance/batches", {"batch_no": "BAT-1", "detail_ids": [1]})
        serial = self._serial_of("BAT-1", 1)
        status, _ = self.fx.post(
            "/finance/bank/callbacks",
            {"serial": serial, "result": "REJECTED"})
        self.assertEqual(status, 200)
        # 占用释放、应付回到 OPEN
        pp = self.fx.get("/finance/prepayments/bills/B1")[1]
        self.assertEqual((pp["available_cents"], pp["in_flight_cents"],
                          pp["deducted_cents"]), (300, 0, 0))
        pay = self.fx.get("/finance/payables")[1][0]
        self.assertEqual(pay["status"], "OPEN")
        # 原明细可以进入新批次，且这次重新用上释放的预付款
        status, batch = self.fx.post(
            "/finance/batches", {"batch_no": "BAT-2", "detail_ids": [1]})
        self.assertEqual(status, 201)
        self.assertEqual(batch["items"][0]["deduction_sources"][0]
                         ["status"], "HELD")
        new_serial = batch["items"][0]["instruction"]["serial"]
        self.assertNotEqual(new_serial, serial)  # 新指令新流水
        # 旧流水回传不能改变新批次中的应付
        status, body = self.fx.post(
            "/finance/bank/callbacks",
            {"serial": serial, "result": "REJECTED"})
        self.assertEqual(body["results"][0]["effect"], "duplicate_ignored")
        instr = self.fx.get("/finance/batches/BAT-2")[1]["instructions"][0]
        self.assertEqual(instr["status"], "PENDING")  # 新指令未受影响

    def test_18_duplicate_opposite_unknown_and_batch_callback_rules(self) -> None:
        self._register({1: 500, 2: 500}, [("B1", 1, 200), ("B2", 1, 200)])
        self.fx.post(
            "/finance/batches", {"batch_no": "BAT-1", "detail_ids": [1, 2]})
        s1 = self._serial_of("BAT-1", 1)
        s2 = self._serial_of("BAT-1", 2)

        # 未知流水：整次拒绝、零副作用（同批里即使有合法项也不入账）
        status, body = self.fx.post(
            "/finance/bank/callbacks", {"results": [
                {"serial": "PAY-0000000000", "result": "SUCCESS"},
                {"serial": s1, "result": "SUCCESS"}]})
        self.assertEqual(status, 404)
        self.assertEqual(
            self.fx.get("/finance/batches/BAT-1")[1]["instructions"][0]
            ["status"], "PENDING")

        # 批量乱序回传：先 s2 成功，再 s1 成功
        status, body = self.fx.post(
            "/finance/bank/callbacks", {"results": [
                {"serial": s2, "result": "SUCCESS"}]})
        self.assertEqual(status, 200)
        status, body = self.fx.post(
            "/finance/bank/callbacks", {"serial": s1, "result": "SUCCESS"})
        self.assertEqual(status, 200)

        # 相同结果重复送达：不再入账
        status, body = self.fx.post(
            "/finance/bank/callbacks", {"serial": s1, "result": "SUCCESS"})
        self.assertEqual(body["results"][0]["effect"], "duplicate_ignored")
        # 相反结果：拒绝
        status, body = self.fx.post(
            "/finance/bank/callbacks", {"serial": s2, "result": "REJECTED"})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"],
                         "instruction_result_conflict")
        # 非法 result 取值：400
        status, body = self.fx.post(
            "/finance/bank/callbacks", {"serial": s1, "result": "MAYBE"})
        self.assertEqual(status, 400)
        # 全部成功后批次结清
        self.assertEqual(
            self.fx.get("/finance/batches/BAT-1")[1]["status"], "SETTLED")

    # ------------------------------------------------ 7. 查询与删除保护

    def test_19_prepayment_balances_and_batch_sources_query(self) -> None:
        self._register({1: 400, 2: 400}, [("B1", 1, 500), ("B2", 1, 500)])
        self.fx.post(
            "/finance/batches", {"batch_no": "BAT-1", "detail_ids": [1, 2]})
        # 两笔应付都被预付款完全覆盖 -> 抵扣当场落 DEDUCTED、无在途无银行指令：
        # 明细1：B1 取 400；明细2：B1 剩 100 + B2 取 300
        b1 = self.fx.get("/finance/prepayments/bills/B1")[1]
        b2 = self.fx.get("/finance/prepayments/bills/B2")[1]
        self.assertEqual((b1["available_cents"], b1["in_flight_cents"],
                          b1["deducted_cents"]), (0, 0, 500))
        self.assertEqual((b2["available_cents"], b2["in_flight_cents"],
                          b2["deducted_cents"]), (200, 0, 300))
        batch = self.fx.get("/finance/batches/BAT-1")[1]
        sources = {it["payable"]["detail_id"]:
                   [(s["bill_no"], s["amount_cents"], s["status"])
                    for s in it["deduction_sources"]]
                   for it in batch["items"]}
        self.assertEqual(sources[1], [("B1", 400, "DEDUCTED")])
        self.assertEqual(sources[2], [("B1", 100, "DEDUCTED"),
                                      ("B2", 300, "DEDUCTED")])
        # 列表接口与单号查询一致
        listing = {p["bill_no"]: p for p in
                   self.fx.get("/finance/prepayments")[1]}
        self.assertEqual(listing["B1"]["deducted_cents"], 500)

    def test_20_registered_detail_and_partner_cannot_be_deleted(self) -> None:
        self._register({1: 100}, [("B1", 1, 100)])
        status, body = self.fx.delete("/details/1")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "detail_in_use")
        status, body = self.fx.delete("/partners/1")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "partner_in_use")
        # 未被财务引用的合作方 2：先把引用它的明细 4 改挂到本店 P1（避免孤儿），
        # 之后可正常删除
        status, _ = self.fx.patch("/details/4", {"partner_no": "P1"})
        self.assertEqual(status, 200)
        status, _ = self.fx.delete("/partners/2")
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
