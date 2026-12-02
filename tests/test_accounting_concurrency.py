"""会计入账并发与重启持久化测试（真实 HTTP + 临时 SQLite）。

不变量：
  1. 并发发布同一截止日：至多一次 201，其余幂等取回同一期，凭证不重复入账；
  2. 并发提交同一分类请求号：同内容至多一次 201、其余返回首次回执，
     异内容全部冲突；同一流水并发首分类只有一个被接受，其余报过期修订；
  3. 发布与分类提交并发：接受的结果对应一个一致的先后顺序——分类要么
     进入该期、要么完整留待下期，绝不半截入账；
  4. 发布与银行封账并发：封账前发布必失败、封账后发布必成功，结果自洽；
  5. 服务重启：期间、凭证、科目余额、分类入账状态全部保留，
     已发布期间仍按截止日取回同样内容，后续期继续顺序发布；
  6. 已有 SQLite 对账库（无会计表）启动后增量建表，直接走通首期发布。

复跑：
    python3 -I -m unittest discover -s tests -p "test_accounting_concurrency.py" -v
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

A = "/accounting"
P = "/reconciliation"


class AccountingConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = HttpFixture()
        self.fx.formal_two_payees()

    def tearDown(self) -> None:
        self.fx.close()

    # ------------------------------------------------------------ 夹具

    def _make_instruction(self, detail_id=1, amount=100000,
                          batch_no="BAT-C"):
        status, body = self.fx.post(
            "/finance/payables", {"detail_id": detail_id, "amount": amount})
        assert status in (200, 201), body
        status, batch = self.fx.post(
            "/finance/batches",
            {"batch_no": batch_no, "detail_ids": [detail_id]})
        assert status == 201, batch
        return batch["instructions"][0]["serial"]

    def _sealed_day(self, day, opening, flows, closing):
        status, body = self.fx.post(f"{P}/days", {
            "day": day, "opening_cents": opening, "closing_cents": closing})
        assert status == 201, body
        for serial, ftype, amount in flows:
            status, out = self.fx.post(f"{P}/days/{day}/flows", {
                "bank_serial": serial, "type": ftype,
                "amount_cents": amount})
            assert status == 201, out
        status, out = self.fx.post(f"{P}/days/{day}/seal")
        assert status == 200, out
        return out

    # ------------------------------------------------------------ 1. 并发发布同一截止日

    def test_01_concurrent_publish_same_cutoff(self):
        i1 = self._make_instruction()
        status, body = self.fx.post(f"{P}/days", {
            "day": "2026-12-01", "opening_cents": 1_000_000,
            "closing_cents": 899_500})
        assert status == 201, body
        for serial, ftype, amount in [("BK-1", "DEBIT", 100000),
                                      ("BK-FEE", "OTHER", -500)]:
            status, out = self.fx.post(f"{P}/days/2026-12-01/flows", {
                "bank_serial": serial, "type": ftype,
                "amount_cents": amount})
            assert status == 201, out
        status, out = self.fx.post(
            f"{P}/days/2026-12-01/claims",
            {"claim_id": "CLM-1", "items": [
                {"bank_serial": "BK-1", "instruction_serial": i1,
                 "amount_cents": 100000}]})
        assert status == 201, out
        status, out = self.fx.post(f"{P}/days/2026-12-01/seal")
        assert status == 200, out
        self.fx.post(f"{A}/classifications", {
            "request_no": "CLS-1", "bank_serial": "BK-FEE",
            "splits": [{"account": "银行手续费", "amount_cents": 500}]})

        def publish(_):
            return self.fx.post(f"{A}/periods",
                                {"cutoff_day": "2026-12-01"})

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(publish, range(16)))
        created = [b for s, b in results if s == 201]
        replayed = [b for s, b in results if s == 200]
        self.assertEqual(len(created), 1, results)
        self.assertEqual(len(created) + len(replayed), 16)
        first = created[0]
        for _, body in results:
            self.assertEqual(body["vouchers"], first["vouchers"])
            self.assertEqual(body["accounts"], first["accounts"])
        # 只有一期；凭证数 = 流水2 + 认领1 + 分类1 = 4，无重复入账
        status, periods = self.fx.get(f"{A}/periods")
        self.assertEqual(len(periods), 1)
        self.assertEqual(periods[0]["voucher_count"], 4)
        acc = {a["account"]: a for a in first["accounts"]}
        self.assertEqual(acc["银行存款"]["closing_cents"], 899_500)
        self.assertEqual(acc["银行手续费"]["closing_cents"], 500)

    # ------------------------------------------------------------ 2. 并发分类提交

    def test_02_concurrent_classification_submission(self):
        self._sealed_day("2026-12-01", 100_000,
                         [("BK-FEE", "OTHER", -500)], 99_500)

        def submit_same(_):
            return self.fx.post(f"{A}/classifications", {
                "request_no": "CLS-1", "bank_serial": "BK-FEE",
                "splits": [{"account": "银行手续费", "amount_cents": 500}]})

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(submit_same, range(12)))
        created = [b for s, b in results if s == 201]
        replayed = [b for s, b in results if s == 200]
        self.assertEqual(len(created), 1, results)
        self.assertEqual(len(created) + len(replayed), 12)
        for _, body in results:
            self.assertEqual(body["accepted_seq"], 1)

        # 同号异内容：全部冲突
        def submit_conflict(i):
            return self.fx.post(f"{A}/classifications", {
                "request_no": "CLS-1", "bank_serial": "BK-FEE",
                "splits": [{"account": "其他费用", "amount_cents": 500}]})

        with ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(submit_conflict, range(6)))
        for s, b in results:
            self.assertEqual(s, 409, b)
            self.assertEqual(b["error"]["code"],
                             "classification_input_conflict")

        # 同一流水并发首分类（不同请求号）：只有一个被接受，其余过期修订
        self._sealed_day("2026-12-02", 99_500,
                         [("BK-FEE2", "OTHER", -300)], 99_200)

        def submit_first(i):
            return self.fx.post(f"{A}/classifications", {
                "request_no": f"CLS-F{i}", "bank_serial": "BK-FEE2",
                "splits": [{"account": "银行手续费", "amount_cents": 300}]})

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(submit_first, range(10)))
        wins = [b for s, b in results if s == 201]
        stale = [b for s, b in results if s == 409]
        self.assertEqual(len(wins), 1, results)
        self.assertEqual(len(stale), 9)
        for b in stale:
            self.assertEqual(b["error"]["code"], "class_stale_revision")
            self.assertEqual(
                b["error"]["details"][0]["expected_prev_request_no"],
                wins[0]["request_no"])

    # ------------------------------------------------------------ 3. 发布与分类并发

    def test_03_publish_vs_classification_race_is_consistent(self):
        self._sealed_day("2026-12-01", 100_000,
                         [("BK-FEE", "OTHER", -500)], 99_500)
        self._sealed_day("2026-12-02", 99_500, [], 99_500)

        # 一边发布 D1 期，一边提交 D1 流水的分类：锁序决定分类是否进本期
        outcomes = {}

        def do_publish():
            outcomes["publish"] = self.fx.post(
                f"{A}/periods", {"cutoff_day": "2026-12-01"})

        def do_classify():
            outcomes["classify"] = self.fx.post(
                f"{A}/classifications", {
                    "request_no": "CLS-1", "bank_serial": "BK-FEE",
                    "splits": [{"account": "银行手续费",
                                "amount_cents": 500}]})

        threads = [threading.Thread(target=do_publish),
                   threading.Thread(target=do_classify)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        ps, pb = outcomes["publish"]
        cs, cb = outcomes["classify"]
        self.assertEqual(ps, 201, pb)
        self.assertEqual(cs, 201, cb)
        # 一致性：分类要么进了该期（锁序在前），要么未入账留待下期
        status, cls = self.fx.get(f"{A}/classifications/CLS-1")
        posted_in_p1 = "CLS-1" in pb["classifications_posted"]
        self.assertEqual(cls["posted"], posted_in_p1)
        if posted_in_p1:
            self.assertEqual(cls["period_cutoff_day"], "2026-12-01")
            acc = {a["account"]: a for a in pb["accounts"]}
            self.assertEqual(acc["银行手续费"]["closing_cents"], 500)
        # 重复发布同一截止日：结果不变，分类绝不重复入账
        status, again = self.fx.post(f"{A}/periods",
                                     {"cutoff_day": "2026-12-01"})
        self.assertEqual(status, 200, again)
        self.assertEqual(again["vouchers"], pb["vouchers"])
        # 下一期把未入账分类补上，且只入账一次
        status, p2 = self.fx.post(f"{A}/periods",
                                  {"cutoff_day": "2026-12-02"})
        self.assertEqual(status, 201, p2)
        if not posted_in_p1:
            self.assertEqual(p2["classifications_posted"], ["CLS-1"])
            self.assertEqual(
                [v["kind"] for v in p2["vouchers"]], ["CLASSIFY"])
        else:
            self.assertEqual(p2["classifications_posted"], [])
        status, cls = self.fx.get(f"{A}/classifications/CLS-1")
        self.assertTrue(cls["posted"])

    # ------------------------------------------------------------ 4. 发布与封账并发

    def test_04_publish_vs_seal_race_is_consistent(self):
        status, _ = self.fx.post(f"{P}/days", {
            "day": "2026-12-01", "opening_cents": 50_000,
            "closing_cents": 49_000})
        self.fx.post(f"{P}/days/2026-12-01/flows", {
            "bank_serial": "BK-FEE", "type": "OTHER",
            "amount_cents": -1000})

        results = {}

        def do_seal():
            results["seal"] = self.fx.post(
                f"{P}/days/2026-12-01/seal")

        def do_publish():
            results["publish"] = self.fx.post(
                f"{A}/periods", {"cutoff_day": "2026-12-01"})

        threads = [threading.Thread(target=do_seal),
                   threading.Thread(target=do_publish)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        seal_status, _ = results["seal"]
        pub_status, pub_body = results["publish"]
        self.assertEqual(seal_status, 200)
        # 一致的先后顺序：发布要么排在封账前（409 未封账），要么排在其后（201）
        if pub_status == 409:
            self.assertEqual(pub_body["error"]["code"],
                             "period_cutoff_unsealed")
            status, retry = self.fx.post(
                f"{A}/periods", {"cutoff_day": "2026-12-01"})
            self.assertEqual(status, 201, retry)
        else:
            self.assertEqual(pub_status, 201, pub_body)
        # 最终恰有一期
        status, periods = self.fx.get(f"{A}/periods")
        self.assertEqual(len(periods), 1)

    # ------------------------------------------------------------ 5. 重启持久化

    def test_05_restart_keeps_periods_vouchers_and_postings(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = str(Path(tmp.name) / "acct.db")
        bank_dir = str(Path(tmp.name) / "bank")

        httpd = build_server(db_path, "127.0.0.1", 0, bank_dir=bank_dir)
        svc = httpd.service
        try:
            svc.seed_legacy({
                "partners": [{"store": "S1", "partner_no": "P1",
                              "name": "甲A"}],
                "details": [{"store": "S1", "partner_no": "P1",
                             "title": "d1"}]})
            svc.start_trial()
            svc.activate()
            svc.finance.register_payable({"detail_id": 1, "amount": 80000})
            batch = svc.finance.create_batch(
                {"batch_no": "RB-B", "detail_ids": [1]})
            i1 = batch["instructions"][0]["serial"]
            svc.recon.open_day({"day": "2026-12-01", "opening_cents": 500000,
                                "closing_cents": 419500})
            svc.recon.add_flow("2026-12-01", {
                "bank_serial": "RBK-1", "type": "DEBIT",
                "amount_cents": 80000})
            svc.recon.add_flow("2026-12-01", {
                "bank_serial": "RBK-FEE", "type": "OTHER",
                "amount_cents": -500})
            svc.recon.submit_claim("2026-12-01", {
                "claim_id": "RCLM-1", "items": [
                    {"bank_serial": "RBK-1", "instruction_serial": i1,
                     "amount_cents": 80000}]})
            svc.recon.seal_day("2026-12-01")
            svc.accounting.submit_classification({
                "request_no": "RCLS-1", "bank_serial": "RBK-FEE",
                "splits": [{"account": "银行手续费",
                            "amount_cents": 500}]})
            p1 = svc.accounting.publish_period(
                {"cutoff_day": "2026-12-01"})
            self.assertTrue(p1["created"])
        finally:
            httpd.server_close()

        # 重启：同一库文件重新打开
        httpd2 = build_server(db_path, "127.0.0.1", 0, bank_dir=bank_dir)
        svc2 = httpd2.service
        try:
            again = svc2.accounting.get_period("2026-12-01")
            self.assertEqual(again["vouchers"], p1["vouchers"])
            self.assertEqual(again["accounts"], p1["accounts"])
            # 重复发布同一截止日仍幂等
            repub = svc2.accounting.publish_period(
                {"cutoff_day": "2026-12-01"})
            self.assertFalse(repub["created"])
            self.assertEqual(repub["vouchers"], p1["vouchers"])
            # 分类入账状态保留
            cls = svc2.accounting.get_classification("RCLS-1")
            self.assertTrue(cls["posted"])
            self.assertEqual(cls["period_cutoff_day"], "2026-12-01")
            # 后续期继续顺序发布，凭证号全局递增
            svc2.recon.open_day({"day": "2026-12-02",
                                 "opening_cents": 419500,
                                 "closing_cents": 419500})
            svc2.recon.seal_day("2026-12-02")
            p2 = svc2.accounting.publish_period(
                {"cutoff_day": "2026-12-02"})
            self.assertTrue(p2["created"])
            self.assertEqual(p2["seq"], 2)
            acc = {a["account"]: a for a in p2["accounts"]}
            self.assertEqual(acc["银行存款"]["opening_cents"], 419500)
            self.assertEqual(acc["银行手续费"]["opening_cents"], 500)
        finally:
            httpd2.server_close()

    # ------------------------------------------------------------ 6. 旧库升级走通首期

    def test_06_legacy_recon_database_publishes_first_period(self):
        """已有 SQLite 对账库（无会计表）启动新服务后增量建表，
        旧数据直接走通首期发布。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = str(Path(tmp.name) / "legacy-recon.db")
        raw = sqlite3.connect(db_path)
        raw.executescript("""
        CREATE TABLE meta(id INTEGER PRIMARY KEY CHECK (id=1),
            phase TEXT NOT NULL);
        INSERT INTO meta(id, phase) VALUES (1,'FORMAL');
        CREATE TABLE partner(id INTEGER PRIMARY KEY AUTOINCREMENT,
            store TEXT NOT NULL, partner_no TEXT NOT NULL,
            name TEXT NOT NULL, UNIQUE(store, partner_no));
        INSERT INTO partner VALUES (1,'S1','P1','甲A');
        CREATE TABLE detail(id INTEGER PRIMARY KEY AUTOINCREMENT,
            store TEXT NOT NULL, partner_no TEXT NOT NULL,
            title TEXT NOT NULL);
        INSERT INTO detail VALUES (1,'S1','P1','d1');
        CREATE TABLE legacy_dup(store TEXT NOT NULL,
            partner_no TEXT NOT NULL, active INTEGER NOT NULL,
            PRIMARY KEY(store, partner_no));
        CREATE TABLE legacy_orphan(detail_id INTEGER PRIMARY KEY,
            active INTEGER NOT NULL);
        CREATE TABLE payable(id INTEGER PRIMARY KEY AUTOINCREMENT,
            detail_id INTEGER NOT NULL UNIQUE, amount INTEGER NOT NULL,
            payee_partner_id INTEGER NOT NULL, payee_store TEXT NOT NULL,
            payee_partner_no TEXT NOT NULL, payee_name TEXT NOT NULL,
            status TEXT NOT NULL, fingerprint TEXT NOT NULL,
            created_at TEXT NOT NULL);
        INSERT INTO payable VALUES (1,1,60000,1,'S1','P1','甲A',
            'IN_FLIGHT','fp','2026-01-01T00:00:00');
        CREATE TABLE prepayment(id INTEGER PRIMARY KEY AUTOINCREMENT,
            bill_no TEXT NOT NULL UNIQUE, partner_id INTEGER NOT NULL,
            amount INTEGER NOT NULL, fingerprint TEXT NOT NULL,
            created_at TEXT NOT NULL);
        CREATE TABLE payment_batch(id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_no TEXT NOT NULL UNIQUE, status TEXT NOT NULL,
            fingerprint TEXT NOT NULL, created_at TEXT NOT NULL);
        INSERT INTO payment_batch VALUES (1,'OLD-B','OPEN','fp',
            '2026-01-01T00:00:00');
        CREATE TABLE batch_payable(batch_id INTEGER NOT NULL,
            payable_id INTEGER NOT NULL, seq INTEGER NOT NULL,
            PRIMARY KEY(batch_id, payable_id));
        INSERT INTO batch_payable VALUES (1,1,1);
        CREATE TABLE prepayment_allocation(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            prepayment_id INTEGER NOT NULL, payable_id INTEGER NOT NULL,
            batch_id INTEGER NOT NULL, amount INTEGER NOT NULL,
            status TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE payment_instruction(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            serial TEXT NOT NULL UNIQUE, batch_id INTEGER NOT NULL,
            payable_id INTEGER NOT NULL, amount INTEGER NOT NULL,
            status TEXT NOT NULL, created_at TEXT NOT NULL,
            result_at TEXT);
        INSERT INTO payment_instruction VALUES
            (1,'PAY-0000000001',1,1,60000,'PENDING',
             '2026-01-01T00:00:00',NULL);
        CREATE TABLE recon_day(id INTEGER PRIMARY KEY AUTOINCREMENT,
            day TEXT NOT NULL UNIQUE, seq INTEGER NOT NULL,
            opening_cents INTEGER NOT NULL, closing_cents INTEGER NOT NULL,
            status TEXT NOT NULL, fingerprint TEXT NOT NULL,
            report_snapshot TEXT, created_at TEXT NOT NULL,
            sealed_at TEXT);
        INSERT INTO recon_day VALUES
            (1,'2026-11-30',1,900000,839000,'SEALED','fp',NULL,
             '2026-11-30T09:00:00','2026-11-30T18:00:00');
        CREATE TABLE recon_flow(id INTEGER PRIMARY KEY AUTOINCREMENT,
            day_id INTEGER NOT NULL, bank_serial TEXT NOT NULL UNIQUE,
            type TEXT NOT NULL, amount_cents INTEGER NOT NULL,
            ref_serial TEXT, ref_flow_id INTEGER, note TEXT,
            fingerprint TEXT NOT NULL, created_at TEXT NOT NULL);
        INSERT INTO recon_flow VALUES
            (1,1,'OLD-BK-1','DEBIT',60000,NULL,NULL,NULL,'fp','t'),
            (2,1,'OLD-BK-FEE','OTHER',-1000,NULL,NULL,NULL,'fp','t');
        CREATE TABLE recon_claim(id INTEGER PRIMARY KEY AUTOINCREMENT,
            claim_no TEXT NOT NULL UNIQUE, day_id INTEGER NOT NULL,
            fingerprint TEXT NOT NULL, created_at TEXT NOT NULL);
        INSERT INTO recon_claim VALUES (1,'OLD-CLM-1',1,'fp','t');
        CREATE TABLE recon_allocation(id INTEGER PRIMARY KEY AUTOINCREMENT,
            claim_id INTEGER NOT NULL, day_id INTEGER NOT NULL,
            line_seq INTEGER NOT NULL, flow_id INTEGER NOT NULL,
            bank_serial TEXT NOT NULL, instruction_id INTEGER NOT NULL,
            instruction_serial TEXT NOT NULL, amount_cents INTEGER NOT NULL,
            reversed_cents INTEGER NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL);
        INSERT INTO recon_allocation VALUES
            (1,1,1,1,1,'OLD-BK-1',1,'PAY-0000000001',60000,0,
             'EFFECTIVE','t');
        CREATE TABLE recon_withdrawal(id INTEGER PRIMARY KEY AUTOINCREMENT,
            withdraw_no TEXT NOT NULL UNIQUE, day_id INTEGER NOT NULL,
            claim_id INTEGER NOT NULL, fingerprint TEXT NOT NULL,
            created_at TEXT NOT NULL);
        CREATE TABLE recon_reversal(id INTEGER PRIMARY KEY AUTOINCREMENT,
            day_id INTEGER NOT NULL, kind TEXT NOT NULL,
            refund_flow_id INTEGER, withdrawal_id INTEGER,
            claim_id INTEGER NOT NULL, allocation_id INTEGER NOT NULL,
            amount_cents INTEGER NOT NULL, created_at TEXT NOT NULL);
        """)
        raw.commit()
        raw.close()

        svc = ContractService(db_path, bank_dir=str(Path(tmp.name) / "bank"))
        try:
            tables = {r[0] for r in svc.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for name in ("gl_period", "gl_voucher", "gl_voucher_line",
                         "gl_period_account", "gl_period_account_detail",
                         "gl_classification"):
                self.assertIn(name, tables)
            # 旧对账库直接走通首期：首日 2026-11-30 即截止日
            p1 = svc.accounting.publish_period({"cutoff_day": "2026-11-30"})
            self.assertTrue(p1["created"])
            self.assertEqual(p1["days"], ["2026-11-30"])
            kinds = [v["kind"] for v in p1["vouchers"]]
            self.assertEqual(kinds, ["BANK_DEBIT", "BANK_OTHER", "CLAIM"])
            acc = {a["account"]: a for a in p1["accounts"]}
            self.assertEqual(acc["银行存款"]["opening_cents"], 900000)
            self.assertEqual(acc["银行存款"]["closing_cents"], 839000)
            self.assertEqual(acc["期初结转"]["opening_cents"], -900000)
            self.assertEqual(acc["门店付款"]["closing_cents"], 60000)
            detail = acc["门店付款"]["details"][0]
            self.assertEqual((detail["store"], detail["partner_id"]),
                             ("S1", 1))
            self.assertEqual(detail["closing_cents"], 60000)
            self.assertEqual(acc["待分类收支"]["closing_cents"], 1000)
            # 旧流水分类 -> 第二期入账
            svc.accounting.submit_classification({
                "request_no": "LCLS-1", "bank_serial": "OLD-BK-FEE",
                "splits": [{"account": "银行手续费",
                            "amount_cents": 1000}]})
            svc.recon.open_day({"day": "2026-12-01",
                                "opening_cents": 839000,
                                "closing_cents": 839000})
            svc.recon.seal_day("2026-12-01")
            p2 = svc.accounting.publish_period({"cutoff_day": "2026-12-01"})
            self.assertTrue(p2["created"])
            self.assertEqual(p2["classifications_posted"], ["LCLS-1"])
            acc2 = {a["account"]: a for a in p2["accounts"]}
            self.assertEqual(acc2["待分类收支"]["closing_cents"], 0)
            self.assertEqual(acc2["银行手续费"]["closing_cents"], 1000)
        finally:
            svc.conn.close()


if __name__ == "__main__":
    unittest.main()
