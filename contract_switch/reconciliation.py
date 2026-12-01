"""单账户银行对账领域服务。

把银行实际出入账流水与现有付款指令（payment_instruction）逐笔核对，
支持财务按"对账日"封存每天的核对结果，并在后续工作日继续处理差额。

核心概念与规则
--------------
1. 对账日 recon_day：财务登记银行给出的期初/期末余额，再录入当日银行流水。
   同一时刻至多一个 OPEN 日；封账（SEALED）后才能开更晚日期，且新一期初
   必须等于上一封账日的银行实报期末（closing_cents）。
2. 银行流水 recon_flow：bank_serial 全账户唯一，类型
   - DEBIT   付款扣款，金额为正整数分，资金流出；
   - REFUND  原扣款退款，金额为正整数分，必须引用一笔已存在的 DEBIT，
             累计退款不得超过原扣款金额；
   - OTHER   其他收支，amount_cents 为带符号整数（正=收入/负=支出），
             只参与余额勾稽。
   余额勾稽：opening + Σ signed(flow) == closing_reported 才允许封账。
   算术配平后，未认领扣款、未核实指令与回执/实扣差异仍原样留在当日结果中。
3. 认领 recon_claim / recon_allocation：财务把一笔或多笔扣款的指定金额
   分认给已存在的付款指令。一笔指令可被多笔扣款分次覆盖（分次扣），
   一笔扣款也可拆分给多条指令（合扣再分摊）。每条分摊同时受两个上限约束：
   - 付款指令原银行应付金额：当前有效分摊合计不得超过 instruction.amount
     （即指令未核实金额 unverified = amount - 有效分摊）；
   - 银行扣款尚可认领金额：当前未认领池
     unclaimed = debit.amount - 累计退款 - 有效分摊。
   一次认领提交多条分摊时整组预校验、单事务生效，任一不合格整组拒绝。
4. 退款冲回顺序：退款先冲掉原扣款尚未认领的池；不足部分按认领生效的反序
   冲掉仍有效的分摊（认领 id 倒序；同次认领按 line_seq 倒序）。被冲掉的
   金额重新成为相应付款指令的未核实金额，并落 recon_reversal 冲回记录。
5. 撤回 recon_withdrawal：财务撤回一次认领，只反转该次认领当前仍有效的
   分摊（已被退款冲掉的部分不重复处理），金额重新可认领。
6. 幂等：银行流水号、认领编号、撤回编号原样重送只返回原结果；内容改变报
   409 冲突。
7. 封账快照：封账时把当时完整报告（余额、当日认领/冲回、所有已录扣款的
   未认领额、所有已发指令的未核实额与三类回执差异）序列化为 JSON 落库；
   已封账日查询永远返回该快照，晚到回执/退款/纠正只影响后续开放日与全局
   当前事实，不改原结果。
8. 对账只读付款指令与回执状态，绝不写回 payment_instruction / payable。

所有写操作与合作方、付款服务共用同一把 RLock 与同一个 SQLite 连接，
在单个事务内完成；并发操作对应某个一致的先后顺序，状态全部落库可重启续办。
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import date, datetime
from typing import Any

from .errors import Conflict, NotFound, Unavailable

DAY_OPEN, DAY_SEALED = "OPEN", "SEALED"
F_DEBIT, F_REFUND, F_OTHER = "DEBIT", "REFUND", "OTHER"
ALLOC_EFFECTIVE, ALLOC_REVERSED = "EFFECTIVE", "REVERSED"
REV_REFUND, REV_WITHDRAW = "REFUND_CLAWBACK", "WITHDRAW"

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _fingerprint(parts: list[Any]) -> str:
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


class ReconService:
    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock):
        self.conn = conn
        self._lock = lock

    # ------------------------------------------------------------ 基础校验

    def _phase(self) -> str:
        return self.conn.execute(
            "SELECT phase FROM meta WHERE id=1").fetchone()["phase"]

    def _require_formal(self) -> None:
        if self._phase() != "FORMAL":
            raise Unavailable(
                "finance_not_active",
                "银行对账流程在合作方编号正式启用（FORMAL）后才开放")

    @staticmethod
    def _require_str(body: dict[str, Any], field: str) -> str:
        if not isinstance(body, dict):
            raise Unavailable("bad_request", "请求体必须是 JSON 对象")
        val = body.get(field)
        if not isinstance(val, str) or not val.strip():
            raise Unavailable("bad_request",
                              f"字段 {field} 必须是非空字符串")
        return val.strip()

    @staticmethod
    def _require_int(body: dict[str, Any], field: str) -> int:
        val = body.get(field)
        if not isinstance(val, int) or isinstance(val, bool):
            raise Unavailable("bad_request",
                              f"字段 {field} 必须是整数")
        return val

    @staticmethod
    def _parse_day(raw: str) -> str:
        if not _DAY_RE.match(raw):
            raise Unavailable("bad_request",
                              "对账日期 day 必须是 YYYY-MM-DD 格式")
        try:
            date.fromisoformat(raw)
        except ValueError as exc:
            raise Unavailable("bad_request",
                              f"对账日期 {raw} 不是合法日期") from exc
        return raw

    # ------------------------------------------------------------ 对账日

    def _get_day(self, day: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM recon_day WHERE day=?", (day,)).fetchone()
        if row is None:
            raise NotFound(f"对账日 {day} 不存在")
        return row

    def _open_day_row(self) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM recon_day WHERE status=? ORDER BY id LIMIT 1",
            (DAY_OPEN,)).fetchone()

    def _resolve_open_day(self, day: str | None) -> sqlite3.Row:
        """写操作落点：显式给日则必须存在且开放；不给则取唯一开放日。"""
        if day is not None:
            row = self._get_day(day)
            if row["status"] != DAY_OPEN:
                raise Conflict(
                    "recon_day_sealed",
                    f"对账日 {day} 已封账，不能再写入；"
                    "晚到业务请在当前开放的后续对账日处理",
                    [{"day": day, "status": row["status"]}])
            return row
        row = self._open_day_row()
        if row is None:
            raise Conflict(
                "recon_no_open_day",
                "当前没有开放的对账日，请先 POST /reconciliation/days 开启")
        return row

    def open_day(self, body: dict[str, Any]) -> dict[str, Any]:
        self._require_formal()
        day = self._parse_day(self._require_str(body, "day"))
        opening = self._require_int(body, "opening_cents")
        closing = self._require_int(body, "closing_cents")
        fp = _fingerprint([day, opening, closing])

        with self._lock:
            existing = self.conn.execute(
                "SELECT * FROM recon_day WHERE day=?", (day,)).fetchone()
            if existing is not None:
                # 同一日期原样重送 -> 原日结果；余额改变 -> 冲突
                if existing["fingerprint"] != fp:
                    raise Conflict(
                        "recon_day_input_conflict",
                        f"对账日 {day} 已开启，期初/期末余额不能改变",
                        [{"day": day,
                          "registered_opening_cents": existing["opening_cents"],
                          "registered_closing_cents": existing["closing_cents"],
                          "requested_opening_cents": opening,
                          "requested_closing_cents": closing}])
                report = self.get_day(day)
                report["created"] = False
                return report

            open_row = self._open_day_row()
            if open_row is not None:
                raise Conflict(
                    "recon_day_already_open",
                    f"对账日 {open_row['day']} 仍未封账；"
                    "同一时刻只能处理一个对账日",
                    [{"open_day": open_row["day"]}])

            last_sealed = self.conn.execute(
                "SELECT * FROM recon_day WHERE status=? "
                "ORDER BY id DESC LIMIT 1", (DAY_SEALED,)).fetchone()
            if last_sealed is not None:
                if day <= last_sealed["day"]:  # ISO 日期字符串字典序即时间序
                    raise Conflict(
                        "recon_day_order_violation",
                        f"新对账日 {day} 必须晚于上次封账日 "
                        f"{last_sealed['day']}",
                        [{"previous_sealed_day": last_sealed["day"],
                          "requested_day": day}])
                if opening != last_sealed["closing_cents"]:
                    raise Conflict(
                        "recon_opening_mismatch",
                        "新一期初余额必须等于上次封账日的银行实报期末余额",
                        [{"previous_day": last_sealed["day"],
                          "expected_opening_cents":
                              last_sealed["closing_cents"],
                          "requested_opening_cents": opening}])

            seq_row = self.conn.execute(
                "SELECT COALESCE(MAX(seq),0)+1 AS s FROM recon_day"
            ).fetchone()
            now = _now()
            try:
                with self.conn:
                    cur = self.conn.execute(
                        "INSERT INTO recon_day(day, seq, opening_cents,"
                        " closing_cents, status, fingerprint, created_at)"
                        " VALUES(?,?,?,?,?,?,?)",
                        (day, seq_row["s"], opening, closing, DAY_OPEN,
                         fp, now))
                    row = self.conn.execute(
                        "SELECT * FROM recon_day WHERE id=?",
                        (cur.lastrowid,)).fetchone()
            except sqlite3.IntegrityError as exc:  # 并发下同日期兜底
                raise Conflict("integrity_error", str(exc)) from exc

            report = self._build_report(row)
            report["created"] = True
            return report

    def list_days(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM recon_day ORDER BY id").fetchall()
            result = []
            for r in rows:
                net = self._flow_net(r["id"])
                result.append({
                    "day": r["day"],
                    "seq": r["seq"],
                    "status": r["status"],
                    "opening_cents": r["opening_cents"],
                    "closing_reported_cents": r["closing_cents"],
                    "flow_net_cents": net,
                    "computed_closing_cents": r["opening_cents"] + net,
                    "balanced": r["opening_cents"] + net == r["closing_cents"],
                    "flow_count": self.conn.execute(
                        "SELECT COUNT(*) AS c FROM recon_flow WHERE day_id=?",
                        (r["id"],)).fetchone()["c"],
                    "created_at": r["created_at"],
                    "sealed_at": r["sealed_at"],
                })
            return result

    def seal_day(self, day: str) -> dict[str, Any]:
        with self._lock:
            row = self._get_day(day)
            if row["status"] == DAY_SEALED:
                # 封账请求原样重放：返回冻结的原结果
                snap = json.loads(row["report_snapshot"])
                snap["already_sealed"] = True
                return snap

            report = self._build_report(row)
            bal = report["balances"]
            if not bal["balanced"]:
                raise Conflict(
                    "balance_not_reconciled",
                    "银行流水不能把期初余额勾稽到实报期末，不能封账；"
                    "请补录缺失流水（如手续费等其他收支）后再封账",
                    [bal])

            now = _now()
            # 快照内容必须是"封账当时"的完整结果，状态字段一并冻结
            report["status"] = DAY_SEALED
            report["sealed"] = True
            report["sealed_at"] = now
            snapshot = json.dumps(report, ensure_ascii=False)
            with self.conn:
                self.conn.execute(
                    "UPDATE recon_day SET status=?, sealed_at=?,"
                    " report_snapshot=? WHERE id=?",
                    (DAY_SEALED, now, snapshot, row["id"]))
            return report

    def get_day(self, day: str) -> dict[str, Any]:
        with self._lock:
            row = self._get_day(day)
            if row["status"] == DAY_SEALED and row["report_snapshot"]:
                report = json.loads(row["report_snapshot"])
                # 封账后查询永远以封账当时快照为准
                report["frozen"] = True
                return report
            return self._build_report(row)

    # ------------------------------------------------------------ 银行流水

    def add_flow(self, day: str | None, body: dict[str, Any]) -> dict[str, Any]:
        self._require_formal()
        bank_serial = self._require_str(body, "bank_serial")
        ftype = self._require_str(body, "type")
        if ftype not in (F_DEBIT, F_REFUND, F_OTHER):
            raise Unavailable(
                "bad_request",
                f"type 只能是 {F_DEBIT}/{F_REFUND}/{F_OTHER}")
        amount = self._require_int(body, "amount_cents")
        note = body.get("note")
        if note is not None and not isinstance(note, str):
            raise Unavailable("bad_request", "字段 note 必须是字符串")
        ref_serial = body.get("ref_serial")
        if ref_serial is not None:
            if not isinstance(ref_serial, str) or not ref_serial.strip():
                raise Unavailable("bad_request",
                                  "字段 ref_serial 必须是非空字符串")
            ref_serial = ref_serial.strip()
        else:
            ref_serial = None

        if ftype in (F_DEBIT, F_REFUND):
            if amount <= 0:
                raise Unavailable(
                    "invalid_amount",
                    f"{ftype} 流水金额必须是正整数分（> 0）")
        else:  # OTHER：带正负方向，非零
            if amount == 0:
                raise Unavailable(
                    "invalid_amount",
                    "OTHER 其他收支的 amount_cents 必须是非零带符号整数分"
                    "（正数=收入，负数=支出）")
        if ftype == F_REFUND and not ref_serial:
            raise Unavailable(
                "bad_request",
                "REFUND 退款流水必须用 ref_serial 引用原扣款银行流水号")

        fp = _fingerprint([bank_serial, ftype, amount, ref_serial,
                            note or ""])

        with self._lock:
            # 幂等键全局唯一且优先于日落状态：即使原流水所属日已封账，
            # 原样重送仍只返回原结果（改内容仍报冲突）。
            existing = self.conn.execute(
                "SELECT * FROM recon_flow WHERE bank_serial=?",
                (bank_serial,)).fetchone()
            if existing is not None:
                if existing["fingerprint"] != fp:
                    raise Conflict(
                        "bank_serial_conflict",
                        f"银行流水号 {bank_serial} 已录入，"
                        "原样重送才可返回原结果，内容改变报冲突",
                        [{"bank_serial": bank_serial,
                          "registered": json.loads(
                              existing["fingerprint"]),
                          "requested": json.loads(fp)}])
                return self._flow_result(existing)

            # 仅新写入才要求落点对账日处于开放状态
            day_row = self._resolve_open_day(day)

            ref_row = None
            refunded_before = 0
            if ftype == F_REFUND:
                ref_row = self.conn.execute(
                    "SELECT * FROM recon_flow WHERE bank_serial=?",
                    (ref_serial,)).fetchone()
                if ref_row is None:
                    raise NotFound(
                        f"退款引用的原扣款流水 {ref_serial} 不存在")
                if ref_row["type"] != F_DEBIT:
                    raise Conflict(
                        "ref_target_not_debit",
                        f"退款只能引用 DEBIT 付款扣款流水，"
                        f"{ref_serial} 的类型是 {ref_row['type']}",
                        [{"ref_serial": ref_serial,
                          "target_type": ref_row["type"]}])
                refunded_before = self._refunded_sum(ref_row["id"])
                remaining = ref_row["amount_cents"] - refunded_before
                if amount > remaining:
                    raise Conflict(
                        "refund_exceeds_original",
                        f"退款 {amount} 分超过原扣款 {ref_serial} "
                        f"尚未退还的 {remaining} 分",
                        [{"ref_serial": ref_serial,
                          "original_amount_cents": ref_row["amount_cents"],
                          "already_refunded_cents": refunded_before,
                          "remaining_refundable_cents": remaining,
                          "requested_refund_cents": amount}])

            now = _now()
            clawbacks: list[dict[str, Any]] = []
            try:
                with self.conn:
                    cur = self.conn.execute(
                        "INSERT INTO recon_flow(day_id, bank_serial, type,"
                        " amount_cents, ref_serial, ref_flow_id, note,"
                        " fingerprint, created_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?)",
                        (day_row["id"], bank_serial, ftype, amount,
                         ref_serial, ref_row["id"] if ref_row else None,
                         note, fp, now))
                    flow_id = cur.lastrowid
                    if ftype == F_REFUND:
                        clawbacks = self._apply_refund_clawback(
                            refund_flow_id=flow_id,
                            day_id=day_row["id"],
                            debit=ref_row,
                            refund_amount=amount,
                            refunded_before=refunded_before,
                            now=now)
            except sqlite3.IntegrityError as exc:
                raise Conflict("integrity_error", str(exc)) from exc

            row = self.conn.execute(
                "SELECT * FROM recon_flow WHERE id=?", (flow_id,)).fetchone()
            return {"created": True,
                    "flow": self._flow_view(row, day_row["day"]),
                    "clawbacks": clawbacks}

    def _flow_result(self, row: sqlite3.Row) -> dict[str, Any]:
        day = self.conn.execute(
            "SELECT day FROM recon_day WHERE id=?",
            (row["day_id"],)).fetchone()["day"]
        claw_rows = self.conn.execute(
            "SELECT * FROM recon_reversal WHERE refund_flow_id=? "
            "ORDER BY id", (row["id"],)).fetchall()
        return {"created": False,
                "flow": self._flow_view(row, day),
                "clawbacks": [self._reversal_view(r) for r in claw_rows]}

    # ------------------------------------------------------------ 认领

    def submit_claim(self, day: str | None,
                     body: dict[str, Any]) -> dict[str, Any]:
        self._require_formal()
        claim_no = self._require_str(body, "claim_id")
        raw_items = body.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise Unavailable(
                "bad_request", "字段 items 必须是非空数组")

        items: list[tuple[str, str, int]] = []
        for idx, item in enumerate(raw_items, start=1):
            if not isinstance(item, dict):
                raise Unavailable(
                    "bad_request", f"items[{idx}] 必须是 JSON 对象")
            bs = item.get("bank_serial")
            is_ = item.get("instruction_serial")
            amt = item.get("amount_cents")
            if not isinstance(bs, str) or not bs.strip():
                raise Unavailable(
                    "bad_request",
                    f"items[{idx}].bank_serial 必须是非空字符串")
            if not isinstance(is_, str) or not is_.strip():
                raise Unavailable(
                    "bad_request",
                    f"items[{idx}].instruction_serial 必须是非空字符串")
            if not isinstance(amt, int) or isinstance(amt, bool) or amt <= 0:
                raise Unavailable(
                    "invalid_amount",
                    f"items[{idx}].amount_cents 必须是正整数分")
            items.append((bs.strip(), is_.strip(), amt))

        fp = _fingerprint([claim_no, items])

        with self._lock:
            # 认领编号是全局自定幂等键：封账日后原样重送仍返回原认领
            existing = self.conn.execute(
                "SELECT * FROM recon_claim WHERE claim_no=?",
                (claim_no,)).fetchone()
            if existing is not None:
                if existing["fingerprint"] != fp:
                    raise Conflict(
                        "claim_input_conflict",
                        f"认领编号 {claim_no} 已使用，"
                        "原样重送返回原结果，分摊内容改变报冲突",
                        [{"claim_id": claim_no}])
                return self._claim_result(existing, created=False)

            # 新认领才要求落点日开放（通常是当前唯一开放日）
            day_row = self._resolve_open_day(day)

            # ---- 整组预校验：任一条不合格，整组拒绝、零写入 ----
            problems: list[dict[str, Any]] = []
            plan: list[dict[str, Any]] = []
            used_flow: dict[int, int] = {}
            used_instr: dict[int, int] = {}

            for seq, (bs, is_, amt) in enumerate(items, start=1):
                frow = self.conn.execute(
                    "SELECT * FROM recon_flow WHERE bank_serial=?",
                    (bs,)).fetchone()
                irow = self.conn.execute(
                    "SELECT * FROM payment_instruction WHERE serial=?",
                    (is_,)).fetchone()
                line_problems: list[dict[str, Any]] = []

                if frow is None:
                    line_problems.append({
                        "reason": "unknown_bank_serial",
                        "bank_serial": bs})
                elif frow["type"] != F_DEBIT:
                    line_problems.append({
                        "reason": "bank_serial_not_debit",
                        "bank_serial": bs,
                        "type": frow["type"]})

                if irow is None:
                    line_problems.append({
                        "reason": "unknown_instruction",
                        "instruction_serial": is_})

                if frow is not None and frow["type"] == F_DEBIT:
                    available = self._debit_unclaimed(frow)
                    used = used_flow.get(frow["id"], 0)
                    if amt > available - used:
                        line_problems.append({
                            "reason": "debit_unclaimed_exceeded",
                            "bank_serial": bs,
                            "requested_cents": amt,
                            "debit_amount_cents": frow["amount_cents"],
                            "available_unclaimed_cents": available,
                            "already_used_in_group_cents": used})
                    used_flow[frow["id"]] = used + amt

                if irow is not None:
                    unverified = self._instruction_unverified(irow)
                    used = used_instr.get(irow["id"], 0)
                    if amt > unverified - used:
                        line_problems.append({
                            "reason": "instruction_unverified_exceeded",
                            "instruction_serial": is_,
                            "requested_cents": amt,
                            "instruction_amount_cents": irow["amount"],
                            "available_unverified_cents": unverified,
                            "already_used_in_group_cents": used})
                    used_instr[irow["id"]] = used + amt

                if line_problems:
                    problems.append({"line": seq,
                                     "bank_serial": bs,
                                     "instruction_serial": is_,
                                     "reasons": line_problems})
                plan.append({"seq": seq, "bs": bs, "is": is_, "amt": amt,
                             "flow": frow, "instr": irow})

            if problems:
                raise Conflict(
                    "claim_rejected",
                    "认领组整组校验失败：全部分摊要么一起生效，要么一起拒绝",
                    problems)

            now = _now()
            try:
                with self.conn:
                    cc = self.conn.execute(
                        "INSERT INTO recon_claim(claim_no, day_id,"
                        " fingerprint, created_at) VALUES(?,?,?,?)",
                        (claim_no, day_row["id"], fp, now))
                    claim_pk = cc.lastrowid
                    for p in plan:
                        self.conn.execute(
                            "INSERT INTO recon_allocation(claim_id, day_id,"
                            " line_seq, flow_id, bank_serial,"
                            " instruction_id, instruction_serial,"
                            " amount_cents, reversed_cents, status,"
                            " created_at)"
                            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (claim_pk, day_row["id"], p["seq"],
                             p["flow"]["id"], p["bs"], p["instr"]["id"],
                             p["is"], p["amt"], 0, ALLOC_EFFECTIVE, now))
            except sqlite3.IntegrityError as exc:
                raise Conflict("integrity_error", str(exc)) from exc

            claim_row = self.conn.execute(
                "SELECT * FROM recon_claim WHERE id=?",
                (claim_pk,)).fetchone()
            return self._claim_result(claim_row, created=True)

    def get_claim(self, claim_no: str) -> dict[str, Any]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM recon_claim WHERE claim_no=?",
                (claim_no,)).fetchone()
            if row is None:
                raise NotFound(f"认领编号 {claim_no} 不存在")
            return self._claim_result(row, created=False)

    # ------------------------------------------------------------ 撤回

    def withdraw_claim(self, day: str | None,
                       body: dict[str, Any]) -> dict[str, Any]:
        self._require_formal()
        withdraw_no = self._require_str(body, "withdraw_id")
        claim_no = self._require_str(body, "claim_id")
        fp = _fingerprint([withdraw_no, claim_no])

        with self._lock:
            # 撤回编号是全局自定幂等键：原请求所在日封账后重送仍返回原结果
            existing = self.conn.execute(
                "SELECT * FROM recon_withdrawal WHERE withdraw_no=?",
                (withdraw_no,)).fetchone()
            if existing is not None:
                if existing["fingerprint"] != fp:
                    raise Conflict(
                        "withdrawal_input_conflict",
                        f"撤回编号 {withdraw_no} 已使用，"
                        "原样重送返回原结果，撤回目标改变报冲突",
                        [{"withdraw_id": withdraw_no}])
                return self._withdrawal_result(existing, created=False)

            # 新撤回才要求落点日开放（纠正动作记在当前工作日）
            day_row = self._resolve_open_day(day)

            claim = self.conn.execute(
                "SELECT * FROM recon_claim WHERE claim_no=?",
                (claim_no,)).fetchone()
            if claim is None:
                raise NotFound(f"要撤回的认领编号 {claim_no} 不存在")

            lines = self.conn.execute(
                "SELECT * FROM recon_allocation WHERE claim_id=? "
                "ORDER BY line_seq", (claim["id"],)).fetchall()

            now = _now()
            reversed_items: list[dict[str, Any]] = []
            try:
                with self.conn:
                    wc = self.conn.execute(
                        "INSERT INTO recon_withdrawal(withdraw_no, day_id,"
                        " claim_id, fingerprint, created_at)"
                        " VALUES(?,?,?,?,?)",
                        (withdraw_no, day_row["id"], claim["id"], fp, now))
                    wid = wc.lastrowid
                    for a in lines:
                        effective = a["amount_cents"] - a["reversed_cents"]
                        if effective <= 0:
                            # 已被退款全部冲掉的分摊不再重复撤回
                            continue
                        self.conn.execute(
                            "UPDATE recon_allocation SET reversed_cents=?,"
                            " status=? WHERE id=?",
                            (a["amount_cents"], ALLOC_REVERSED, a["id"]))
                        rc = self.conn.execute(
                            "INSERT INTO recon_reversal(day_id, kind,"
                            " refund_flow_id, withdrawal_id, claim_id,"
                            " allocation_id, amount_cents, created_at)"
                            " VALUES(?,?,?,?,?,?,?,?)",
                            (day_row["id"], REV_WITHDRAW, None, wid,
                             claim["id"], a["id"], effective, now))
                        rev = self.conn.execute(
                            "SELECT * FROM recon_reversal WHERE id=?",
                            (rc.lastrowid,)).fetchone()
                        reversed_items.append(self._reversal_view(rev))
            except sqlite3.IntegrityError as exc:
                raise Conflict("integrity_error", str(exc)) from exc

            wrow = self.conn.execute(
                "SELECT * FROM recon_withdrawal WHERE withdraw_no=?",
                (withdraw_no,)).fetchone()
            return {"created": True,
                    "withdraw_id": withdraw_no,
                    "claim_id": claim_no,
                    "day": day_row["day"],
                    "effect": "applied",
                    "reversed": reversed_items,
                    "total_reversed_cents": sum(
                        x["amount_cents"] for x in reversed_items)}

    # ------------------------------------------------------------ 退款冲回核心

    def _refunded_sum(self, flow_id: int) -> int:
        return self.conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) AS s FROM recon_flow "
            "WHERE ref_flow_id=?", (flow_id,)).fetchone()["s"]

    def _debit_claimed_effective(self, flow_id: int) -> int:
        return self.conn.execute(
            "SELECT COALESCE(SUM(amount_cents - reversed_cents),0) AS s "
            "FROM recon_allocation WHERE flow_id=?",
            (flow_id,)).fetchone()["s"]

    def _debit_unclaimed(self, debit: sqlite3.Row) -> int:
        """扣款当前尚可认领池 = 原额 - 累计退款 - 仍有效分摊。"""
        return (debit["amount_cents"]
                - self._refunded_sum(debit["id"])
                - self._debit_claimed_effective(debit["id"]))

    def _instruction_matched(self, instruction_id: int) -> int:
        return self.conn.execute(
            "SELECT COALESCE(SUM(amount_cents - reversed_cents),0) AS s "
            "FROM recon_allocation WHERE instruction_id=?",
            (instruction_id,)).fetchone()["s"]

    def _instruction_unverified(self, instr: sqlite3.Row) -> int:
        """指令未核实金额 = 原银行应付额 - 仍有效认领分摊。"""
        return instr["amount"] - self._instruction_matched(instr["id"])

    def _apply_refund_clawback(self, *, refund_flow_id: int, day_id: int,
                               debit: sqlite3.Row, refund_amount: int,
                               refunded_before: int,
                               now: str) -> list[dict[str, Any]]:
        """退款入账后的冲回（调用方已持有锁与事务）。

        先冲原扣款尚未认领的池；不足部分按认领生效反序冲有效分摊：
        认领 id 倒序（晚生效的先冲），同次认领 line_seq 倒序
        （提交靠后的先冲）。
        """
        claimed_eff = self._debit_claimed_effective(debit["id"])
        unclaimed_pool = (debit["amount_cents"] - refunded_before
                          - claimed_eff)
        take_pool = min(refund_amount, max(unclaimed_pool, 0))
        need_claw = refund_amount - take_pool

        clawbacks: list[dict[str, Any]] = []
        if need_claw <= 0:
            return clawbacks

        rows = self.conn.execute(
            "SELECT a.*, c.claim_no FROM recon_allocation a "
            "JOIN recon_claim c ON c.id=a.claim_id "
            "WHERE a.flow_id=? AND a.amount_cents - a.reversed_cents > 0 "
            "ORDER BY a.claim_id DESC, a.line_seq DESC",
            (debit["id"],)).fetchall()

        for a in rows:
            if need_claw <= 0:
                break
            effective = a["amount_cents"] - a["reversed_cents"]
            take = min(effective, need_claw)
            new_reversed = a["reversed_cents"] + take
            status = (ALLOC_REVERSED if new_reversed == a["amount_cents"]
                      else ALLOC_EFFECTIVE)
            self.conn.execute(
                "UPDATE recon_allocation SET reversed_cents=?, status=? "
                "WHERE id=?", (new_reversed, status, a["id"]))
            rc = self.conn.execute(
                "INSERT INTO recon_reversal(day_id, kind, refund_flow_id,"
                " withdrawal_id, claim_id, allocation_id, amount_cents,"
                " created_at) VALUES(?,?,?,?,?,?,?,?)",
                (day_id, REV_REFUND, refund_flow_id, None, a["claim_id"],
                 a["id"], take, now))
            rev = self.conn.execute(
                "SELECT * FROM recon_reversal WHERE id=?",
                (rc.lastrowid,)).fetchone()
            view = self._reversal_view(rev)
            view["claim_no"] = a["claim_no"]
            view["line_seq"] = a["line_seq"]
            clawbacks.append(view)
            need_claw -= take

        # 入参校验已保证 refund <= 原额-已退 = 池+有效分摊，故必能冲完
        return clawbacks

    # ------------------------------------------------------------ 视图/报告

    @staticmethod
    def _signed_cents(row: sqlite3.Row) -> int:
        if row["type"] == F_DEBIT:
            return -row["amount_cents"]
        if row["type"] == F_REFUND:
            return row["amount_cents"]
        return row["amount_cents"]  # OTHER 已带符号

    def _flow_view(self, r: sqlite3.Row, day: str) -> dict[str, Any]:
        signed = self._signed_cents(r)
        if r["type"] == F_DEBIT:
            direction = "OUT"
        elif r["type"] == F_REFUND:
            direction = "IN"
        else:
            direction = "IN" if r["amount_cents"] > 0 else "OUT"
        return {
            "flow_id": r["id"],
            "day": day,
            "bank_serial": r["bank_serial"],
            "type": r["type"],
            "direction": direction,
            "amount_cents": r["amount_cents"],
            "signed_cents": signed,
            "ref_serial": r["ref_serial"],
            "note": r["note"],
            "created_at": r["created_at"],
        }

    def _claim_view(self, c: sqlite3.Row) -> dict[str, Any]:
        day = self.conn.execute(
            "SELECT day FROM recon_day WHERE id=?", (c["day_id"],)
        ).fetchone()["day"]
        lines = self.conn.execute(
            "SELECT * FROM recon_allocation WHERE claim_id=? "
            "ORDER BY line_seq", (c["id"],)).fetchall()
        return {
            "claim_id": c["claim_no"],
            "day": day,
            "created_at": c["created_at"],
            "items": [{
                "line_seq": a["line_seq"],
                "allocation_id": a["id"],
                "bank_serial": a["bank_serial"],
                "instruction_serial": a["instruction_serial"],
                "amount_cents": a["amount_cents"],
                "reversed_cents": a["reversed_cents"],
                "effective_cents": a["amount_cents"] - a["reversed_cents"],
                "status": a["status"],
            } for a in lines],
            "total_cents": sum(a["amount_cents"] for a in lines),
            "effective_cents": sum(
                a["amount_cents"] - a["reversed_cents"] for a in lines),
        }

    def _claim_result(self, c: sqlite3.Row, created: bool) -> dict[str, Any]:
        view = self._claim_view(c)
        view["created"] = created
        return view

    def _reversal_view(self, r: sqlite3.Row) -> dict[str, Any]:
        joined = self.conn.execute(
            "SELECT r.*, a.bank_serial AS bank_serial,"
            " a.instruction_serial AS instruction_serial,"
            " a.line_seq AS line_seq,"
            " c.claim_no AS claim_no, w.withdraw_no AS withdraw_no,"
            " rf.bank_serial AS refund_serial"
            " FROM recon_reversal r"
            " LEFT JOIN recon_allocation a ON a.id=r.allocation_id"
            " LEFT JOIN recon_claim c ON c.id=r.claim_id"
            " LEFT JOIN recon_withdrawal w ON w.id=r.withdrawal_id"
            " LEFT JOIN recon_flow rf ON rf.id=r.refund_flow_id"
            " WHERE r.id=?", (r["id"],)).fetchone()
        return {
            "reversal_id": r["id"],
            "kind": r["kind"],
            "amount_cents": r["amount_cents"],
            "created_at": r["created_at"],
            "claim_id": joined["claim_no"],
            "line_seq": joined["line_seq"],
            "bank_serial": joined["bank_serial"],
            "instruction_serial": joined["instruction_serial"],
            "withdraw_id": joined["withdraw_no"],
            "refund_serial": joined["refund_serial"],
        }

    def _withdrawal_result(self, w: sqlite3.Row,
                           created: bool) -> dict[str, Any]:
        claim = self.conn.execute(
            "SELECT claim_no FROM recon_claim WHERE id=?",
            (w["claim_id"],)).fetchone()
        day = self.conn.execute(
            "SELECT day FROM recon_day WHERE id=?", (w["day_id"],)
        ).fetchone()["day"]
        rev_rows = self.conn.execute(
            "SELECT * FROM recon_reversal WHERE withdrawal_id=? "
            "ORDER BY id", (w["id"],)).fetchall()
        reversed_items = [self._reversal_view(r) for r in rev_rows]
        return {"created": created,
                "withdraw_id": w["withdraw_no"],
                "claim_id": claim["claim_no"],
                "day": day,
                "effect": "applied",
                "reversed": reversed_items,
                "total_reversed_cents": sum(
                    x["amount_cents"] for x in reversed_items)}

    def _flow_net(self, day_id: int) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(CASE type"
            " WHEN 'DEBIT' THEN -amount_cents"
            " WHEN 'REFUND' THEN amount_cents"
            " ELSE amount_cents END),0) AS net"
            " FROM recon_flow WHERE day_id=?", (day_id,)).fetchone()
        return row["net"]

    def _global_state(self) -> dict[str, Any]:
        """所有已录扣款的未认领额 + 所有已发指令的未核实额 + 三类差异。"""
        day_cache: dict[int, str] = {}

        def day_of(day_id: int) -> str:
            if day_id not in day_cache:
                day_cache[day_id] = self.conn.execute(
                    "SELECT day FROM recon_day WHERE id=?",
                    (day_id,)).fetchone()["day"]
            return day_cache[day_id]

        debits: list[dict[str, Any]] = []
        for d in self.conn.execute(
                "SELECT * FROM recon_flow WHERE type=? ORDER BY id",
                (F_DEBIT,)).fetchall():
            refunded = self._refunded_sum(d["id"])
            claimed_eff = self._debit_claimed_effective(d["id"])
            unclaimed = d["amount_cents"] - refunded - claimed_eff
            debits.append({
                "bank_serial": d["bank_serial"],
                "day": day_of(d["day_id"]),
                "amount_cents": d["amount_cents"],
                "refunded_cents": refunded,
                "claimed_effective_cents": claimed_eff,
                "unclaimed_cents": unclaimed,
            })

        instructions: list[dict[str, Any]] = []
        anomalies: list[dict[str, Any]] = []
        for i in self.conn.execute(
                "SELECT i.*, p.payee_store AS payee_store,"
                " p.payee_partner_no AS payee_partner_no,"
                " p.payee_name AS payee_name"
                " FROM payment_instruction i"
                " LEFT JOIN payable p ON p.id=i.payable_id"
                " ORDER BY i.id").fetchall():
            matched = self._instruction_matched(i["id"])
            unverified = i["amount"] - matched
            payee = None
            if i["payee_name"] is not None:
                payee = {"store": i["payee_store"],
                         "partner_no": i["payee_partner_no"],
                         "name": i["payee_name"]}
            instructions.append({
                "instruction_id": i["id"],
                "serial": i["serial"],
                "batch_id": i["batch_id"],
                "payable_id": i["payable_id"],
                "amount_cents": i["amount"],
                "status": i["status"],
                "result_at": i["result_at"],
                "payee": payee,
                "matched_cents": matched,
                "unverified_cents": unverified,
            })

            # 回执状态（付款接口）与银行实扣证据（有效认领）不一致的三类
            if i["status"] == "SUCCESS" and matched < i["amount"]:
                anomalies.append({
                    "code": "receipt_success_under_deducted",
                    "description": "回执成功但实际认领扣款不足",
                    "instruction_serial": i["serial"],
                    "instruction_status": i["status"],
                    "instruction_amount_cents": i["amount"],
                    "matched_cents": matched,
                    "difference_cents": i["amount"] - matched,
                })
            elif i["status"] == "PENDING" and matched > 0:
                anomalies.append({
                    "code": "pending_with_actual_debit",
                    "description": "回执仍在途（PENDING）却已有实际扣款认领",
                    "instruction_serial": i["serial"],
                    "instruction_status": i["status"],
                    "instruction_amount_cents": i["amount"],
                    "matched_cents": matched,
                    "difference_cents": matched,
                })
            elif i["status"] == "REJECTED" and matched > 0:
                anomalies.append({
                    "code": "rejected_with_actual_debit",
                    "description": "回执拒付（REJECTED）却仍有实际扣款认领",
                    "instruction_serial": i["serial"],
                    "instruction_status": i["status"],
                    "instruction_amount_cents": i["amount"],
                    "matched_cents": matched,
                    "difference_cents": matched,
                })

        return {"debits": debits, "instructions": instructions,
                "anomalies": anomalies}

    def _build_report(self, row: sqlite3.Row) -> dict[str, Any]:
        flows = [self._flow_view(r, row["day"])
                 for r in self.conn.execute(
                     "SELECT * FROM recon_flow WHERE day_id=? ORDER BY id",
                     (row["id"],)).fetchall()]
        net = sum(f["signed_cents"] for f in flows)
        computed_closing = row["opening_cents"] + net
        balanced = computed_closing == row["closing_cents"]

        claims = [self._claim_view(c)
                  for c in self.conn.execute(
                      "SELECT * FROM recon_claim WHERE day_id=? ORDER BY id",
                      (row["id"],)).fetchall()]
        rev_rows = self.conn.execute(
            "SELECT * FROM recon_reversal WHERE day_id=? ORDER BY id",
            (row["id"],)).fetchall()
        reversals = [self._reversal_view(r) for r in rev_rows]

        state = self._global_state()
        return {
            "day": row["day"],
            "status": row["status"],
            "seq": row["seq"],
            "created_at": row["created_at"],
            "sealed_at": row["sealed_at"],
            "sealed": row["status"] == DAY_SEALED,
            "balances": {
                "opening_cents": row["opening_cents"],
                "closing_reported_cents": row["closing_cents"],
                "flow_net_cents": net,
                "computed_closing_cents": computed_closing,
                "balanced": balanced,
                "difference_cents": row["closing_cents"] - computed_closing,
            },
            "flows": flows,
            "claims": claims,
            "reversals": reversals,
            **state,
        }

    def overview(self) -> dict[str, Any]:
        """当前事实总览：唯一开放日 + 全局扣款/指令/差异。"""
        with self._lock:
            open_row = self._open_day_row()
            state = self._global_state()
            return {
                "open_day": (None if open_row is None
                             else {"day": open_row["day"],
                                   "opening_cents": open_row["opening_cents"],
                                   "closing_reported_cents":
                                       open_row["closing_cents"]}),
                **state,
            }
