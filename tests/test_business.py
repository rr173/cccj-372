"""端到端业务测试：种子 -> 试行冻结 -> 试行期写入约束 -> 清理 -> 正式启用。

复跑方式（在仓库根目录）：
    python3 -I -m unittest discover -s tests -v
"""
from __future__ import annotations

import unittest

from support import HttpFixture


class ContractSwitchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = HttpFixture()

    def tearDown(self) -> None:
        self.fx.close()

    # ---------------------------------------------------------- 1. 种子与冻结

    def test_01_seed_and_trial_freezes_existing_violations(self) -> None:
        status, body = self.fx.seed_typical()
        self.assertEqual(status, 200)
        self.assertEqual(body["partners"], 3)

        status, body = self.fx.start_trial()
        self.assertEqual(status, 200)
        # 重号 P-1 涉及两个门店，冻结两个具体参与者
        self.assertEqual(body["frozen_duplicates"], [
            {"store": "S1", "partner_no": "P-1"},
            {"store": "S2", "partner_no": "P-1"},
        ])
        # 孤儿明细（detail 自增 id=2）
        self.assertEqual(body["frozen_orphans"], [2])

        status, overview = self.fx.get("/admin/violations")
        self.assertEqual(status, 200)
        self.assertEqual(overview["phase"], "TRIAL")
        self.assertEqual(len(overview["outstanding_duplicates"]), 2)
        self.assertEqual(len(overview["outstanding_orphan_details"]), 1)
        self.assertFalse(overview["can_activate"])

    def test_02_legacy_violations_remain_readable(self) -> None:
        self.fx.seed_typical()
        self.fx.start_trial()
        # 旧重号、孤儿明细在试行期仍可按门店读
        status, p1 = self.fx.get("/stores/S1/partners/P-1")
        self.assertEqual(status, 200)
        self.assertEqual(p1["name"], "甲店A")
        status, p2 = self.fx.get("/stores/S2/partners/P-1")
        self.assertEqual(status, 200)
        self.assertEqual(p2["name"], "乙店A")
        status, details = self.fx.get("/stores/S2/details")
        self.assertEqual(status, 200)
        self.assertEqual(details[0]["partner_no"], "PX")  # 孤儿仍可读

    # ---------------------------------------------------------- 2. 试行期写约束

    def test_03_new_duplicate_number_is_rejected(self) -> None:
        self.fx.seed_typical()
        self.fx.start_trial()
        # 快照里没有 (S3,P-1)：重号关系不得扩大到新门店
        status, body = self.fx.post("/partners", {
            "store": "S3", "partner_no": "P-1", "name": "新店想蹭号"})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "contract_violation")
        self.assertTrue(any(
            d.get("reason") == "new_violation"
            for d in body["error"]["details"]))

    def test_04_new_orphan_detail_is_rejected(self) -> None:
        self.fx.seed_typical()
        self.fx.start_trial()
        status, body = self.fx.post("/details", {
            "store": "S1", "partner_no": "GHOST", "title": "新孤儿"})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "contract_violation")

    def test_05_cleared_violation_cannot_reappear(self) -> None:
        self.fx.seed_typical()
        self.fx.start_trial()
        # 把 S2 的 P-1 改号 -> 重号关系被清除。该重号冻结了两个具体参与者
        # （(S1,P-1)、(S2,P-1) 两行），关系消失时两行同时置 active=0。
        status, _ = self.fx.patch("/partners/2", {"partner_no": "P-9"})
        self.assertEqual(status, 200)
        status, overview = self.fx.get("/admin/violations")
        self.assertEqual(overview["cleared_legacy_relationships"], 2)
        # 再改回 P-1 试图让旧重号复活 -> 拒绝
        status, body = self.fx.patch("/partners/2", {"partner_no": "P-1"})
        self.assertEqual(status, 409)
        self.assertTrue(any(
            d.get("reason") == "reintroduced_after_cleared"
            for d in body["error"]["details"]))

    def test_06_violation_cannot_be_transferred(self) -> None:
        self.fx.seed_typical()
        self.fx.start_trial()
        # S2 把 P-1 改成 P-8（清掉旧重号），同时让 S2 新建 P-2 与 S1 的 P-2 重号：
        # 终态存在快照之外的新重号 (S2,P-2)，整笔拒绝、不得转借
        status, body = self.fx.post("/changes", {
            "partner_renumbers": [{"id": 2, "partner_no": "P-8"}],
            "partner_creates": [
                {"store": "S2", "partner_no": "P-2", "name": "新来的重号"}],
        })
        self.assertEqual(status, 409)
        # 整笔回滚：改号也没生效
        status, p = self.fx.get("/stores/S2/partners/P-1")
        self.assertEqual(status, 200)

    def test_07_normal_business_writes_continue_in_trial(self) -> None:
        self.fx.seed_typical()
        self.fx.start_trial()
        # 合法新建、合法明细、合法改引用都照常受理
        status, p = self.fx.post("/partners", {
            "store": "S1", "partner_no": "P-7", "name": "新合作方"})
        self.assertEqual(status, 201)
        status, d = self.fx.post("/details", {
            "store": "S1", "partner_no": "P-7", "title": "新明细"})
        self.assertEqual(status, 201)
        status, d2 = self.fx.patch(f"/details/{d['id']}",
                                   {"partner_no": "P-2"})
        self.assertEqual(status, 200)
        self.assertEqual(d2["partner_no"], "P-2")

    # ---------------------------------------------------------- 3. 整笔变更语义

    def test_08_change_set_judges_final_state_not_steps(self) -> None:
        self.fx.seed_typical()
        self.fx.start_trial()
        # S1 内 P-1/P-2 互换编号：分两步做每一步都会撞 UNIQUE，
        # 同一请求按终态判断应成功（终态无任何违规）。
        status, body = self.fx.post("/changes", {
            "partner_renumbers": [
                {"id": 1, "partner_no": "P-2"},
                {"id": 3, "partner_no": "P-1"},
            ],
        })
        self.assertEqual(status, 200, body)
        status, p = self.fx.get("/stores/S1/partners/P-2")
        self.assertEqual(p["id"], 1)
        status, p = self.fx.get("/stores/S1/partners/P-1")
        self.assertEqual(p["id"], 3)

    def test_09_change_set_rolls_back_when_final_state_invalid(self) -> None:
        self.fx.seed_typical()
        self.fx.start_trial()
        # 同一请求里既有合法改号，又制造新孤儿 -> 整笔回滚
        before = self.fx.get("/stores/S1/partners/P-2")[1]
        status, body = self.fx.post("/changes", {
            "partner_renumbers": [{"id": 3, "partner_no": "P-3"}],
            "detail_creates": [
                {"store": "S1", "partner_no": "NOBODY", "title": "孤儿"}],
        })
        self.assertEqual(status, 409)
        after = self.fx.get("/stores/S1/partners/P-2")[1]
        self.assertEqual(before, after)  # 合法那步也被回滚

    def test_10_renumber_and_rereference_together_clean_orphan(self) -> None:
        self.fx.seed_typical()
        self.fx.start_trial()
        # 一个请求里：合作方改号 + 孤儿明细改引用到存在且属于该门店的合作方
        status, body = self.fx.post("/changes", {
            "partner_renumbers": [{"id": 2, "partner_no": "P-9"}],
            "detail_references": [{"id": 2, "partner_no": "P-9"}],
        })
        self.assertEqual(status, 200, body)
        status, overview = self.fx.get("/admin/violations")
        self.assertEqual(overview["outstanding_orphan_details"], [])
        # 重号关系（2 个参与者行）+ 1 条孤儿明细，共 3 个冻结项被清除
        self.assertEqual(overview["cleared_legacy_relationships"], 3)
        self.assertTrue(overview["can_activate"])

    # ---------------------------------------------------------- 4. 启用与读路径

    def test_11_activation_blocked_until_clean(self) -> None:
        self.fx.seed_typical()
        self.fx.start_trial()
        status, body = self.fx.post("/admin/activate")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "outstanding_violations")

    def test_12_full_cleanup_then_activate_and_read_paths(self) -> None:
        self.fx.seed_typical()
        self.fx.start_trial()
        # 全局查询在试行期关闭
        status, body = self.fx.get("/partners/by-no/P-2")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"],
                         "global_lookup_not_active")

        # 清理：S2 重号改号；孤儿明细改挂到 S2 真实合作方
        self.fx.post("/changes", {
            "partner_renumbers": [{"id": 2, "partner_no": "P-9"}],
            "detail_references": [{"id": 2, "partner_no": "P-9"}],
        })
        status, body = self.fx.post("/admin/activate")
        self.assertEqual(status, 200, body)

        # 正式后：全局编号可查
        status, p = self.fx.get("/partners/by-no/P-9")
        self.assertEqual(status, 200)
        self.assertEqual(p["store"], "S2")
        # 明细仍按原门店隔离：跨门店查不到
        status, _ = self.fx.get("/stores/S1/details/2")
        self.assertEqual(status, 404)
        status, d = self.fx.get("/stores/S2/details/2")
        self.assertEqual(status, 200)

        # 正式后任何违规写入都被拒
        status, body = self.fx.post("/details", {
            "store": "S1", "partner_no": "GHOST", "title": "正式期孤儿"})
        self.assertEqual(status, 409)
        # 正式后不能再种子
        status, body = self.fx.seed_typical()
        self.assertEqual(status, 400)

    def test_13_foreign_store_partner_is_orphan(self) -> None:
        # 合作方存在但不属于明细门店，同样算孤儿，新写入必须拒绝
        self.fx.seed_typical()
        self.fx.start_trial()
        status, body = self.fx.post("/details", {
            "store": "S2", "partner_no": "P-2", "title": "跨门店引用"})
        self.assertEqual(status, 409)  # P-2 只在 S1
        self.assertEqual(body["error"]["details"][0]["type"],
                         "orphan_detail")
        # 改引用到本门店真实存在的合作方则放行
        status, _ = self.fx.post("/details", {
            "store": "S2", "partner_no": "P-1", "title": "本门店引用"})
        self.assertEqual(status, 201)

    def test_14_orphan_relationship_cannot_transfer_to_other_detail(self) -> None:
        # 冻结的孤儿是 detail#2 这一条具体关系；新建另一条明细引用同一个
        # 不存在编号，属于扩大违规，必须拒绝（关系不能转借/扩大）
        self.fx.seed_typical()
        self.fx.start_trial()
        status, body = self.fx.post("/details", {
            "store": "S2", "partner_no": "PX", "title": "想借孤儿名额"})
        self.assertEqual(status, 409)
        self.assertTrue(any(
            d.get("reason") == "new_violation"
            for d in body["error"]["details"]))
        # 原孤儿明细改挂到真实合作方后被清除，再改回 PX 也不得复活
        status, _ = self.fx.patch("/details/2", {"partner_no": "P-1"})
        self.assertEqual(status, 200)
        status, body = self.fx.patch("/details/2", {"partner_no": "PX"})
        self.assertEqual(status, 409)
        self.assertTrue(any(
            d.get("reason") == "reintroduced_after_cleared"
            for d in body["error"]["details"]))

    def test_15_phase_guards(self) -> None:
        # LEGACY 不能直接 activate
        status, body = self.fx.post("/admin/activate")
        self.assertEqual(status, 400)
        self.fx.seed_typical()
        status, _ = self.fx.start_trial()
        self.assertEqual(status, 200)
        # 重复开始试行
        status, body = self.fx.start_trial()
        self.assertEqual(status, 400)
        # 正式后不能再激活
        self.fx.post("/changes", {
            "partner_renumbers": [{"id": 2, "partner_no": "P-9"}],
            "detail_references": [{"id": 2, "partner_no": "P-9"}],
        })
        self.fx.post("/admin/activate")
        status, body = self.fx.post("/admin/activate")
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
