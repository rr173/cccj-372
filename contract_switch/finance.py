"""财务付款流程领域服务。

入口（均在合作方编号正式启用 FORMAL 之后开放）：

1. 登记
   - register_payable：按明细 ID 登记应付（正整数分），收款人按首次登记瞬间
     该明细实际引用的本店合作方做快照；此后改号、复用旧编号、改明细引用都
     不能改变归属。原样重送返回原记录，输入改变报冲突。
   - register_prepayment：按到账单号 + 合作方 ID 登记可抵扣预付款，同样
     幂等/冲突语义。

2. 批次
   - create_batch：自定批次号 + 一组应付明细 ID。整批只接收当前未结清且未
     在途的明细；同一收款人的明细按 ID 升序、预付款按登记先后抵扣。完全
     抵扣的明细当场结清；仍欠银行的部分生成带唯一流水号的付款指令。
   - 同批次号原样重送返回原批次，明细集合改变报冲突；任一条不合格整批失败，
     不占用任何预付款额度，也不留部分指令。

3. 银行回传
   - bank_callback：可单条也可批量，可乱序、分次。指令在途期间其预付款份额
     保持 HELD 不可用；SUCCESS 才正式抵扣并结清应付，REJECTED 仅释放占用、
     明细恢复可入新批次。相同结果重复送达不再入账；相反结果或未知流水整次
     拒绝、零副作用。

所有写操作与合作方服务共用同一把进程锁，并在单个 SQLite 事务内完成；
可用/在途/已抵扣金额全部从 prepayment_allocation 行级状态派生，杜绝双写漂移。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import Conflict, NotFound, Unavailable

OPEN, IN_FLIGHT, SETTLED = "OPEN", "IN_FLIGHT", "SETTLED"
PENDING, SUCCESS, REJECTED = "PENDING", "SUCCESS", "REJECTED"
HELD, DEDUCTED, RELEASED = "HELD", "DEDUCTED", "RELEASED"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class FinanceService:
    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock,
                 bank_dir: str | Path = "./data/bank"):
        self.conn = conn
        self._lock = lock
        self.bank_dir = Path(bank_dir)

    # ------------------------------------------------------------ 校验工具

    def _phase(self) -> str:
        return self.conn.execute(
            "SELECT phase FROM meta WHERE id=1").fetchone()["phase"]

    def _require_formal(self) -> None:
        if self._phase() != "FORMAL":
            raise Unavailable(
                "finance_not_active",
                "财务付款流程在合作方编号正式启用（FORMAL）后才开放")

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

    def _require_cents(self, body: dict[str, Any], field: str) -> int:
        amount = self._require_int(body, field)
        if amount <= 0:
            raise Unavailable(
                "invalid_amount", f"字段 {field} 必须是正整数分（> 0）")
        return amount

    @staticmethod
    def _fingerprint(parts: list[Any]) -> str:
        return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))

    # ------------------------------------------------------------ 登记：应付

    def register_payable(self, body: dict[str, Any]) -> dict[str, Any]:
        self._require_formal()
        detail_id = self._require_int(body, "detail_id")
        amount = self._require_cents(body, "amount")

        with self._lock:
            existing = self.conn.execute(
                "SELECT * FROM payable WHERE detail_id=?",
                (detail_id,)).fetchone()
            if existing is not None:
                # 原样重送幂等返回；同一明细金额改变即冲突
                fp = self._fingerprint([detail_id, amount])
                if existing["fingerprint"] != fp:
                    raise Conflict(
                        "payable_input_conflict",
                        f"明细 {detail_id} 已登记应付，金额不能改变",
                        [{"detail_id": detail_id,
                          "registered_amount": existing["amount"],
                          "requested_amount": amount}])
                view = self._payable_view(existing)
                view["created"] = False
                return view

            detail = self.conn.execute(
                "SELECT * FROM detail WHERE id=?", (detail_id,)).fetchone()
            if detail is None:
                raise NotFound(f"明细 {detail_id} 不存在")
            # 收款人认定：首次登记瞬间该明细实际引用的本店合作方
            partner = self.conn.execute(
                "SELECT * FROM partner WHERE store=? AND partner_no=?",
                (detail["store"], detail["partner_no"])).fetchone()
            if partner is None:
                raise Conflict(
                    "payee_unresolved",
                    f"明细 {detail_id} 未引用本门店存在的合作方，"
                    "无法认定收款人")

            fp = self._fingerprint([detail_id, amount])
            with self.conn:
                cur = self.conn.execute(
                    "INSERT INTO payable(detail_id, amount, payee_partner_id,"
                    " payee_store, payee_partner_no, payee_name, status,"
                    " fingerprint, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (detail_id, amount, partner["id"], partner["store"],
                     partner["partner_no"], partner["name"], OPEN, fp, _now()))
                row = self.conn.execute(
                    "SELECT * FROM payable WHERE id=?", (cur.lastrowid,)).fetchone()
            view = self._payable_view(row)
            view["created"] = True
            return view

    # ------------------------------------------------------------ 登记：预付款

    def register_prepayment(self, body: dict[str, Any]) -> dict[str, Any]:
        self._require_formal()
        bill_no = self._require_str(body, "bill_no")
        partner_id = self._require_int(body, "partner_id")
        amount = self._require_cents(body, "amount")

        with self._lock:
            existing = self.conn.execute(
                "SELECT * FROM prepayment WHERE bill_no=?",
                (bill_no,)).fetchone()
            if existing is not None:
                fp = self._fingerprint([bill_no, partner_id, amount])
                if existing["fingerprint"] != fp:
                    raise Conflict(
                        "prepayment_input_conflict",
                        f"到账单号 {bill_no} 已登记，输入不能改变",
                        [{"bill_no": bill_no,
                          "registered_partner_id": existing["partner_id"],
                          "registered_amount": existing["amount"],
                          "requested_partner_id": partner_id,
                          "requested_amount": amount}])
                view = self._prepayment_view(existing)
                view["created"] = False
                return view

            partner = self.conn.execute(
                "SELECT * FROM partner WHERE id=?", (partner_id,)).fetchone()
            if partner is None:
                raise NotFound(f"合作方 {partner_id} 不存在")

            fp = self._fingerprint([bill_no, partner_id, amount])
            with self.conn:
                cur = self.conn.execute(
                    "INSERT INTO prepayment(bill_no, partner_id, amount,"
                    " fingerprint, created_at) VALUES(?,?,?,?,?)",
                    (bill_no, partner_id, amount, fp, _now()))
                row = self.conn.execute(
                    "SELECT * FROM prepayment WHERE id=?",
                    (cur.lastrowid,)).fetchone()
            view = self._prepayment_view(row)
            view["created"] = True
            return view

    # ------------------------------------------------------------ 批次生成

    def create_batch(self, body: dict[str, Any]) -> dict[str, Any]:
        self._require_formal()
        batch_no = self._require_str(body, "batch_no")
        raw_ids = body.get("detail_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise Unavailable(
                "bad_request", "字段 detail_ids 必须是非空数组")
        if any(not isinstance(x, int) or isinstance(x, bool) or x <= 0
               for x in raw_ids):
            raise Unavailable(
                "bad_request", "detail_ids 必须是正整数明细 ID")
        if len(set(raw_ids)) != len(raw_ids):
            raise Unavailable("bad_request", "detail_ids 不能有重复明细")
        detail_ids = sorted(raw_ids)
        fp = self._fingerprint([batch_no, detail_ids])

        with self._lock:
            existing = self.conn.execute(
                "SELECT * FROM payment_batch WHERE batch_no=?",
                (batch_no,)).fetchone()
            if existing is not None:
                # 同批次号原样重送 -> 原批次；另一组明细 -> 冲突
                if existing["fingerprint"] != fp:
                    raise Conflict(
                        "batch_input_conflict",
                        f"批次号 {batch_no} 已用于另一组明细")
                view = self.get_batch(batch_no)
                view["created"] = False
                return view

            # ---- 整批预校验：任一不合格整批拒绝，不留任何占用 ----
            payables: list[sqlite3.Row] = []
            problems: list[dict[str, Any]] = []
            for did in detail_ids:
                row = self.conn.execute(
                    "SELECT * FROM payable WHERE detail_id=?",
                    (did,)).fetchone()
                if row is None:
                    problems.append({"detail_id": did,
                                     "reason": "payable_not_registered"})
                elif row["status"] != OPEN:
                    problems.append(
                        {"detail_id": did, "reason": "not_open",
                         "status": row["status"]})
                else:
                    payables.append(row)
            if problems:
                raise Conflict(
                    "batch_rejected",
                    "整批只接收当前未结清且未在途的已登记应付", problems)

            now = _now()
            # 同一收款人的明细按 ID 升序；收款人之间按合作方 ID 定序，保证可复跑
            payables.sort(key=lambda r: (r["payee_partner_id"],
                                         r["detail_id"]))

            # 预付款按登记先后（id 升序）使用，按收款人隔离
            prepay_rows = self.conn.execute(
                "SELECT * FROM prepayment ORDER BY id").fetchall()
            # 可用余额 = 登记额 - HELD - DEDUCTED（RELEASED 已恢复可用）
            remaining: dict[int, int] = {}
            for p in prepay_rows:
                used = self.conn.execute(
                    "SELECT COALESCE(SUM(amount),0) AS s "
                    "FROM prepayment_allocation WHERE prepayment_id=? "
                    "AND status IN (?,?)", (p["id"], HELD, DEDUCTED)
                ).fetchone()["s"]
                remaining[p["id"]] = p["amount"] - used
            prepay_by_payee: dict[int, list[sqlite3.Row]] = {}
            for p in prepay_rows:
                prepay_by_payee.setdefault(p["partner_id"], []).append(p)

            # 内存里先算完整抵扣方案，任何阶段失败都还没写库
            plan: list[dict[str, Any]] = []
            for pay in payables:
                need = pay["amount"]
                allocs: list[tuple[sqlite3.Row, int]] = []
                for pre in prepay_by_payee.get(pay["payee_partner_id"], []):
                    avail = remaining.get(pre["id"], 0)
                    if avail <= 0 or need <= 0:
                        continue
                    take = min(avail, need)
                    allocs.append((pre, take))
                    remaining[pre["id"]] = avail - take
                    need -= take
                    if need == 0:
                        break
                plan.append({"payable": pay, "allocs": allocs,
                             "bank_amount": need})

            # ---- 单事务落库：批次、抵扣占用/结清、付款指令 ----
            try:
                with self.conn:
                    bc = self.conn.execute(
                        "INSERT INTO payment_batch(batch_no, status,"
                        " fingerprint, created_at) VALUES(?,?,?,?)",
                        (batch_no, OPEN, fp, now))
                    batch_id = bc.lastrowid

                    for seq, item in enumerate(plan, start=1):
                        pay = item["payable"]
                        self.conn.execute(
                            "INSERT INTO batch_payable(batch_id, payable_id,"
                            " seq) VALUES(?,?,?)",
                            (batch_id, pay["id"], seq))
                        fully_settled = item["bank_amount"] == 0
                        for pre, take in item["allocs"]:
                            # 当场结清的抵扣直接 DEDUCTED；仍有银行欠款的份额
                            # 先 HELD，随付款指令在途，成功才转 DEDUCTED
                            self.conn.execute(
                                "INSERT INTO prepayment_allocation"
                                "(prepayment_id, payable_id, batch_id,"
                                " amount, status, created_at)"
                                " VALUES(?,?,?,?,?,?)",
                                (pre["id"], pay["id"], batch_id, take,
                                 DEDUCTED if fully_settled else HELD, now))
                        if fully_settled:
                            self.conn.execute(
                                "UPDATE payable SET status=? WHERE id=?",
                                (SETTLED, pay["id"]))
                        else:
                            self.conn.execute(
                                "UPDATE payable SET status=? WHERE id=?",
                                (IN_FLIGHT, pay["id"]))
                            ic = self.conn.execute(
                                "INSERT INTO payment_instruction(serial,"
                                " batch_id, payable_id, amount, status,"
                                " created_at, result_at)"
                                " VALUES(?,?,?,?,?,?,?)",
                                ("__pending__", batch_id, pay["id"],
                                 item["bank_amount"], PENDING, now, None))
                            instr_id = ic.lastrowid
                            serial = f"PAY-{instr_id:010d}"
                            self.conn.execute(
                                "UPDATE payment_instruction SET serial=? "
                                "WHERE id=?", (serial, instr_id))
            except sqlite3.IntegrityError as exc:  # 并发下同批次号等兜底
                raise Conflict("integrity_error", str(exc)) from exc

            # 整批都被预付款足额抵扣、没有任何在途指令时，批次当场结清
            self._maybe_close_batches()
            view = self.get_batch(batch_no)
            view["created"] = True
            self._write_bank_request(view)
            return view

    # ------------------------------------------------------------ 银行回传

    def bank_callback(self, body: dict[str, Any]) -> dict[str, Any]:
        """银行回传：单条 {serial,result} 或批量 {results:[...]}。

        先整批校验（未知流水、相反结果），全部合法才在一个事务里入账；
        相同结果重复送达视为幂等重放，不重复入账。
        """
        if not isinstance(body, dict):
            raise Unavailable("bad_request", "请求体必须是 JSON 对象")
        items: list[dict[str, Any]]
        if "results" in body:
            items = body["results"]
            if not isinstance(items, list) or not items:
                raise Unavailable(
                    "bad_request", "字段 results 必须是非空数组")
        else:
            items = [body]

        parsed: list[tuple[str, str]] = []
        for item in items:
            if not isinstance(item, dict):
                raise Unavailable("bad_request", "每条回传必须是 JSON 对象")
            serial = item.get("serial")
            result = item.get("result")
            if not isinstance(serial, str) or not serial.strip():
                raise Unavailable("bad_request", "字段 serial 必须是非空字符串")
            if result not in (SUCCESS, REJECTED):
                raise Unavailable(
                    "bad_request", "字段 result 只能是 SUCCESS 或 REJECTED")
            parsed.append((serial.strip(), result))

        with self._lock:
            # ---- 整批预校验：任一非法则整次拒绝、零副作用 ----
            checked: list[tuple[sqlite3.Row, str]] = []
            for serial, result in parsed:
                instr = self.conn.execute(
                    "SELECT * FROM payment_instruction WHERE serial=?",
                    (serial,)).fetchone()
                if instr is None:
                    raise NotFound(f"未知付款流水号 {serial}")
                if instr["status"] != PENDING and instr["status"] != result:
                    # 已有相反的终态结果 -> 拒绝，旧流水不能改写新事实
                    raise Conflict(
                        "instruction_result_conflict",
                        f"流水 {serial} 已记录 {instr['status']}，"
                        f"不能再记 {result}",
                        [{"serial": serial,
                          "recorded": instr["status"],
                          "requested": result}])
                checked.append((instr, result))

            applied: list[dict[str, Any]] = []
            now = _now()
            with self.conn:
                for instr, result in checked:
                    if instr["status"] == result:
                        # 相同结果重复送达：不再入账
                        applied.append({"serial": instr["serial"],
                                        "result": result,
                                        "effect": "duplicate_ignored"})
                        continue
                    if result == SUCCESS:
                        # HELD 份额正式抵扣，对应应付结清
                        self.conn.execute(
                            "UPDATE prepayment_allocation SET status=? "
                            "WHERE payable_id=? AND status=?",
                            (DEDUCTED, instr["payable_id"], HELD))
                        self.conn.execute(
                            "UPDATE payable SET status=? WHERE id=?",
                            (SETTLED, instr["payable_id"]))
                    else:  # REJECTED：仅释放占用，明细恢复 OPEN 可入新批次
                        self.conn.execute(
                            "UPDATE prepayment_allocation SET status=? "
                            "WHERE payable_id=? AND status=?",
                            (RELEASED, instr["payable_id"], HELD))
                        self.conn.execute(
                            "UPDATE payable SET status=? WHERE id=?",
                            (OPEN, instr["payable_id"]))
                    self.conn.execute(
                        "UPDATE payment_instruction SET status=?, result_at=? "
                        "WHERE id=?", (result, now, instr["id"]))
                    applied.append({"serial": instr["serial"],
                                    "result": result,
                                    "effect": "applied"})

            self._maybe_close_batches()
            return {"status": "accepted", "results": applied}

    def _maybe_close_batches(self) -> None:
        """批次内所有指令都有终态后把批次标记为 SETTLED（纯派生维护）。"""
        with self.conn:
            rows = self.conn.execute(
                "SELECT b.id FROM payment_batch b WHERE b.status=? "
                "AND NOT EXISTS (SELECT 1 FROM payment_instruction i "
                "WHERE i.batch_id=b.id AND i.status=?)",
                (OPEN, PENDING)).fetchall()
            for r in rows:
                self.conn.execute(
                    "UPDATE payment_batch SET status=? WHERE id=?",
                    (SETTLED, r["id"]))

    # ------------------------------------------------------------ 银行 JSON 演示

    def _bank_file(self, batch_no: str) -> Path:
        return self.bank_dir / f"bank_request_{batch_no}.json"

    def _write_bank_request(self, batch_view: dict[str, Any]) -> None:
        """本地演示：把发给银行的付款指令落成 JSON 文件（尽力写，不影响主流程）。"""
        instructions = [i for i in batch_view["instructions"]
                        if i["status"] == PENDING]
        if not instructions:
            return
        payload = {
            "type": "bank_payment_request",
            "batch_no": batch_view["batch_no"],
            "generated_at": _now(),
            "instructions": [
                {"serial": i["serial"],
                 "payee": i["payee"],
                 "amount_cents": i["amount_cents"]}
                for i in instructions],
        }
        self.bank_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._bank_file(batch_view["batch_no"]).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except OSError:
            # 演示文件落盘失败不应影响已提交的批次；GET 接口仍可从库内重建
            pass

    def bank_request(self, batch_no: str) -> dict[str, Any]:
        """取回某批次发给银行的 JSON 请求（按库内指令重建，可重复取回同一份）。"""
        batch_view = self.get_batch(batch_no)
        path = self._bank_file(batch_no)
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        # 文件被删也不影响：从数据库重建
        return {
            "type": "bank_payment_request",
            "batch_no": batch_no,
            "generated_at": batch_view["created_at"],
            "instructions": [
                {"serial": i["serial"], "payee": i["payee"],
                 "amount_cents": i["amount_cents"]}
                for i in batch_view["instructions"]],
        }

    # ------------------------------------------------------------ 查询

    def _payable_view(self, row: sqlite3.Row) -> dict[str, Any]:
        held = self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM prepayment_allocation "
            "WHERE payable_id=? AND status=?", (row["id"], HELD)
        ).fetchone()["s"]
        deducted = self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM prepayment_allocation "
            "WHERE payable_id=? AND status=?", (row["id"], DEDUCTED)
        ).fetchone()["s"]
        return {
            "payable_id": row["id"],
            "detail_id": row["detail_id"],
            "amount_cents": row["amount"],
            "status": row["status"],
            "payee": {"partner_id": row["payee_partner_id"],
                      "store": row["payee_store"],
                      "partner_no": row["payee_partner_no"],
                      "name": row["payee_name"]},
            "held_prepayment_cents": held,
            "deducted_prepayment_cents": deducted,
            "bank_due_cents": row["amount"] - held - deducted,
            "created_at": row["created_at"],
        }

    def list_payables(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM payable ORDER BY id").fetchall()
        return [self._payable_view(r) for r in rows]

    def _prepayment_view(self, row: sqlite3.Row) -> dict[str, Any]:
        held = self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM prepayment_allocation "
            "WHERE prepayment_id=? AND status=?", (row["id"], HELD)
        ).fetchone()["s"]
        deducted = self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM prepayment_allocation "
            "WHERE prepayment_id=? AND status=?", (row["id"], DEDUCTED)
        ).fetchone()["s"]
        partner = self.conn.execute(
            "SELECT store, partner_no, name FROM partner WHERE id=?",
            (row["partner_id"],)).fetchone()
        return {
            "prepayment_id": row["id"],
            "bill_no": row["bill_no"],
            "partner_id": row["partner_id"],
            "partner": ({"store": partner["store"],
                         "partner_no": partner["partner_no"],
                         "name": partner["name"]}
                        if partner is not None else None),
            "amount_cents": row["amount"],
            "available_cents": row["amount"] - held - deducted,
            "in_flight_cents": held,
            "deducted_cents": deducted,
            "created_at": row["created_at"],
        }

    def list_prepayments(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM prepayment ORDER BY id").fetchall()
        return [self._prepayment_view(r) for r in rows]

    def get_prepayment(self, bill_no: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM prepayment WHERE bill_no=?",
            (bill_no,)).fetchone()
        if row is None:
            raise NotFound(f"到账单号 {bill_no} 没有预付款登记")
        return self._prepayment_view(row)

    def get_batch(self, batch_no: str) -> dict[str, Any]:
        batch = self.conn.execute(
            "SELECT * FROM payment_batch WHERE batch_no=?",
            (batch_no,)).fetchone()
        if batch is None:
            raise NotFound(f"批次 {batch_no} 不存在")
        batch_id = batch["id"]

        items: list[dict[str, Any]] = []
        bp_rows = self.conn.execute(
            "SELECT * FROM batch_payable WHERE batch_id=? ORDER BY seq",
            (batch_id,)).fetchall()
        for bp in bp_rows:
            pay = self.conn.execute(
                "SELECT * FROM payable WHERE id=?",
                (bp["payable_id"],)).fetchone()
            alloc_rows = self.conn.execute(
                "SELECT a.*, pr.bill_no FROM prepayment_allocation a "
                "JOIN prepayment pr ON pr.id=a.prepayment_id "
                "WHERE a.payable_id=? AND a.batch_id=? ORDER BY a.id",
                (pay["id"], batch_id)).fetchall()
            sources = [
                {"allocation_id": a["id"],
                 "bill_no": a["bill_no"],
                 "prepayment_id": a["prepayment_id"],
                 "amount_cents": a["amount"],
                 "status": a["status"]}
                for a in alloc_rows]
            instr = self.conn.execute(
                "SELECT * FROM payment_instruction WHERE payable_id=? "
                "AND batch_id=?", (pay["id"], batch_id)).fetchone()
            items.append({
                "seq": bp["seq"],
                "payable": self._payable_view(pay),
                "deduction_sources": sources,
                "bank_due_cents": instr["amount"] if instr else 0,
                "instruction": (None if instr is None else {
                    "serial": instr["serial"],
                    "amount_cents": instr["amount"],
                    "status": instr["status"],
                    "result_at": instr["result_at"],
                }),
            })

        instructions = []
        for instr in self.conn.execute(
                "SELECT * FROM payment_instruction WHERE batch_id=? "
                "ORDER BY id", (batch_id,)).fetchall():
            pay = self.conn.execute(
                "SELECT payee_store, payee_partner_no, payee_name "
                "FROM payable WHERE id=?",
                (instr["payable_id"],)).fetchone()
            instructions.append({
                "serial": instr["serial"],
                "amount_cents": instr["amount"],
                "status": instr["status"],
                "result_at": instr["result_at"],
                "payee": {"store": pay["payee_store"],
                          "partner_no": pay["payee_partner_no"],
                          "name": pay["payee_name"]},
            })

        return {
            "batch_no": batch["batch_no"],
            "status": batch["status"],
            "created_at": batch["created_at"],
            "items": items,
            "instructions": instructions,
        }
