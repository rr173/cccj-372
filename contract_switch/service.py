"""编号契约切换的领域服务。

阶段状态机：LEGACY（旧契约） -> TRIAL（试行，冻结违规关系） -> FORMAL（正式）。

核心规则
--------
1. 旧契约：合作方编号仅在门店内唯一（partner 的业务键是 store+partner_no）；
   明细可以是孤儿（引用的合作方不存在或不属于该门店）。
2. 试行开始瞬间，把当时所有"跨门店重号"和"孤儿明细"快照冻结。试行/正式期间
   的每笔写入按整笔变更后的事实校验：
   - 不得产生快照之外的新违规（不能扩大、转借）；
   - 已被清除（active=0）的快照项不得重新出现；
   - FORMAL 下不允许任何违规存在。
3. 所有写操作（含启用正式契约）走同一把锁、在单个数据库事务内完成，
   业务写入与启用动作对同一事实不可能各用各的规则认定成功。
"""
from __future__ import annotations

import sqlite3
import threading
from collections import defaultdict
from typing import Any, Callable

from .db import connect, init_schema
from .errors import Conflict, ContractError, NotFound, Unavailable

LEGACY, TRIAL, FORMAL = "LEGACY", "TRIAL", "FORMAL"


__all__ = [
    "ContractError", "NotFound", "Conflict", "Unavailable",
    "LEGACY", "TRIAL", "FORMAL", "ContractService",
]


# ---------------------------------------------------------------- 内存工作副本

class _Partner:
    def __init__(self, id_: int, store: str, partner_no: str, name: str):
        self.id: int = id_
        self.store: str = store
        self.partner_no: str = partner_no
        self.name: str = name
        self.deleted = False
        # 落库阶段用：先改哨兵号，再改终态号，避免 UNIQUE 上的瞬时冲突
        self.pending_no: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "_Partner":
        return cls(row["id"], row["store"], row["partner_no"], row["name"])

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "store": self.store,
                "partner_no": self.partner_no, "name": self.name}


class _Detail:
    def __init__(self, id_: int, store: str, partner_no: str, title: str):
        self.id: int = id_
        self.store: str = store  # 明细门店不可变，查询始终按原门店隔离
        self.partner_no: str = partner_no
        self.title: str = title
        self.deleted = False
        self.pending_no: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "_Detail":
        return cls(row["id"], row["store"], row["partner_no"], row["title"])

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "store": self.store,
                "partner_no": self.partner_no, "title": self.title}


# ---------------------------------------------------------------- 主服务

class ContractService:
    def __init__(self, db_path: str, bank_dir: str = "./data/bank"):
        self.conn = connect(db_path)
        init_schema(self.conn)
        # 所有写操作串行化；SQLite 本身也串行写，这把锁额外保证
        # "校验 + 快照更新 + 落库"整体原子。
        self._lock = threading.RLock()
        # 财务服务复用同一个连接与同一把锁：合作方写入与付款流程
        # 不可能交叉出现在两个事实版本里。
        from .finance import FinanceService
        self.finance = FinanceService(self.conn, self._lock, bank_dir)
        # 单账户银行对账同样复用连接与锁：对账写入与付款开批/回执回传
        # 共享同一个一致的先后顺序；对账只读付款指令与回执状态，不写回。
        from .reconciliation import ReconService
        self.recon = ReconService(self.conn, self._lock)
        # 银行资金会计入账同样复用连接与锁：期间发布、其他收支分类与
        # 对账封账/付款回执共享同一个一致的先后顺序。
        from .accounting import AccountingService
        self.accounting = AccountingService(self.conn, self._lock)

    # ------------------------------------------------------------ 基础工具

    def _phase(self) -> str:
        return self.conn.execute(
            "SELECT phase FROM meta WHERE id=1").fetchone()["phase"]

    def _snapshot(self) -> tuple[dict[tuple[str, str], int], dict[int, int]]:
        dups = {(r["store"], r["partner_no"]): r["active"]
                for r in self.conn.execute(
                    "SELECT store, partner_no, active FROM legacy_dup")}
        orphans = {r["detail_id"]: r["active"]
                   for r in self.conn.execute(
                       "SELECT detail_id, active FROM legacy_orphan")}
        return dups, orphans

    def _load(self) -> tuple[dict[int, _Partner], dict[int, _Detail]]:
        partners = {r["id"]: _Partner.from_row(r)
                    for r in self.conn.execute("SELECT * FROM partner")}
        details = {r["id"]: _Detail.from_row(r)
                   for r in self.conn.execute("SELECT * FROM detail")}
        return partners, details

    @staticmethod
    def _find_violations(partners: dict[int, _Partner],
                         details: dict[int, _Detail]
                         ) -> tuple[set[tuple[str, str]], set[int]]:
        """按整笔变更后的事实计算违规：跨门店重号键 + 孤儿明细 id 集。"""
        no_to_stores: dict[str, set[str]] = defaultdict(set)
        store_no_partner: dict[tuple[str, str], _Partner] = {}
        for p in partners.values():
            if p.deleted:
                continue
            no_to_stores[p.partner_no].add(p.store)
            store_no_partner[(p.store, p.partner_no)] = p

        dup_keys: set[tuple[str, str]] = set()
        for no, stores in no_to_stores.items():
            if len(stores) > 1:  # 同一编号出现在多个门店 -> 违反全局唯一
                for store in stores:
                    dup_keys.add((store, no))

        orphan_ids: set[int] = set()
        for d in details.values():
            if d.deleted:
                continue
            owner = store_no_partner.get((d.store, d.partner_no))
            if owner is None:  # 合作方不存在，或存在但不属于该门店
                orphan_ids.add(d.id)
        return dup_keys, orphan_ids

    def _validate(self, phase: str,
                  partners: dict[int, _Partner],
                  details: dict[int, _Detail]) -> None:
        dup_keys, orphan_ids = self._find_violations(partners, details)
        if phase == LEGACY:
            return  # 旧契约阶段不做约束

        # 负 id 是本事务内尚未落库的临时对象，不对外暴露内部编号
        def public_id(i: int) -> int | None:
            return i if i > 0 else None

        if phase == FORMAL:
            problems: list[dict[str, Any]] = [
                {"type": "duplicate_partner_no", "store": s, "partner_no": n}
                for s, n in sorted(dup_keys)]
            problems += [{"type": "orphan_detail", "detail_id": public_id(i)}
                         for i in sorted(orphan_ids)]
            if problems:
                raise Conflict("contract_violation",
                               "正式契约下不允许任何重号或孤儿明细", problems)
            return

        # TRIAL：只允许"试行开始时已冻结且尚未清除"的旧关系继续存在
        snap_dup, snap_orphan = self._snapshot()
        problems = []
        for store, no in sorted(dup_keys):
            state = snap_dup.get((store, no))
            if state is None:
                reason = "new_violation"
            elif state == 0:
                reason = "reintroduced_after_cleared"
            else:
                continue
            problems.append({"type": "duplicate_partner_no", "store": store,
                             "partner_no": no, "reason": reason})
        for did in sorted(orphan_ids):
            state = snap_orphan.get(did)
            if state is None:
                reason = "new_violation"
            elif state == 0:
                reason = "reintroduced_after_cleared"
            else:
                continue
            problems.append({"type": "orphan_detail",
                             "detail_id": public_id(did), "reason": reason})
        if problems:
            raise Conflict("contract_violation",
                           "写入会产生或复活被冻结之外的违规关系", problems)

    def _mutate(self, fn: Callable[[dict[int, _Partner],
                                    dict[int, _Detail]], None]) -> None:
        """通用写事务：内存副本上执行整笔变更 -> 按终态校验 -> 落库。

        校验看到的是整笔变更后的事实，中途的临时冲突（如 A/B 互换编号）
        不会报错；终态不合法则整笔回滚。
        """
        with self._lock:
            phase = self._phase()
            partners, details = self._load()
            fn(partners, details)
            self._validate(phase, partners, details)
            try:
                with self.conn:  # 单事务，异常整体回滚
                    self._persist(partners, details, phase)
            except sqlite3.IntegrityError as exc:  # 兜底：唯一键等
                raise Conflict("integrity_error", str(exc)) from exc

    def _persist(self, partners: dict[int, _Partner],
                 details: dict[int, _Detail], phase: str) -> None:
        # 改号先全部换成门店内唯一的哨兵号，消除 UNIQUE(store,partner_no)
        # 在互换/批量改号时的瞬时冲突；第二遍再写终态号。
        renumbered = [p for p in partners.values()
                      if not p.deleted and p.pending_no is not None]
        for p in renumbered:
            self.conn.execute(
                "UPDATE partner SET partner_no=? WHERE id=?",
                (f"__renumber_tmp__{p.id}__", p.id))
        for p in renumbered:
            self.conn.execute(
                "UPDATE partner SET store=?, partner_no=?, name=? WHERE id=?",
                (p.store, p.partner_no, p.name, p.id))

        for d in details.values():
            if d.deleted:
                self.conn.execute("DELETE FROM detail WHERE id=?", (d.id,))
            elif d.pending_no is not None:
                # detail 无唯一约束，直接写终态；门店不可变
                self.conn.execute(
                    "UPDATE detail SET partner_no=? WHERE id=?",
                    (d.partner_no, d.id))

        for p in partners.values():
            if p.deleted or p.id >= 0:
                continue
            self.conn.execute(
                "INSERT INTO partner(store, partner_no, name) VALUES(?,?,?)",
                (p.store, p.partner_no, p.name))
        for d in details.values():
            if d.deleted or d.id >= 0:
                continue
            self.conn.execute(
                "INSERT INTO detail(store, partner_no, title) VALUES(?,?,?)",
                (d.store, d.partner_no, d.title))

        if phase == TRIAL:
            self._clear_snapshot_flags(partners, details)

    def _clear_snapshot_flags(
            self, partners: dict[int, _Partner],
            details: dict[int, _Detail]) -> None:
        """违规关系在本笔事务中消失 -> 标记 active=0（清除后不得复活）。"""
        dup_keys, orphan_ids = self._find_violations(partners, details)
        for row in self.conn.execute(
                "SELECT store, partner_no FROM legacy_dup WHERE active=1"):
            if (row["store"], row["partner_no"]) not in dup_keys:
                self.conn.execute(
                    "UPDATE legacy_dup SET active=0 WHERE store=? "
                    "AND partner_no=?", (row["store"], row["partner_no"]))
        for row in self.conn.execute(
                "SELECT detail_id FROM legacy_orphan WHERE active=1"):
            if row["detail_id"] not in orphan_ids:
                self.conn.execute(
                    "UPDATE legacy_orphan SET active=0 WHERE detail_id=?",
                    (row["detail_id"],))

    # ------------------------------------------------------------ 入参校验

    @staticmethod
    def _require_str(body: Any, field: str) -> str:
        if not isinstance(body, dict):
            raise Unavailable("bad_request", "请求体必须是 JSON 对象")
        val = body.get(field)
        if not isinstance(val, str) or not val.strip():
            raise Unavailable("bad_request", f"字段 {field} 必须是非空字符串")
        return val.strip()

    @staticmethod
    def _require_int(body: dict[str, Any], field: str) -> int:
        val = body.get(field)
        if not isinstance(val, int) or isinstance(val, bool):
            raise Unavailable("bad_request", f"字段 {field} 必须是整数")
        return val

    def _get_partner(self, partners: dict[int, _Partner],
                     partner_id: int) -> _Partner:
        p = partners.get(partner_id)
        if p is None or p.deleted:
            raise NotFound(f"合作方 {partner_id} 不存在")
        return p

    def _get_detail(self, details: dict[int, _Detail],
                    detail_id: int) -> _Detail:
        d = details.get(detail_id)
        if d is None or d.deleted:
            raise NotFound(f"明细 {detail_id} 不存在")
        return d

    @staticmethod
    def _next_negative_id(items: dict[int, Any]) -> int:
        # 已落库行是正 id，本事务新建行用负 id；只在负 id 空间内递减
        neg = [k for k in items if k < 0]
        return min(neg) - 1 if neg else -1

    # ------------------------------------------------------------ 读路径

    def list_partners(self, store: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM partner WHERE store=? ORDER BY id", (store,))
        return [dict(r) for r in rows]

    def get_partner_by_store_no(self, store: str,
                                partner_no: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM partner WHERE store=? AND partner_no=?",
            (store, partner_no)).fetchone()
        if row is None:
            raise NotFound(f"门店 {store} 下不存在合作方编号 {partner_no}")
        return dict(row)

    def get_partner_by_global_no(self, partner_no: str) -> dict[str, Any]:
        """全局编号查合作方：仅正式契约启用后开放（试行期编号尚未全局唯一）。"""
        if self._phase() != FORMAL:
            raise Unavailable(
                "global_lookup_not_active",
                "全局编号查询在正式契约启用后才开放，试行期请按门店查询")
        row = self.conn.execute(
            "SELECT * FROM partner WHERE partner_no=? ORDER BY id LIMIT 1",
            (partner_no,)).fetchone()
        if row is None:
            raise NotFound(f"不存在全局编号 {partner_no}")
        return dict(row)

    def list_details(self, store: str,
                     partner_no: str | None = None) -> list[dict[str, Any]]:
        if partner_no is not None:
            rows = self.conn.execute(
                "SELECT * FROM detail WHERE store=? AND partner_no=? "
                "ORDER BY id", (store, partner_no))
        else:
            rows = self.conn.execute(
                "SELECT * FROM detail WHERE store=? ORDER BY id", (store,))
        return [dict(r) for r in rows]

    def get_detail(self, store: str, detail_id: int) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM detail WHERE id=? AND store=?",
            (detail_id, store)).fetchone()  # 明细始终按原门店隔离
        if row is None:
            raise NotFound(f"门店 {store} 下不存在明细 {detail_id}")
        return dict(row)

    # ------------------------------------------------------------ 正常业务写

    def create_partner(self, body: dict[str, Any]) -> dict[str, Any]:
        store = self._require_str(body, "store")
        partner_no = self._require_str(body, "partner_no")
        name = self._require_str(body, "name")

        def fn(partners: dict[int, _Partner],
               details: dict[int, _Detail]) -> None:
            # 不在此处按中间态查重：是否合法一律看整笔变更后的终态
            # （同一请求里互换编号时，中间态必然短暂撞号）。
            nid = self._next_negative_id(partners)
            partners[nid] = _Partner(nid, store, partner_no, name)

        self._mutate(fn)
        return self.get_partner_by_store_no(store, partner_no)

    def renumber_partner(self, partner_id: int,
                         body: dict[str, Any]) -> dict[str, Any]:
        new_no = self._require_str(body, "partner_no")

        def fn(partners: dict[int, _Partner],
               details: dict[int, _Detail]) -> None:
            p = self._get_partner(partners, partner_id)
            # 终态合法性由 _validate 统一判断，DB 唯一键兜底
            p.partner_no, p.pending_no = new_no, new_no

        self._mutate(fn)
        return dict(self.conn.execute(
            "SELECT * FROM partner WHERE id=?", (partner_id,)).fetchone())

    def delete_partner(self, partner_id: int) -> None:
        def fn(partners: dict[int, _Partner],
               details: dict[int, _Detail]) -> None:
            self._get_partner(partners, partner_id)
            # 财务留痕保护：登记过预付款或作为应付收款人的合作方不能物理删除，
            # 否则付款归属与抵扣链会失去引用。
            if self.conn.execute(
                    "SELECT 1 FROM prepayment WHERE partner_id=? LIMIT 1",
                    (partner_id,)).fetchone() is not None:
                raise Conflict(
                    "partner_in_use",
                    f"合作方 {partner_id} 已登记预付款，不能删除")
            if self.conn.execute(
                    "SELECT 1 FROM payable WHERE payee_partner_id=? LIMIT 1",
                    (partner_id,)).fetchone() is not None:
                raise Conflict(
                    "partner_in_use",
                    f"合作方 {partner_id} 已被应付认定为收款人，不能删除")
            partners[partner_id].deleted = True
        self._mutate(fn)

    def create_detail(self, body: dict[str, Any]) -> dict[str, Any]:
        store = self._require_str(body, "store")
        partner_no = self._require_str(body, "partner_no")
        title = self._require_str(body, "title")

        def fn(partners: dict[int, _Partner],
               details: dict[int, _Detail]) -> None:
            nid = self._next_negative_id(details)
            details[nid] = _Detail(nid, store, partner_no, title)

        self._mutate(fn)
        row = self.conn.execute(
            "SELECT * FROM detail WHERE store=? ORDER BY id DESC LIMIT 1",
            (store,)).fetchone()
        return dict(row)

    def re_reference_detail(self, detail_id: int,
                            body: dict[str, Any]) -> dict[str, Any]:
        partner_no = self._require_str(body, "partner_no")

        def fn(partners: dict[int, _Partner],
               details: dict[int, _Detail]) -> None:
            d = self._get_detail(details, detail_id)
            d.partner_no, d.pending_no = partner_no, partner_no

        self._mutate(fn)
        return dict(self.conn.execute(
            "SELECT * FROM detail WHERE id=?", (detail_id,)).fetchone())

    def delete_detail(self, detail_id: int) -> None:
        def fn(partners: dict[int, _Partner],
               details: dict[int, _Detail]) -> None:
            self._get_detail(details, detail_id)
            # 已登记应付的明细是付款流程的事实凭据，不允许删除
            if self.conn.execute(
                    "SELECT 1 FROM payable WHERE detail_id=? LIMIT 1",
                    (detail_id,)).fetchone() is not None:
                raise Conflict(
                    "detail_in_use",
                    f"明细 {detail_id} 已登记应付，不能删除")
            details[detail_id].deleted = True
        self._mutate(fn)

    def apply_change_set(self, body: dict[str, Any]) -> dict[str, Any]:
        """整笔变更：同一请求里批量改合作方编号、改明细引用（也可含新建）。

        按整笔变更后的事实统一校验，中途任一步的暂时冲突都不报错；
        终态不合法则整笔回滚。
        """
        if not isinstance(body, dict):
            raise Unavailable("bad_request", "请求体必须是 JSON 对象")
        partner_creates = body.get("partner_creates", [])
        partner_renumbers = body.get("partner_renumbers", [])
        detail_creates = body.get("detail_creates", [])
        detail_references = body.get("detail_references", [])
        for name, val in (("partner_creates", partner_creates),
                          ("partner_renumbers", partner_renumbers),
                          ("detail_creates", detail_creates),
                          ("detail_references", detail_references)):
            if not isinstance(val, list):
                raise Unavailable("bad_request", f"字段 {name} 必须是数组")

        def fn(partners: dict[int, _Partner],
               details: dict[int, _Detail]) -> None:
            for item in partner_creates:
                store = self._require_str(item, "store")
                no = self._require_str(item, "partner_no")
                name = self._require_str(item, "name")
                # 不按中间态查重，统一看终态
                nid = self._next_negative_id(partners)
                partners[nid] = _Partner(nid, store, no, name)

            for item in partner_renumbers:
                pid = self._require_int(item, "id")
                new_no = self._require_str(item, "partner_no")
                p = self._get_partner(partners, pid)
                p.partner_no, p.pending_no = new_no, new_no

            for item in detail_creates:
                store = self._require_str(item, "store")
                no = self._require_str(item, "partner_no")
                title = self._require_str(item, "title")
                nid = self._next_negative_id(details)
                details[nid] = _Detail(nid, store, no, title)

            for item in detail_references:
                did = self._require_int(item, "id")
                new_no = self._require_str(item, "partner_no")
                d = self._get_detail(details, did)
                d.partner_no, d.pending_no = new_no, new_no

        self._mutate(fn)
        partners, details = self._load()
        return {"status": "applied",
                "partners": [p.to_dict() for p in partners.values()],
                "details": [d.to_dict() for d in details.values()]}

    # ------------------------------------------------------------ 切换管理

    def seed_legacy(self, body: dict[str, Any]) -> dict[str, Any]:
        """种子载入切换前的旧数据，仅 LEGACY 阶段可用，整表替换。"""
        if not isinstance(body, dict):
            raise Unavailable("bad_request", "请求体必须是 JSON 对象")
        partners_in = body.get("partners", [])
        details_in = body.get("details", [])
        if not isinstance(partners_in, list) or not isinstance(details_in, list):
            raise Unavailable("bad_request", "partners/details 必须是数组")

        with self._lock:
            if self._phase() != LEGACY:
                raise Unavailable(
                    "seed_not_allowed",
                    "种子载入仅在切换开始前（LEGACY）可用")
            with self.conn:
                self.conn.execute("DELETE FROM detail")
                self.conn.execute("DELETE FROM partner")
                self.conn.execute("DELETE FROM legacy_dup")
                self.conn.execute("DELETE FROM legacy_orphan")
                for item in partners_in:
                    self.conn.execute(
                        "INSERT INTO partner(store, partner_no, name) "
                        "VALUES(?,?,?)",
                        (self._require_str(item, "store"),
                         self._require_str(item, "partner_no"),
                         self._require_str(item, "name")))
                for item in details_in:
                    self.conn.execute(
                        "INSERT INTO detail(store, partner_no, title) "
                        "VALUES(?,?,?)",
                        (self._require_str(item, "store"),
                         self._require_str(item, "partner_no"),
                         self._require_str(item, "title")))
        return {"status": "seeded",
                "partners": len(partners_in),
                "details": len(details_in)}

    def start_trial(self) -> dict[str, Any]:
        """LEGACY -> TRIAL：冻结当前全部违规关系，只冻结具体参与者。"""
        with self._lock:
            if self._phase() != LEGACY:
                raise Unavailable(
                    "invalid_phase",
                    f"当前阶段 {self._phase()} 不能开始试行")
            partners, details = self._load()
            dup_keys, orphan_ids = self._find_violations(partners, details)
            with self.conn:
                for store, no in sorted(dup_keys):
                    self.conn.execute(
                        "INSERT INTO legacy_dup(store, partner_no, active) "
                        "VALUES(?,?,1)", (store, no))
                for did in sorted(orphan_ids):
                    self.conn.execute(
                        "INSERT INTO legacy_orphan(detail_id, active) "
                        "VALUES(?,1)", (did,))
                self.conn.execute(
                    "UPDATE meta SET phase='TRIAL' WHERE id=1")
            return {
                "status": "trial_started",
                "frozen_duplicates": [
                    {"store": s, "partner_no": n}
                    for s, n in sorted(dup_keys)],
                "frozen_orphans": sorted(orphan_ids),
            }

    def activate(self) -> dict[str, Any]:
        """TRIAL -> FORMAL：仍有未清除的旧关系则拒绝。

        与业务写入共用同一把写锁，两边不可能用不同规则认定同一笔成功。
        """
        with self._lock:
            phase = self._phase()
            if phase != TRIAL:
                raise Unavailable(
                    "invalid_phase",
                    f"当前阶段 {phase} 不能启用正式契约（需先处于 TRIAL）")
            partners, details = self._load()
            dup_keys, orphan_ids = self._find_violations(partners, details)
            if dup_keys or orphan_ids:
                raise Conflict(
                    "outstanding_violations",
                    "仍有旧违规关系未清理，不能启用正式契约",
                    [{"type": "duplicate_partner_no",
                      "store": s, "partner_no": n}
                     for s, n in sorted(dup_keys)]
                    + [{"type": "orphan_detail", "detail_id": i}
                       for i in sorted(orphan_ids)])
            with self.conn:
                self.conn.execute(
                    "UPDATE meta SET phase='FORMAL' WHERE id=1")
            return {"status": "activated"}

    def violations_overview(self) -> dict[str, Any]:
        """解释还剩哪些旧关系阻碍正式启用。"""
        phase = self._phase()
        partners, details = self._load()
        dup_keys, orphan_ids = self._find_violations(partners, details)
        snap_dup, snap_orphan = self._snapshot()

        active_dups = [{"store": s, "partner_no": n,
                        "frozen": (s, n) in snap_dup}
                       for s, n in sorted(dup_keys)]
        active_orphans = [{"detail_id": i, "frozen": i in snap_orphan}
                          for i in sorted(orphan_ids)]
        cleared = sum(1 for v in snap_dup.values() if v == 0) + \
            sum(1 for v in snap_orphan.values() if v == 0)
        return {
            "phase": phase,
            "outstanding_duplicates": active_dups,
            "outstanding_orphan_details": active_orphans,
            "cleared_legacy_relationships": cleared,
            "can_activate": phase == TRIAL
            and not dup_keys and not orphan_ids,
        }
