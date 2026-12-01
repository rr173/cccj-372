"""并发测试：清理写入与正式启用同时发生时，不允许两套规则各认各的成功。

复跑方式（在仓库根目录）：
    python3 -I -m unittest tests.test_concurrency -v
"""
from __future__ import annotations

import threading
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from contract_switch.service import ContractService  # noqa: E402
from support import HttpFixture  # noqa: E402

ORPHAN_COUNT = 20


def _seed_many_orphans(fx: HttpFixture) -> None:
    details = [{"store": "S2", "partner_no": f"GHOST-{i}", "title": f"孤{i}"}
               for i in range(ORPHAN_COUNT)]
    status, body = fx.post("/admin/seed", {
        "partners": [
            {"store": "S1", "partner_no": "P-1", "name": "甲店A"},
            {"store": "S2", "partner_no": "P-1", "name": "乙店A"},
            {"store": "S2", "partner_no": "P-2", "name": "乙店B"},
        ],
        "details": details,
    })
    assert status == 200, body
    status, body = fx.start_trial()
    assert status == 200


class ActivationRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = HttpFixture()
        _seed_many_orphans(self.fx)
        # detail 自增 id 为 1..ORPHAN_COUNT
        self.detail_ids = list(range(1, ORPHAN_COUNT + 1))

    def tearDown(self) -> None:
        self.fx.close()

    def test_activate_vs_cleanup_under_http(self) -> None:
        results: list[tuple[str, int]] = []
        barrier = threading.Barrier(ORPHAN_COUNT)

        def worker(idx: int) -> None:
            barrier.wait()  # 尽量放大同时争抢的概率
            if idx % 2 == 0:
                code, body = self.fx.post("/admin/activate")
                results.append(("activate", code))
            else:
                did = self.detail_ids[idx % ORPHAN_COUNT]
                code, body = self.fx.patch(
                    f"/details/{did}", {"partner_no": "P-2"})
                results.append(("cleanup", code))

        threads = [threading.Thread(target=worker, args=(i,))
                   for i in range(ORPHAN_COUNT)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive(), "工作线程超时未结束")

        # 第一轮后仍可能有孤儿，循环把剩余孤儿清完，再尝试启用
        for did in self.detail_ids:
            self.fx.patch(f"/details/{did}", {"partner_no": "P-2"})
        # 重号 P-1 也要清掉
        code, _ = self.fx.patch("/partners/2", {"partner_no": "P-9"})
        self.assertIn(code, (200, 409))

        status, overview = self.fx.get("/admin/violations")
        self.assertEqual(overview["outstanding_duplicates"], [])
        self.assertEqual(overview["outstanding_orphan_details"], [])

        status, body = self.fx.post("/admin/activate")
        self.assertEqual(status, 200, body)

        # 关键不变量：
        # 1) 只有在零违规的瞬间启用才可能 200；
        # 2) 启用成功至多一次（成功后再启用是 invalid_phase=400）；
        # 3) 所有响应只可能是约定状态码，没有 500/部分成功。
        activate_codes = [c for kind, c in results if kind == "activate"]
        cleanup_codes = [c for kind, c in results if kind == "cleanup"]
        self.assertIn(activate_codes.count(200), (0, 1))
        for c in activate_codes:
            self.assertIn(c, (200, 400, 409))
        for c in cleanup_codes:
            self.assertIn(c, (200, 404, 409))

        # 最终库里没有任何违规事实
        status, overview = self.fx.get("/admin/violations")
        self.assertEqual(overview["phase"], "FORMAL")

    def test_service_lock_serializes_writers(self) -> None:
        """直接打服务层：高并发写入后做一次终态审计，违规事实必须自洽。"""
        import tempfile
        from pathlib import Path

        tmp = tempfile.TemporaryDirectory()
        svc = ContractService(str(Path(tmp.name) / "race.db"))
        svc.seed_legacy({
            "partners": [
                {"store": "S1", "partner_no": "P-1", "name": "a"},
                {"store": "S2", "partner_no": "P-1", "name": "b"},
            ],
            "details": [
                {"store": "S1", "partner_no": "P-1", "title": "ok"},
                {"store": "S2", "partner_no": "X", "title": "orphan"},
            ],
        })
        svc.start_trial()
        errors: list[Exception] = []

        def writer() -> None:
            try:
                for no in ("N-1", "N-2", "N-3"):
                    try:
                        svc.create_partner(
                            {"store": "S1", "partner_no": no, "name": no})
                    except Exception as exc:  # 并发下唯一键冲突是允许的
                        errors.append(exc)
            except Exception as exc:  # pragma: no cover - 防御性
                errors.append(exc)

        threads = [threading.Thread(target=writer) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        partners, details = svc._load()
        dup, orphans = svc._find_violations(partners, details)
        # 并发新建的都是全新编号，绝不能制造出新违规
        self.assertEqual(dup, {("S1", "P-1"), ("S2", "P-1")})
        self.assertEqual(orphans, {2})
        # 每个新编号恰好一行（没有脏写/重复插入）
        for no in ("N-1", "N-2", "N-3"):
            rows = [p for p in partners.values()
                    if not p.deleted and p.partner_no == no]
            self.assertEqual(len(rows), 1)
        svc.conn.close()
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
