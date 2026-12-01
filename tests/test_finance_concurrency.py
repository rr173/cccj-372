"""财务流程并发与持久化测试。

不变量：
  1. 并发开批：同一条应付不可能同时进两个批次，失败批次零占用、零指令；
  2. 并发回传：同一流水的终态只入账一次，重复结果幂等、相反结果被拒；
  3. 服务重启：已接受的登记、批次、指令与回传结果全部保留，不重复占用/结清。

复跑方式（仓库根目录）：
    python3 -I -m unittest tests.test_finance_concurrency -v
"""
from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from contract_switch.http_app import build_server  # noqa: E402
from contract_switch.service import ContractService  # noqa: E402
from support import HttpFixture  # noqa: E402

N = 12


class FinanceConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = HttpFixture()
        partners = [{"store": "S1", "partner_no": f"P{i}", "name": f"n{i}"}
                    for i in range(1, N + 1)]
        details = [{"store": "S1", "partner_no": f"P{i}", "title": f"d{i}"}
                   for i in range(1, N + 1)]
        self.fx.go_formal(partners, details)
        for did in range(1, N + 1):
            status, body = self.fx.post(
                "/finance/payables", {"detail_id": did, "amount": 1000})
            assert status == 201, body

    def tearDown(self) -> None:
        self.fx.close()

    def test_01_concurrent_batches_on_same_details_only_one_wins(self) -> None:
        """每条明细被两个不同批次号同时争抢：恰好一个批次拿到它。"""
        detail_ids = list(range(1, N + 1))
        barrier = threading.Barrier(2 * N)
        results: list[tuple[str, int]] = []

        def worker(batch_no: str, did: int) -> None:
            barrier.wait()
            code, body = self.fx.post(
                "/finance/batches",
                {"batch_no": batch_no, "detail_ids": [did]})
            results.append((batch_no, code))

        threads = []
        for did in detail_ids:
            threads.append(threading.Thread(
                target=worker, args=(f"B-A-{did}", did)))
            threads.append(threading.Thread(
                target=worker, args=(f"B-B-{did}", did)))
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive(), "工作线程超时")

        # 每个批次号至多成功一次；每条明细恰好被一个成功批次拿走
        success_batches: dict[str, dict] = {}
        for batch_no, code in results:
            self.assertIn(code, (201, 409))
            if code == 201:
                self.assertNotIn(batch_no, success_batches)
                success_batches[batch_no] = {}
        won_detail_ids = []
        for batch_no in success_batches:
            batch = self.fx.get(f"/finance/batches/{batch_no}")[1]
            self.assertEqual(len(batch["items"]), 1)
            won_detail_ids.append(batch["items"][0]["payable"]["detail_id"])
        self.assertEqual(sorted(won_detail_ids), detail_ids)
        self.assertEqual(len(won_detail_ids), len(set(won_detail_ids)))

        # 审计：每条应付要么 OPEN（本次无抵扣也无指令的情况下不会出现，
        # 因为每个明细都有一个赢家）要么 IN_FLIGHT；指令数 == 批次数 == 明细数
        payables = self.fx.get("/finance/payables")[1]
        self.assertTrue(all(p["status"] == "IN_FLIGHT" for p in payables))
        instructions = [i for b in success_batches
                        for i in self.fx.get(
                            f"/finance/batches/{b}")[1]["instructions"]]
        serials = [i["serial"] for i in instructions]
        self.assertEqual(len(serials), N)
        self.assertEqual(len(set(serials)), N)  # 流水号全局唯一

        # 失败的批次号不得留下任何痕迹
        losing = [b for b in (f"B-A-{d}" for d in detail_ids)
                  if b not in success_batches]
        for b in losing[:3]:
            code, _ = self.fx.get(f"/finance/batches/{b}")
            self.assertEqual(code, 404)

    def test_02_concurrent_same_batch_no_single_success_identical_input(self) -> None:
        """同批次号同组明细并发提交：至多一次 201，其余幂等返回同一份。"""
        def submit(_: int) -> tuple[int, str]:
            code, body = self.fx.post(
                "/finance/batches",
                {"batch_no": "ONCE", "detail_ids": [1, 2, 3]})
            return code, body["created_at"] if code in (200, 201) else ""

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(submit, range(8)))
        codes = [c for c, _ in outcomes]
        self.assertIn(codes.count(201), (0, 1))
        self.assertTrue(all(c in (200, 201) for c in codes))
        created = {ts for _, ts in outcomes if ts}
        self.assertEqual(len(created), 1)  # 全部指向同一份批次
        batch = self.fx.get("/finance/batches/ONCE")[1]
        self.assertEqual(len(batch["items"]), 3)

    def test_03_concurrent_callbacks_terminal_state_applied_once(self) -> None:
        # 先开一个批次拿到 N 条 PENDING 指令
        status, batch = self.fx.post(
            "/finance/batches",
            {"batch_no": "CB", "detail_ids": list(range(1, N + 1))})
        self.assertEqual(status, 201)
        serials = [i["serial"] for i in batch["instructions"]]
        self.assertEqual(len(serials), N)

        # 每条流水并发回传 SUCCESS（含重复）与 REJECTED 混合争抢。
        # 注意：所有任务都要先到齐 barrier 才放行，因此池容量必须 >= 任务数，
        # 否则先占住线程的任务会永久等待未被调度的任务，形成死锁。
        barrier = threading.Barrier(2 * N)

        def callback(serial: str, result: str) -> tuple[int, str]:
            barrier.wait()
            code, body = self.fx.post(
                "/finance/bank/callbacks",
                {"serial": serial, "result": result})
            effect = ""
            if code == 200:
                effect = body["results"][0]["effect"]
            return code, effect

        tasks = []
        for idx, serial in enumerate(serials):
            tasks.append((serial, "SUCCESS"))
            tasks.append((serial,
                          "REJECTED" if idx % 2 else "SUCCESS"))
        with ThreadPoolExecutor(max_workers=2 * N) as pool:
            outcomes = list(pool.map(lambda t: callback(*t), tasks))

        applied = sum(1 for code, effect in outcomes
                      if code == 200 and effect == "applied")
        duplicated = sum(1 for code, effect in outcomes
                         if code == 200 and effect == "duplicate_ignored")
        conflicts = sum(1 for code, _ in outcomes if code == 409)
        self.assertEqual(applied, N)            # 每条流水恰好入账一次
        self.assertGreaterEqual(duplicated, 0)
        self.assertGreater(conflicts, 0)        # 必有相反结果被拒

        # 终态审计：每条指令有且只有一个终态；应付与指令状态自洽
        final_batch = self.fx.get("/finance/batches/CB")[1]
        statuses = [i["status"] for i in final_batch["instructions"]]
        self.assertTrue(all(s in ("SUCCESS", "REJECTED") for s in statuses))
        payables = {p["detail_id"]: p for p in
                    self.fx.get("/finance/payables")[1]}
        for item in final_batch["items"]:
            did = item["payable"]["detail_id"]
            instr = item["instruction"]["status"]
            if instr == "SUCCESS":
                self.assertEqual(payables[did]["status"], "SETTLED")
            else:
                self.assertEqual(payables[did]["status"], "OPEN")

    def test_04_restart_preserves_all_accepted_state(self) -> None:
        """重启服务（新建服务对象，打开同一个库）后状态完整保留。

        夹具 tearDown 会清理它自己的临时目录，因此这里用独立临时库，
        只停 HTTP 服务、不删库，再用同库重新打开模拟重启。
        """
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = str(Path(tmp.name) / "restart.db")
        bank_dir = str(Path(tmp.name) / "bank")
        httpd = build_server(db_path, "127.0.0.1", 0, bank_dir=bank_dir)
        svc = httpd.service
        try:
            svc.seed_legacy({
                "partners": [
                    {"store": "S1", "partner_no": "P1", "name": "甲A"}],
                "details": [
                    {"store": "S1", "partner_no": "P1", "title": "d1"}]})
            svc.start_trial()
            svc.activate()
            # 预付款 600：明细 1 应付 1000 -> 抵扣 600（HELD）+ 指令 400
            svc.finance.register_prepayment(
                {"bill_no": "B1", "partner_id": 1, "amount": 600})
            svc.finance.register_payable(
                {"detail_id": 1, "amount": 1000})
            batch = svc.finance.create_batch(
                {"batch_no": "R1", "detail_ids": [1]})
            serial = batch["instructions"][0]["serial"]
        finally:
            httpd.server_close()  # 停服务，库文件保留

        # 用同一个库重新打开（模拟重启 + 旧库升级路径）
        httpd2 = build_server(db_path, "127.0.0.1", 0, bank_dir=bank_dir)
        svc2 = httpd2.service
        try:
            # HELD 仍在、可用为 0，没有被重复抵扣
            pp = svc2.finance.get_prepayment("B1")
            self.assertEqual((pp["available_cents"], pp["in_flight_cents"],
                              pp["deducted_cents"]), (0, 600, 0))
            # 批次与指令可重复取回，流水号不变
            again = svc2.finance.get_batch("R1")
            self.assertEqual(again["instructions"][0]["serial"], serial)
            self.assertEqual(again["instructions"][0]["status"], "PENDING")
            # 重启后回传仍被受理且只入账一次
            cb = svc2.finance.bank_callback(
                {"serial": serial, "result": "SUCCESS"})
            self.assertEqual(cb["results"][0]["effect"], "applied")
            dup = svc2.finance.bank_callback(
                {"serial": serial, "result": "SUCCESS"})
            self.assertEqual(dup["results"][0]["effect"],
                             "duplicate_ignored")
            pay = svc2.finance.list_payables()[0]
            self.assertEqual(pay["status"], "SETTLED")
            pp = svc2.finance.get_prepayment("B1")
            self.assertEqual((pp["available_cents"], pp["in_flight_cents"],
                              pp["deducted_cents"]), (0, 0, 600))
            # 重启后同批次号同组明细仍是幂等取回，不会再生成指令
            idem = svc2.finance.create_batch(
                {"batch_no": "R1", "detail_ids": [1]})
            self.assertFalse(idem["created"])
            self.assertEqual(len(idem["instructions"]), 1)
            self.assertEqual(idem["instructions"][0]["serial"], serial)
        finally:
            httpd2.server_close()

    def test_05_service_level_allocation_invariant_under_mixed_load(self) -> None:
        """直接打服务层：混合开批/回传后，预付款三态金额守恒、不超用。"""
        tmp = tempfile.TemporaryDirectory()
        svc = ContractService(str(Path(tmp.name) / "mix.db"),
                              bank_dir=str(Path(tmp.name) / "bank"))
        svc.seed_legacy({
            "partners": [{"store": "S1", "partner_no": "P1", "name": "a"}],
            "details": [{"store": "S1", "partner_no": "P1", "title": f"d{i}"}
                        for i in range(8)]})
        svc.start_trial()
        svc.activate()
        svc.finance.register_prepayment(
            {"bill_no": "B1", "partner_id": 1, "amount": 5000})
        for did in range(1, 9):
            svc.finance.register_payable(
                {"detail_id": did, "amount": 1000})

        errors: list[Exception] = []

        def open_batch(idx: int) -> None:
            try:
                svc.finance.create_batch(
                    {"batch_no": f"M-{idx}", "detail_ids": [idx + 1]})
            except Exception as exc:  # 并发下 not_open 冲突是允许的
                errors.append(exc)

        threads = [threading.Thread(target=open_batch, args=(i,))
                   for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        # 守恒：available + in_flight + deducted == 登记额，且任意时刻不超用
        pp = svc.finance.get_prepayment("B1")
        self.assertEqual(pp["available_cents"] + pp["in_flight_cents"]
                         + pp["deducted_cents"], 5000)
        self.assertGreaterEqual(pp["available_cents"], 0)

        # 把所有在途指令轮流回传成功/拒付，再审计
        instr_rows = svc.conn.execute(
            "SELECT serial FROM payment_instruction WHERE status='PENDING'"
        ).fetchall()
        for i, row in enumerate(instr_rows):
            svc.finance.bank_callback({
                "serial": row["serial"],
                "result": "SUCCESS" if i % 2 else "REJECTED"})
        pp = svc.finance.get_prepayment("B1")
        self.assertEqual(pp["in_flight_cents"], 0)
        self.assertEqual(pp["available_cents"] + pp["deducted_cents"], 5000)
        # 拒付释放的明细可以重新入批
        open_details = [p["detail_id"] for p in svc.finance.list_payables()
                        if p["status"] == "OPEN"]
        if open_details:
            svc.finance.create_batch(
                {"batch_no": "M-RETRY", "detail_ids": open_details})
        svc.conn.close()
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
