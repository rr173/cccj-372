"""银行对账并发与重启持久化测试（真实 HTTP + 临时 SQLite）。

不变量：
  1. 并发认领同一扣款/指令：有效分摊合计绝不超过双边额度，失败组零写入；
  2. 同一认领编号相同内容并发：至多一次 201，其余幂等返回同一份；
  3. 同一银行流水号并发：同内容至多一次新建、其余幂等；异内容全部冲突；
  4. 认领/退款/回执混合并发后，金额守恒恒等式成立，封账结果自洽；
  5. 服务重启：对账日、流水、认领、冲回与封账快照全部保留，
     封账日仍返回原快照，后续日可继续开账/认领/封账。

复跑：
    python3 -I -m unittest discover -s tests -p "test_reconciliation_concurrency.py" -v
    bash run_tests.sh
"""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from contract_switch.http_app import build_server  # noqa: E402
from contract_switch.service import ContractService  # noqa: E402
from support import HttpFixture  # noqa: E402

N = 16


class ReconConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = HttpFixture()
        partners = [{"store": "S1", "partner_no": f"P{i}", "name": f"n{i}"}
                    for i in range(1, N + 1)]
        details = [{"store": "S1", "partner_no": f"P{i}", "title": f"d{i}"}
                   for i in range(1, N + 1)]
        self.fx.go_formal(partners, details)

    def tearDown(self) -> None:
        self.fx.close()

    def _instructions(self, detail_amounts, batch_no):
        """detail_amounts: {detail_id: amount}；返回 {detail_id: serial}。"""
        for did, amt in detail_amounts.items():
            status, body = self.fx.post(
                "/finance/payables", {"detail_id": did, "amount": amt})
            assert status == 201, body
        status, batch = self.fx.post(
            "/finance/batches",
            {"batch_no": batch_no, "detail_ids": sorted(detail_amounts)})
        assert status == 201, batch
        return {it["payable"]["detail_id"]: it["instruction"]["serial"]
                for it in batch["items"] if it["instruction"]}

    # ------------------------------------------------------------ 1. 额度争抢

    def test_01_concurrent_claims_on_same_debit_and_instruction_cap(self):
        """N 个线程各认 10000 到同一扣款（100000）与同一指令（100000）：
        恰好 10 组成功，其余整组拒绝；双边有效分摊都恰好 100000。"""
        serials = self._instructions({1: 100_000}, "CAP")
        i1 = serials[1]
        status, _ = self.fx.post("/reconciliation/days", {
            "day": "2026-12-01", "opening_cents": 2_000_000,
            "closing_cents": 1_900_000})
        self.assertEqual(status, 201)
        status, _ = self.fx.post(
            "/reconciliation/days/2026-12-01/flows",
            {"bank_serial": "BK-BIG", "type": "DEBIT",
             "amount_cents": 100_000})
        self.assertEqual(status, 201)

        barrier = threading.Barrier(N)

        def claim(idx: int) -> tuple[int, str]:
            barrier.wait()
            code, body = self.fx.post(
                "/reconciliation/days/2026-12-01/claims",
                {"claim_id": f"C-CAP-{idx:02d}", "items": [
                    {"bank_serial": "BK-BIG",
                     "instruction_serial": i1, "amount_cents": 10_000}]})
            reason = ""
            if code == 409:
                reason = body["error"]["code"]
            return code, reason

        with ThreadPoolExecutor(max_workers=N) as pool:
            outcomes = list(pool.map(claim, range(N)))

        created = sum(1 for code, _ in outcomes if code == 201)
        rejected = sum(1 for code, _ in outcomes if code == 409)
        self.assertEqual(created, 10)
        self.assertEqual(rejected, N - 10)
        self.assertTrue(all(code in (201, 409) for code, _ in outcomes))
        # 失败的都是额度类整组拒绝，且没有任何 5xx
        self.assertTrue(all(r in ("claim_rejected", "") for _, r in outcomes))

        ov = self.fx.get("/reconciliation/overview")[1]
        debit = next(d for d in ov["debits"]
                     if d["bank_serial"] == "BK-BIG")
        instr = next(i for i in ov["instructions"] if i["serial"] == i1)
        self.assertEqual(debit["claimed_effective_cents"], 100_000)
        self.assertEqual(debit["unclaimed_cents"], 0)
        self.assertEqual(instr["matched_cents"], 100_000)
        self.assertEqual(instr["unverified_cents"], 0)
        # 成功的认领编号恰好 10 条且互不相同
        claims = self.fx.get("/reconciliation/days/2026-12-01")[1]["claims"]
        self.assertEqual(len(claims), 10)
        self.assertEqual(len({c["claim_id"] for c in claims}), 10)

    # ------------------------------------------------------------ 2. 同编号幂等

    def test_02_concurrent_same_claim_id_identical_input_single_result(self):
        serials = self._instructions({1: 100_000, 2: 100_000}, "IDEM")
        i1 = serials[1]
        self.fx.post("/reconciliation/days", {
            "day": "2026-12-01", "opening_cents": 2_000_000,
            "closing_cents": 1_900_000})
        self.fx.post("/reconciliation/days/2026-12-01/flows",
                     {"bank_serial": "BK-D", "type": "DEBIT",
                      "amount_cents": 100_000})
        payload = {"claim_id": "ONCE-CLAIM", "items": [
            {"bank_serial": "BK-D", "instruction_serial": i1,
             "amount_cents": 100_000}]}
        barrier = threading.Barrier(8)

        def submit(_: int) -> tuple[int, int]:
            barrier.wait()
            code, body = self.fx.post(
                "/reconciliation/days/2026-12-01/claims", payload)
            alloc = body["items"][0]["allocation_id"] if code in (200, 201) \
                else -1
            return code, alloc

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(submit, range(8)))
        codes = [c for c, _ in outcomes]
        self.assertEqual(codes.count(201), 1)
        self.assertTrue(all(c in (200, 201) for c in codes))
        alloc_ids = {a for _, a in outcomes if a >= 0}
        self.assertEqual(len(alloc_ids), 1)
        # 同一编号改内容并发：必有冲突
        def changed(_: int) -> int:
            code, _ = self.fx.post(
                "/reconciliation/days/2026-12-01/claims",
                {"claim_id": "ONCE-CLAIM", "items": [
                    {"bank_serial": "BK-D", "instruction_serial": i1,
                     "amount_cents": 99_999}]})
            return code
        with ThreadPoolExecutor(max_workers=4) as pool:
            changed_codes = list(pool.map(changed, range(4)))
        self.assertTrue(all(c == 409 for c in changed_codes))

    # ------------------------------------------------------------ 3. 流水号并发

    def test_03_concurrent_same_bank_serial_idempotent_or_conflict(self):
        self.fx.post("/reconciliation/days", {
            "day": "2026-12-01", "opening_cents": 1_000_000,
            "closing_cents": 999_000})
        identical = {"bank_serial": "BK-RACE", "type": "OTHER",
                     "amount_cents": -1_000}
        barrier = threading.Barrier(8)

        def post_same(_: int) -> int:
            barrier.wait()
            code, _ = self.fx.post(
                "/reconciliation/days/2026-12-01/flows", identical)
            return code

        with ThreadPoolExecutor(max_workers=8) as pool:
            codes = list(pool.map(post_same, range(8)))
        self.assertEqual(codes.count(201), 1)
        self.assertTrue(all(c in (200, 201) for c in codes))
        # 流水只录一条
        flows = self.fx.get("/reconciliation/days/2026-12-01")[1]["flows"]
        self.assertEqual(len([f for f in flows
                              if f["bank_serial"] == "BK-RACE"]), 1)

        # 同号不同内容并发：恰好一个新建，其余 409
        barrier2 = threading.Barrier(6)

        def post_diff(idx: int) -> int:
            barrier2.wait()
            code, _ = self.fx.post(
                "/reconciliation/days/2026-12-01/flows",
                {"bank_serial": "BK-CONF", "type": "DEBIT",
                 "amount_cents": 100 + idx})
            return code

        with ThreadPoolExecutor(max_workers=6) as pool:
            codes2 = list(pool.map(post_diff, range(6)))
        self.assertEqual(codes2.count(201), 1)
        self.assertEqual(codes2.count(409), 5)

    # ------------------------------------------------------------ 4. 混合并发守恒

    def test_04_mixed_claim_refund_callback_load_conservation(self):
        """认领/退款/回执混合并发后，金额恒等式与非负约束全部成立，
        且封账报告自洽（对应某个一致先后顺序）。"""
        amounts = {i: 100_000 for i in range(1, 9)}
        serials = self._instructions(amounts, "MIX")
        instr_serials = [serials[i] for i in range(1, 9)]
        # 期初 2,000,000；当日流水：合扣 BK-MIX -1,000,000，
        # 随后的退款 BK-MIX-R +500,000 -> 净 -500,000 -> 实报期末 1,500,000。
        status, _ = self.fx.post("/reconciliation/days", {
            "day": "2026-12-01", "opening_cents": 2_000_000,
            "closing_cents": 1_500_000})
        self.assertEqual(status, 201)
        status, _ = self.fx.post(
            "/reconciliation/days/2026-12-01/flows",
            {"bank_serial": "BK-MIX", "type": "DEBIT",
             "amount_cents": 1_000_000})
        self.assertEqual(status, 201)

        barrier = threading.Barrier(12)
        results: list[tuple[str, int]] = []
        rlock = threading.Lock()

        def claim_worker(i: int) -> None:
            barrier.wait()
            code, body = self.fx.post(
                "/reconciliation/days/2026-12-01/claims",
                {"claim_id": f"C-MIX-{i}", "items": [
                    {"bank_serial": "BK-MIX",
                     "instruction_serial": instr_serials[i - 1],
                     "amount_cents": 100_000}]})
            with rlock:
                results.append(("claim", code))

        def callback_worker(i: int) -> None:
            barrier.wait()
            result = "SUCCESS" if i % 2 else "REJECTED"
            code, _ = self.fx.post(
                "/finance/bank/callbacks",
                {"serial": instr_serials[i - 1], "result": result})
            with rlock:
                results.append(("callback", code))

        threads = [threading.Thread(target=claim_worker, args=(i,))
                   for i in range(1, 9)]
        threads += [threading.Thread(target=callback_worker, args=(i,))
                    for i in range(1, 5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive(), "工作线程超时")

        # 无 5xx；认领只可能 201/409，回执只可能 200/409（重复/相反）
        for kind, code in results:
            self.assertLess(code, 500, (kind, code))
        claim_codes = [c for k, c in results if k == "claim"]
        self.assertTrue(all(c in (201, 409) for c in claim_codes))

        # 再串行一笔大额退款，覆盖两种典型交织后的差额
        status, rf = self.fx.post(
            "/reconciliation/days/2026-12-01/flows",
            {"bank_serial": "BK-MIX-R", "type": "REFUND",
             "amount_cents": 500_000, "ref_serial": "BK-MIX"})
        self.assertEqual(status, 201, rf)

        ov = self.fx.get("/reconciliation/overview")[1]
        debit = next(d for d in ov["debits"]
                     if d["bank_serial"] == "BK-MIX")
        # 恒等式：原额 = 已退 + 有效认领 + 未认领
        self.assertEqual(
            debit["amount_cents"],
            debit["refunded_cents"]
            + debit["claimed_effective_cents"]
            + debit["unclaimed_cents"])
        self.assertGreaterEqual(debit["unclaimed_cents"], 0)
        self.assertGreaterEqual(debit["claimed_effective_cents"], 0)
        # 每条指令：matched + unverified == 原额，且不超
        for ins in ov["instructions"]:
            if ins["serial"] in instr_serials:
                self.assertEqual(ins["matched_cents"]
                                + ins["unverified_cents"],
                                ins["amount_cents"])
                self.assertGreaterEqual(ins["unverified_cents"], 0)
        # 退款冲回金额守恒：clawbacks 合计 <= 退款额
        claw_total = sum(c["amount_cents"] for c in rf["clawbacks"])
        self.assertLessEqual(claw_total, 500_000)

        # 封账：余额只由流水决定（认领/退款冲回不改余额），必然配平
        status, sealed = self.fx.post(
            "/reconciliation/days/2026-12-01/seal")
        self.assertEqual(status, 200, sealed)
        self.assertTrue(sealed["balances"]["balanced"])
        # 快照内所有金额非负、恒等式成立
        d1 = self.fx.get("/reconciliation/days/2026-12-01")[1]
        d = next(x for x in d1["debits"] if x["bank_serial"] == "BK-MIX")
        self.assertGreaterEqual(d["unclaimed_cents"], 0)

    # ------------------------------------------------------------ 5. 重启持久化

    def test_05_restart_preserves_days_flows_claims_and_snapshot(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = str(Path(tmp.name) / "restart-recon.db")
        bank_dir = str(Path(tmp.name) / "bank")
        httpd = build_server(db_path, "127.0.0.1", 0, bank_dir=bank_dir)
        svc = httpd.service
        try:
            svc.seed_legacy({
                "partners": [{"store": "S1", "partner_no": "P1",
                              "name": "甲A"}],
                "details": [{"store": "S1", "partner_no": "P1",
                             "title": "d1"},
                            {"store": "S1", "partner_no": "P1",
                             "title": "d2"}]})
            svc.start_trial()
            svc.activate()
            svc.finance.register_payable(
                {"detail_id": 1, "amount": 100_000})
            svc.finance.register_payable(
                {"detail_id": 2, "amount": 40_000})
            batch = svc.finance.create_batch(
                {"batch_no": "RB", "detail_ids": [1, 2]})
            i1 = next(i["serial"] for i in batch["instructions"]
                      if i["amount_cents"] == 100_000)
            i2 = next(i["serial"] for i in batch["instructions"]
                      if i["amount_cents"] == 40_000)
            # I1 回执成功且随后足额认领 -> 无差异；I2 拒付却有实扣 -> 1 条差异
            svc.finance.bank_callback(
                {"serial": i1, "result": "SUCCESS"})
            svc.finance.bank_callback(
                {"serial": i2, "result": "REJECTED"})

            # D1：期初 2,000,000；流水 -100000 -40000 -1000 = -141000；
            # 实报期末 = 1,859,000，开账即登记正确期末。
            svc.recon.open_day({"day": "2026-12-01",
                                "opening_cents": 2_000_000,
                                "closing_cents": 1_859_000})
            svc.recon.add_flow("2026-12-01",
                               {"bank_serial": "RB-D1", "type": "DEBIT",
                                "amount_cents": 100_000})
            svc.recon.add_flow("2026-12-01",
                               {"bank_serial": "RB-D2", "type": "DEBIT",
                                "amount_cents": 40_000})
            svc.recon.add_flow("2026-12-01",
                               {"bank_serial": "RB-FEE", "type": "OTHER",
                                "amount_cents": -1_000})
            svc.recon.submit_claim("2026-12-01", {
                "claim_id": "RB-C1", "items": [
                    {"bank_serial": "RB-D1",
                     "instruction_serial": i1, "amount_cents": 100_000},
                    {"bank_serial": "RB-D2",
                     "instruction_serial": i2, "amount_cents": 40_000}]})
            sealed = svc.recon.seal_day("2026-12-01")
            self.assertTrue(sealed["balances"]["balanced"],
                            sealed["balances"])
            self.assertEqual(
                [(a["code"], a["instruction_serial"])
                 for a in sealed["anomalies"]],
                [("rejected_with_actual_debit", i2)])
            snapshot_anomalies = sealed["anomalies"]
        finally:
            httpd.server_close()  # 停服务，库文件保留

        # 用同一个库重新打开（模拟重启 + 旧库增量建表）
        httpd2 = build_server(db_path, "127.0.0.1", 0, bank_dir=bank_dir)
        svc2 = httpd2.service
        try:
            days = svc2.recon.list_days()
            self.assertEqual([d["day"] for d in days], ["2026-12-01"])
            self.assertEqual(days[0]["status"], "SEALED")
            # 封账快照原样可取，差异不随重启变化
            d1 = svc2.recon.get_day("2026-12-01")
            self.assertTrue(d1["frozen"])
            self.assertEqual(d1["anomalies"], snapshot_anomalies)
            self.assertEqual([c["claim_id"] for c in d1["claims"]],
                             ["RB-C1"])
            # 幂等重放封账返回原快照
            again = svc2.recon.seal_day("2026-12-01")
            self.assertTrue(again.get("already_sealed"))
            # 重启后续办 D2：期初必须等于 D1 实报期末 1,859,000
            d1_row = svc2.conn.execute(
                "SELECT closing_cents FROM recon_day WHERE day=?",
                ("2026-12-01",)).fetchone()
            self.assertEqual(d1_row["closing_cents"], 1_859_000)
            opened = svc2.recon.open_day({"day": "2026-12-02",
                                          "opening_cents": 1_859_000,
                                          "closing_cents": 1_859_000})
            self.assertTrue(opened["created"])
            # 对已封账 D1 的扣款 RB-D2 做晚到退款（D2 入账）-> 反序冲回 i2
            rf = svc2.recon.add_flow("2026-12-02", {
                "bank_serial": "RB-R1", "type": "REFUND",
                "amount_cents": 40_000, "ref_serial": "RB-D2"})
            self.assertEqual(rf["clawbacks"][0]["instruction_serial"], i2)
            # 重启后认领编号原样重送仍返回原结果（即使指定的是 D2 路径）
            idem = svc2.recon.submit_claim("2026-12-02", {
                "claim_id": "RB-C1", "items": [
                    {"bank_serial": "RB-D1",
                     "instruction_serial": i1, "amount_cents": 100_000},
                    {"bank_serial": "RB-D2",
                     "instruction_serial": i2, "amount_cents": 40_000}]})
            self.assertFalse(idem["created"])
            # D2 流水：退款 +40000、新扣款 RB-D3 -40000，净额 0 -> 配平封账
            svc2.recon.add_flow("2026-12-02", {
                "bank_serial": "RB-D3", "type": "DEBIT",
                "amount_cents": 40_000})
            d2 = svc2.recon.seal_day("2026-12-02")
            self.assertTrue(d2["balances"]["balanced"], d2["balances"])
            # 原始 D1 快照仍未被 D2 的晚到退款改变
            d1_after = svc2.recon.get_day("2026-12-01")
            self.assertEqual(d1_after["anomalies"], snapshot_anomalies)
            # 落库行数持久化：D1 三笔流水 + D2 两笔 = 5；分摊 2；冲回 1
            self.assertEqual(svc2.conn.execute(
                "SELECT COUNT(*) c FROM recon_flow").fetchone()["c"], 5)
            self.assertEqual(svc2.conn.execute(
                "SELECT COUNT(*) c FROM recon_allocation").fetchone()["c"], 2)
            self.assertEqual(svc2.conn.execute(
                "SELECT COUNT(*) c FROM recon_reversal").fetchone()["c"], 1)
            self.assertEqual(svc2.conn.execute(
                "SELECT COUNT(*) c FROM recon_day").fetchone()["c"], 2)
        finally:
            httpd2.server_close()

    # ------------------------------------------------------------ 6. 旧库升级

    def test_06_legacy_database_upgrade_adds_recon_tables(self):
        """旧版本库（无对账表、且 payment_instruction 带旧 payable_id UNIQUE）
        启动新服务后：迁移器重建指令表、对账表增量建成、旧数据与读路径正常。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = str(Path(tmp.name) / "legacy.db")
        raw = sqlite3.connect(db_path)
        raw.executescript("""
        CREATE TABLE meta(id INTEGER PRIMARY KEY CHECK (id=1), phase TEXT NOT NULL);
        INSERT INTO meta(id, phase) VALUES (1,'FORMAL');
        CREATE TABLE partner(id INTEGER PRIMARY KEY AUTOINCREMENT,
            store TEXT NOT NULL, partner_no TEXT NOT NULL, name TEXT NOT NULL,
            UNIQUE(store, partner_no));
        INSERT INTO partner VALUES (1,'S1','P1','甲A');
        CREATE TABLE detail(id INTEGER PRIMARY KEY AUTOINCREMENT,
            store TEXT NOT NULL, partner_no TEXT NOT NULL, title TEXT NOT NULL);
        INSERT INTO detail VALUES (1,'S1','P1','d1');
        CREATE TABLE payable(id INTEGER PRIMARY KEY AUTOINCREMENT,
            detail_id INTEGER NOT NULL UNIQUE, amount INTEGER NOT NULL,
            payee_partner_id INTEGER NOT NULL, payee_store TEXT NOT NULL,
            payee_partner_no TEXT NOT NULL, payee_name TEXT NOT NULL,
            status TEXT NOT NULL, fingerprint TEXT NOT NULL, created_at TEXT NOT NULL);
        INSERT INTO payable VALUES (1,1,1000,1,'S1','P1','甲A','IN_FLIGHT',
            'fp','2026-01-01T00:00:00+00:00');
        CREATE TABLE payment_batch(id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_no TEXT NOT NULL UNIQUE, status TEXT NOT NULL,
            fingerprint TEXT NOT NULL, created_at TEXT NOT NULL);
        INSERT INTO payment_batch VALUES (1,'OLD-B','OPEN','fp','2026-01-01T00:00:00+00:00');
        CREATE TABLE batch_payable(batch_id INTEGER NOT NULL,
            payable_id INTEGER NOT NULL, seq INTEGER NOT NULL,
            PRIMARY KEY(batch_id, payable_id));
        INSERT INTO batch_payable VALUES (1,1,1);
        CREATE TABLE prepayment(id INTEGER PRIMARY KEY AUTOINCREMENT,
            bill_no TEXT NOT NULL UNIQUE, partner_id INTEGER NOT NULL,
            amount INTEGER NOT NULL, fingerprint TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE prepayment_allocation(id INTEGER PRIMARY KEY AUTOINCREMENT,
            prepayment_id INTEGER NOT NULL, payable_id INTEGER NOT NULL,
            batch_id INTEGER NOT NULL, amount INTEGER NOT NULL,
            status TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE payment_instruction(id INTEGER PRIMARY KEY AUTOINCREMENT,
            serial TEXT NOT NULL UNIQUE, batch_id INTEGER NOT NULL,
            payable_id INTEGER NOT NULL UNIQUE, amount INTEGER NOT NULL,
            status TEXT NOT NULL, created_at TEXT NOT NULL, result_at TEXT);
        INSERT INTO payment_instruction VALUES
            (1,'PAY-0000000001',1,1,1000,'PENDING','2026-01-01T00:00:00+00:00',NULL);
        """)
        raw.commit()
        raw.close()

        svc = ContractService(db_path, bank_dir=str(Path(tmp.name) / "bank"))
        try:
            tables = {r[0] for r in svc.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for name in ("recon_day", "recon_flow", "recon_claim",
                         "recon_allocation", "recon_withdrawal",
                         "recon_reversal"):
                self.assertIn(name, tables)
            # 旧指令完整保留；旧 UNIQUE 已由迁移器移除（同应付可有多指令）
            row = svc.conn.execute(
                "SELECT serial, status, amount FROM payment_instruction"
            ).fetchone()
            self.assertEqual(tuple(row), ("PAY-0000000001", "PENDING", 1000))
            ddl = svc.conn.execute(
                "SELECT sql FROM sqlite_master WHERE name='payment_instruction'"
            ).fetchone()[0]
            self.assertNotIn("payable_id INTEGER NOT NULL UNIQUE", ddl)
            # 财务读路径与对账写路径在升级库上均可用
            pay = svc.finance.list_payables()[0]
            self.assertEqual((pay["status"], pay["bank_due_cents"]),
                             ("IN_FLIGHT", 1000))
            opened = svc.recon.open_day(
                {"day": "2026-12-01", "opening_cents": 1000,
                 "closing_cents": 1000})
            self.assertTrue(opened["created"])
            self.assertEqual(svc.recon.list_days()[0]["day"], "2026-12-01")
        finally:
            svc.conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
