"""银行资金会计入账（总账）领域服务。

在单账户银行对账之上，把已封账对账日的资金事实按期记成复式凭证，
并发布各科目期初、本期借贷发生额、期末余额（借方为正、贷方为负）。

核心规则
--------
1. 期间 gl_period：会计指定一个**已封账**的对账日作为本期截止日。
   首期从最早的对账日纳起，后续期从上一期截止日之后连续纳入截至该日的
   全部对账日。同一截止日重复发布只取回同一期，不重复入账；截止日必须
   晚于上一期，否则 409。失败的发布整事务回滚，不占用期间或分类。
2. 首期期初：首日的银行期初余额作为银行存款科目的期初余额，另一方记入
   期初结转科目（贷方），其余科目以零开始；后续各期承接上一期期末。
3. 资金凭证（按对账日 seq、日内 流水->认领->冲回 顺序入账）：
   - 银行扣款 DEBIT      借 待认领付款        贷 银行存款
   - 银行退款 REFUND     借 银行存款          贷 待认领付款
   - 其他收支 OTHER      借/贷 银行存款，对方科目 待分类收支
   - 认领 CLAIM          借 门店付款(门店+合作方ID 明细账)  贷 待认领付款
   - 退款/撤回冲回        借 待认领付款        贷 门店付款(原分摊归属)
   原付款回执不触发资金凭证；门店/合作方归属取自应付登记瞬间的快照，
   之后改号、改引用都不改变归属。
4. 其他收支分类 gl_classification：会计可对**已封账**的其他收支提交整笔
   分类，金额可拆到多个科目且合计必须等于原流水绝对值。流入可分到
   利息收入/其他收入，流出可分到 银行手续费/其他费用。分类带自定请求号
   （幂等键：原样重送返回首次回执，同号异内容 409）；修订必须给出同一
   流水上一次接受的请求号，过期修订 409。
   发布一期时，纳入本期及以前银行流水上所有尚未入账的分类，按受理顺序
   计入：首次分类从待分类收支转入指定科目；修订按各科目新旧金额的净变化
   记调账凭证，变化为零只留分类记录。分类与修订都不再记银行存款；
   晚于本期截止的流水及其分类留待后期。
5. 所有写操作与合作方/付款/对账服务共用同一把 RLock 与同一个 SQLite
   连接，在单个事务内提交；并发下接受的结果对应一个一致的先后顺序。
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime
from typing import Any

from .errors import Conflict, NotFound, Unavailable

# ------------------------------------------------------------ 科目表
ACC_BANK = "银行存款"
ACC_UNCLAIMED = "待认领付款"
ACC_STORE = "门店付款"
ACC_UNCLASSIFIED = "待分类收支"
ACC_INTEREST = "利息收入"
ACC_OTHER_INCOME = "其他收入"
ACC_BANK_FEE = "银行手续费"
ACC_OTHER_EXPENSE = "其他费用"
ACC_OPENING = "期初结转"

ACCOUNTS = (ACC_BANK, ACC_UNCLAIMED, ACC_STORE, ACC_UNCLASSIFIED,
            ACC_INTEREST, ACC_OTHER_INCOME, ACC_BANK_FEE,
            ACC_OTHER_EXPENSE, ACC_OPENING)

# 其他收支分类允许的目标科目（按流水方向）
INFLOW_ACCOUNTS = (ACC_INTEREST, ACC_OTHER_INCOME)      # 贷方性质
OUTFLOW_ACCOUNTS = (ACC_BANK_FEE, ACC_OTHER_EXPENSE)    # 借方性质

# 凭证种类
K_BANK_DEBIT = "BANK_DEBIT"
K_BANK_REFUND = "BANK_REFUND"
K_BANK_OTHER = "BANK_OTHER"
K_CLAIM = "CLAIM"
K_REV_CLAWBACK = "REVERSAL_CLAWBACK"
K_REV_WITHDRAW = "REVERSAL_WITHDRAW"
K_CLASSIFY = "CLASSIFY"
K_CLASSIFY_ADJUST = "CLASSIFY_ADJUST"

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _fingerprint(parts: list[Any]) -> str:
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


class AccountingService:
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
                "会计入账在合作方编号正式启用（FORMAL）后才开放")

    @staticmethod
    def _require_str(body: dict[str, Any], field: str) -> str:
        if not isinstance(body, dict):
            raise Unavailable("bad_request", "请求体必须是 JSON 对象")
        val = body.get(field)
        if not isinstance(val, str) or not val.strip():
            raise Unavailable("bad_request",
                              f"字段 {field} 必须是非空字符串")
        return val.strip()

    # ------------------------------------------------------------ 其他收支分类

    def submit_classification(self, body: dict[str, Any]) -> dict[str, Any]:
        self._require_formal()
        request_no = self._require_str(body, "request_no")
        bank_serial = self._require_str(body, "bank_serial")
        prev_no = body.get("prev_request_no")
        if prev_no is not None:
            if not isinstance(prev_no, str) or not prev_no.strip():
                raise Unavailable(
                    "bad_request",
                    "字段 prev_request_no 必须是非空字符串或不提供")
            prev_no = prev_no.strip()

        raw_splits = body.get("splits")
        if not isinstance(raw_splits, list) or not raw_splits:
            raise Unavailable("bad_request",
                              "字段 splits 必须是非空数组")
        # 规范化：同科目合并、按科目名排序，指纹与落库都用规范化结果
        merged: dict[str, int] = {}
        for idx, item in enumerate(raw_splits, start=1):
            if not isinstance(item, dict):
                raise Unavailable("bad_request",
                                  f"splits[{idx}] 必须是 JSON 对象")
            acc = item.get("account")
            amt = item.get("amount_cents")
            if not isinstance(acc, str) or not acc.strip():
                raise Unavailable("bad_request",
                                  f"splits[{idx}].account 必须是非空字符串")
            acc = acc.strip()
            if acc not in INFLOW_ACCOUNTS + OUTFLOW_ACCOUNTS:
                raise Unavailable(
                    "bad_request",
                    f"splits[{idx}].account={acc} 不是可分类科目；"
                    f"流入可分到 {'/'.join(INFLOW_ACCOUNTS)}，"
                    f"流出可分到 {'/'.join(OUTFLOW_ACCOUNTS)}")
            if not isinstance(amt, int) or isinstance(amt, bool) or amt <= 0:
                raise Unavailable(
                    "invalid_amount",
                    f"splits[{idx}].amount_cents 必须是正整数分")
            merged[acc] = merged.get(acc, 0) + amt
        splits = [{"account": a, "amount_cents": merged[a]}
                  for a in sorted(merged)]
        total = sum(merged.values())
        fp = _fingerprint([request_no, bank_serial, prev_no, splits])

        with self._lock:
            # 请求号是全局幂等键：原样重送返回首次回执，同号异内容拒绝
            existing = self.conn.execute(
                "SELECT * FROM gl_classification WHERE request_no=?",
                (request_no,)).fetchone()
            if existing is not None:
                if existing["fingerprint"] != fp:
                    raise Conflict(
                        "classification_input_conflict",
                        f"分类请求号 {request_no} 已使用，"
                        "原样重送返回首次回执，内容改变报冲突",
                        [{"request_no": request_no}])
                return self._classification_view(existing, created=False)

            flow = self.conn.execute(
                "SELECT * FROM recon_flow WHERE bank_serial=?",
                (bank_serial,)).fetchone()
            if flow is None:
                raise NotFound(f"银行流水 {bank_serial} 不存在")
            if flow["type"] != "OTHER":
                raise Conflict(
                    "class_target_not_other",
                    f"只有 OTHER 其他收支可以分类，{bank_serial} 的类型是 "
                    f"{flow['type']}",
                    [{"bank_serial": bank_serial, "type": flow["type"]}])
            day = self.conn.execute(
                "SELECT * FROM recon_day WHERE id=?",
                (flow["day_id"],)).fetchone()
            if day["status"] != "SEALED":
                raise Conflict(
                    "class_flow_day_unsealed",
                    f"流水 {bank_serial} 所属对账日 {day['day']} 尚未封账，"
                    "已封账的其他收支才能分类",
                    [{"bank_serial": bank_serial, "day": day["day"],
                      "status": day["status"]}])

            # 方向与合计校验：合计必须等于原流水绝对值
            allowed = (INFLOW_ACCOUNTS if flow["amount_cents"] > 0
                       else OUTFLOW_ACCOUNTS)
            for s in splits:
                if s["account"] not in allowed:
                    raise Unavailable(
                        "bad_request",
                        f"流水 {bank_serial} 是"
                        f"{'流入' if flow['amount_cents'] > 0 else '流出'}，"
                        f"只能分到 {'/'.join(allowed)}，"
                        f"不能分到 {s['account']}")
            if total != abs(flow["amount_cents"]):
                raise Conflict(
                    "class_split_mismatch",
                    f"分类合计 {total} 分必须等于原流水绝对值 "
                    f"{abs(flow['amount_cents'])} 分",
                    [{"bank_serial": bank_serial,
                      "flow_amount_cents": flow["amount_cents"],
                      "split_total_cents": total}])

            # 修订链：必须给出同一流水上一次接受的请求号
            last = self.conn.execute(
                "SELECT * FROM gl_classification WHERE flow_id=? "
                "ORDER BY id DESC LIMIT 1", (flow["id"],)).fetchone()
            expected_prev = last["request_no"] if last else None
            if prev_no != expected_prev:
                if last is None:
                    msg = (f"流水 {bank_serial} 尚无已接受的分类，"
                           "首次分类不应带 prev_request_no")
                elif prev_no is None:
                    msg = (f"流水 {bank_serial} 已有已接受的分类，"
                           "修订必须给出上一次接受的请求号 "
                           f"{expected_prev}")
                else:
                    msg = (f"过期修订：流水 {bank_serial} 上一次接受的"
                           f"分类请求号是 {expected_prev}，"
                           f"不是 {prev_no}")
                raise Conflict("class_stale_revision", msg,
                               [{"bank_serial": bank_serial,
                                 "expected_prev_request_no": expected_prev,
                                 "given_prev_request_no": prev_no}])

            now = _now()
            try:
                with self.conn:
                    cur = self.conn.execute(
                        "INSERT INTO gl_classification(request_no, flow_id,"
                        " bank_serial, prev_request_no, splits, total_cents,"
                        " fingerprint, period_id, voucher_id, created_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (request_no, flow["id"], bank_serial, prev_no,
                         json.dumps(splits, ensure_ascii=False), total, fp,
                         None, None, now))
            except sqlite3.IntegrityError as exc:  # 并发同号兜底
                raise Conflict("integrity_error", str(exc)) from exc
            row = self.conn.execute(
                "SELECT * FROM gl_classification WHERE id=?",
                (cur.lastrowid,)).fetchone()
            return self._classification_view(row, created=True)

    def get_classification(self, request_no: str) -> dict[str, Any]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM gl_classification WHERE request_no=?",
                (request_no,)).fetchone()
            if row is None:
                raise NotFound(f"分类请求号 {request_no} 不存在")
            return self._classification_view(row, created=False)

    def list_classifications(self,
                             bank_serial: str | None = None
                             ) -> list[dict[str, Any]]:
        with self._lock:
            if bank_serial:
                rows = self.conn.execute(
                    "SELECT * FROM gl_classification WHERE bank_serial=? "
                    "ORDER BY id", (bank_serial,)).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM gl_classification ORDER BY id").fetchall()
            return [self._classification_view(r, created=False)
                    for r in rows]

    def _classification_view(self, r: sqlite3.Row,
                             created: bool) -> dict[str, Any]:
        voucher_no = None
        period_cutoff = None
        if r["voucher_id"] is not None:
            voucher_no = self.conn.execute(
                "SELECT voucher_no FROM gl_voucher WHERE id=?",
                (r["voucher_id"],)).fetchone()["voucher_no"]
        if r["period_id"] is not None:
            period_cutoff = self.conn.execute(
                "SELECT cutoff_day FROM gl_period WHERE id=?",
                (r["period_id"],)).fetchone()["cutoff_day"]
        return {
            "request_no": r["request_no"],
            "bank_serial": r["bank_serial"],
            "prev_request_no": r["prev_request_no"],
            "splits": json.loads(r["splits"]),
            "total_cents": r["total_cents"],
            "accepted_seq": r["id"],
            "created": created,
            "posted": r["period_id"] is not None,
            "period_cutoff_day": period_cutoff,
            "voucher_no": voucher_no,
            "created_at": r["created_at"],
        }

    # ------------------------------------------------------------ 期间发布

    def publish_period(self, body: dict[str, Any]) -> dict[str, Any]:
        self._require_formal()
        cutoff = self._require_str(body, "cutoff_day")
        if not _DAY_RE.match(cutoff):
            raise Unavailable("bad_request",
                              "截止日 cutoff_day 必须是 YYYY-MM-DD 格式")

        with self._lock:
            day = self.conn.execute(
                "SELECT * FROM recon_day WHERE day=?", (cutoff,)).fetchone()
            if day is None:
                raise NotFound(f"对账日 {cutoff} 不存在")
            if day["status"] != "SEALED":
                raise Conflict(
                    "period_cutoff_unsealed",
                    f"截止日 {cutoff} 尚未封账，只有已封账的对账日"
                    "才能作为本期截止日",
                    [{"cutoff_day": cutoff, "status": day["status"]}])

            last = self.conn.execute(
                "SELECT * FROM gl_period ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if last is not None:
                if last["cutoff_day"] == cutoff:
                    # 同一截止日重复发布：取回同一期，不重复入账
                    view = self._period_view(last)
                    view["created"] = False
                    view["already_published"] = True
                    return view
                if day["seq"] <= last["to_day_seq"]:
                    raise Conflict(
                        "period_cutoff_not_forward",
                        f"截止日 {cutoff} 不晚于上一期截止日 "
                        f"{last['cutoff_day']}，期间只能顺序向后发布",
                        [{"last_cutoff_day": last["cutoff_day"],
                          "requested_cutoff_day": cutoff}])
                from_seq = last["to_day_seq"] + 1
                prev_opening = self._period_account_map(last["id"])
                prev_detail = self._period_detail_map(last["id"])
                bank_opening = prev_opening[ACC_BANK][3]
            else:
                first = self.conn.execute(
                    "SELECT * FROM recon_day ORDER BY seq LIMIT 1").fetchone()
                from_seq = first["seq"]
                prev_opening = {}
                prev_detail = {}
                bank_opening = first["opening_cents"]

            days = self.conn.execute(
                "SELECT * FROM recon_day WHERE seq BETWEEN ? AND ? "
                "ORDER BY seq", (from_seq, day["seq"])).fetchall()
            unsealed = [d["day"] for d in days if d["status"] != "SEALED"]
            if unsealed:
                raise Conflict(
                    "period_day_unsealed",
                    "本期纳入的对账日必须全部已封账",
                    [{"unsealed_days": unsealed}])

            # ---- 在内存中排出本期全部凭证（不落库，失败零占用）----
            vouchers = self._plan_vouchers(days, day["seq"])

            # ---- 科目余额：期初承接 + 本期发生额 ----
            opening = {a: prev_opening.get(a, (0, 0, 0, 0))[3]
                       for a in ACCOUNTS}
            if last is None:
                # 首期：首日银行期初 -> 银行存款；另一方记入期初结转
                opening[ACC_BANK] = bank_opening
                opening[ACC_OPENING] = -bank_opening
            debit = {a: 0 for a in ACCOUNTS}
            credit = {a: 0 for a in ACCOUNTS}
            detail_opening = dict(prev_detail)
            detail_delta: dict[tuple[str, int], list[int]] = {}
            for v in vouchers:
                for line in v["lines"]:
                    debit[line["account"]] += line["debit_cents"]
                    credit[line["account"]] += line["credit_cents"]
                    if line["account"] == ACC_STORE:
                        key = (line["store"], line["partner_id"])
                        acc = detail_delta.setdefault(key, [0, 0])
                        acc[0] += line["debit_cents"]
                        acc[1] += line["credit_cents"]

            now = _now()
            try:
                with self.conn:
                    seq_no = (last["seq"] + 1) if last else 1
                    cur = self.conn.execute(
                        "INSERT INTO gl_period(seq, cutoff_day, cutoff_day_id,"
                        " prev_period_id, from_day_seq, to_day_seq,"
                        " bank_opening_cents, created_at)"
                        " VALUES(?,?,?,?,?,?,?,?)",
                        (seq_no, cutoff, day["id"],
                         last["id"] if last else None,
                         from_seq, day["seq"], bank_opening, now))
                    period_id = cur.lastrowid

                    class_to_voucher: dict[int, int | None] = {}
                    for seq_i, v in enumerate(vouchers, start=1):
                        vcur = self.conn.execute(
                            "INSERT INTO gl_voucher(voucher_no, period_id,"
                            " seq, kind, day, source_type, source_ref,"
                            " created_at) VALUES(?,?,?,?,?,?,?,?)",
                            ("", period_id, seq_i, v["kind"], v["day"],
                             v["source_type"], v["source_ref"], now))
                        vid = vcur.lastrowid
                        self.conn.execute(
                            "UPDATE gl_voucher SET voucher_no=? WHERE id=?",
                            (f"JV-{vid:010d}", vid))
                        for lseq, line in enumerate(v["lines"], start=1):
                            self.conn.execute(
                                "INSERT INTO gl_voucher_line(voucher_id,"
                                " line_seq, account, store, partner_id,"
                                " debit_cents, credit_cents)"
                                " VALUES(?,?,?,?,?,?,?)",
                                (vid, lseq, line["account"], line["store"],
                                 line["partner_id"], line["debit_cents"],
                                 line["credit_cents"]))
                        if v["kind"] in (K_CLASSIFY, K_CLASSIFY_ADJUST):
                            class_to_voucher[v["classification_id"]] = vid

                    for acc in ACCOUNTS:
                        self.conn.execute(
                            "INSERT INTO gl_period_account(period_id,"
                            " account, opening_cents, debit_cents,"
                            " credit_cents, closing_cents)"
                            " VALUES(?,?,?,?,?,?)",
                            (period_id, acc, opening[acc], debit[acc],
                             credit[acc],
                             opening[acc] + debit[acc] - credit[acc]))

                    for key in sorted(set(detail_opening) | set(detail_delta)):
                        store, pid = key
                        o = detail_opening.get(key, 0)
                        d, c = detail_delta.get(key, [0, 0])
                        self.conn.execute(
                            "INSERT INTO gl_period_account_detail(period_id,"
                            " account, store, partner_id, opening_cents,"
                            " debit_cents, credit_cents, closing_cents)"
                            " VALUES(?,?,?,?,?,?,?,?)",
                            (period_id, ACC_STORE, store, pid, o, d, c,
                             o + d - c))

                    # 分类入账回填（同事务：发布失败则分类保持未入账）
                    for cid, vid in class_to_voucher.items():
                        self.conn.execute(
                            "UPDATE gl_classification SET period_id=?,"
                            " voucher_id=? WHERE id=?",
                            (period_id, vid, cid))
                    for cid in self._unposted_class_ids(day["seq"]):
                        if cid not in class_to_voucher:
                            # 零变化修订：只留分类记录，无凭证
                            self.conn.execute(
                                "UPDATE gl_classification SET period_id=?"
                                " WHERE id=?", (period_id, cid))
            except sqlite3.IntegrityError as exc:
                raise Conflict("integrity_error", str(exc)) from exc

            row = self.conn.execute(
                "SELECT * FROM gl_period WHERE id=?", (period_id,)).fetchone()
            view = self._period_view(row)
            view["created"] = True
            return view

    def _unposted_class_ids(self, cutoff_seq: int) -> list[int]:
        rows = self.conn.execute(
            "SELECT c.id AS cid FROM gl_classification c"
            " JOIN recon_flow f ON f.id=c.flow_id"
            " JOIN recon_day d ON d.id=f.day_id"
            " WHERE c.period_id IS NULL AND d.seq <= ? ORDER BY c.id",
            (cutoff_seq,)).fetchall()
        return [r["cid"] for r in rows]

    def _plan_vouchers(self, days: list[sqlite3.Row],
                       cutoff_seq: int) -> list[dict[str, Any]]:
        """按 对账日 seq -> 流水 -> 认领 -> 冲回 -> 分类受理序 排出凭证。"""
        vouchers: list[dict[str, Any]] = []

        def add(kind, day, source_type, source_ref, lines, **extra):
            total_d = sum(l["debit_cents"] for l in lines)
            total_c = sum(l["credit_cents"] for l in lines)
            if total_d != total_c or total_d <= 0:
                raise Conflict(
                    "integrity_error",
                    f"内部错误：凭证 {kind}/{source_ref} 借贷不相等")
            vouchers.append({
                "kind": kind, "day": day, "source_type": source_type,
                "source_ref": source_ref, "lines": lines, **extra})

        def line(account, debit=0, credit=0, store=None, partner_id=None):
            return {"account": account, "store": store,
                    "partner_id": partner_id,
                    "debit_cents": debit, "credit_cents": credit}

        for d in days:
            day_s = d["day"]
            flows = self.conn.execute(
                "SELECT * FROM recon_flow WHERE day_id=? ORDER BY id",
                (d["id"],)).fetchall()
            for f in flows:
                if f["type"] == "DEBIT":
                    add(K_BANK_DEBIT, day_s, "flow", f["bank_serial"], [
                        line(ACC_UNCLAIMED, debit=f["amount_cents"]),
                        line(ACC_BANK, credit=f["amount_cents"])])
                elif f["type"] == "REFUND":
                    add(K_BANK_REFUND, day_s, "flow", f["bank_serial"], [
                        line(ACC_BANK, debit=f["amount_cents"]),
                        line(ACC_UNCLAIMED, credit=f["amount_cents"])])
                else:  # OTHER：对方科目 待分类收支
                    amt = f["amount_cents"]
                    if amt > 0:
                        add(K_BANK_OTHER, day_s, "flow", f["bank_serial"], [
                            line(ACC_BANK, debit=amt),
                            line(ACC_UNCLASSIFIED, credit=amt)])
                    else:
                        add(K_BANK_OTHER, day_s, "flow", f["bank_serial"], [
                            line(ACC_UNCLASSIFIED, debit=-amt),
                            line(ACC_BANK, credit=-amt)])

            claims = self.conn.execute(
                "SELECT * FROM recon_claim WHERE day_id=? ORDER BY id",
                (d["id"],)).fetchall()
            for c in claims:
                allocs = self.conn.execute(
                    "SELECT * FROM recon_allocation WHERE claim_id=? "
                    "ORDER BY line_seq", (c["id"],)).fetchall()
                lines: list[dict[str, Any]] = []
                for a in allocs:
                    store, pid = self._instruction_attribution(
                        a["instruction_id"])
                    amt = a["amount_cents"]
                    lines.append(line(ACC_STORE, debit=amt,
                                      store=store, partner_id=pid))
                    lines.append(line(ACC_UNCLAIMED, credit=amt))
                if lines:
                    add(K_CLAIM, day_s, "claim", c["claim_no"], lines)

            reversals = self.conn.execute(
                "SELECT * FROM recon_reversal WHERE day_id=? ORDER BY id",
                (d["id"],)).fetchall()
            for r in reversals:
                a = self.conn.execute(
                    "SELECT * FROM recon_allocation WHERE id=?",
                    (r["allocation_id"],)).fetchone()
                store, pid = self._instruction_attribution(
                    a["instruction_id"])
                amt = r["amount_cents"]
                kind = (K_REV_CLAWBACK if r["kind"] == "REFUND_CLAWBACK"
                        else K_REV_WITHDRAW)
                add(kind, day_s, "reversal", str(r["id"]), [
                    line(ACC_UNCLAIMED, debit=amt),
                    line(ACC_STORE, credit=amt, store=store,
                         partner_id=pid)])

        # 本期及以前流水上所有尚未入账的分类，按受理顺序计入
        pending = self.conn.execute(
            "SELECT c.*, d.day AS flow_day, d.seq AS day_seq,"
            " f.amount_cents AS flow_amount"
            " FROM gl_classification c"
            " JOIN recon_flow f ON f.id=c.flow_id"
            " JOIN recon_day d ON d.id=f.day_id"
            " WHERE c.period_id IS NULL AND d.seq <= ?"
            " ORDER BY c.id", (cutoff_seq,)).fetchall()
        for c in pending:
            splits = json.loads(c["splits"])
            inflow = c["flow_amount"] > 0
            if c["prev_request_no"] is None:
                # 首次分类：待分类收支 -> 指定科目（不记银行存款）
                lines = []
                if inflow:
                    lines.append(line(ACC_UNCLASSIFIED,
                                      debit=c["total_cents"]))
                    lines += [line(s["account"],
                                   credit=s["amount_cents"])
                              for s in splits]
                else:
                    lines += [line(s["account"], debit=s["amount_cents"])
                              for s in splits]
                    lines.append(line(ACC_UNCLASSIFIED,
                                      credit=c["total_cents"]))
                add(K_CLASSIFY, c["flow_day"], "classification",
                    c["request_no"], lines, classification_id=c["id"])
            else:
                # 修订：按各科目新旧金额的净变化记调账凭证；零变化只留记录
                prev = self.conn.execute(
                    "SELECT splits FROM gl_classification WHERE request_no=?",
                    (c["prev_request_no"],)).fetchone()
                old = {s["account"]: s["amount_cents"]
                       for s in json.loads(prev["splits"])}
                new = {s["account"]: s["amount_cents"]
                       for s in splits}
                lines = []
                for acc in sorted(set(old) | set(new)):
                    delta = new.get(acc, 0) - old.get(acc, 0)
                    if delta == 0:
                        continue
                    if acc in OUTFLOW_ACCOUNTS:  # 借方性质科目
                        lines.append(line(acc, debit=delta) if delta > 0
                                     else line(acc, credit=-delta))
                    else:                        # 贷方性质科目
                        lines.append(line(acc, credit=delta) if delta > 0
                                     else line(acc, debit=-delta))
                if lines:
                    add(K_CLASSIFY_ADJUST, c["flow_day"], "classification",
                        c["request_no"], lines, classification_id=c["id"])
        return vouchers

    def _instruction_attribution(self, instruction_id: int
                                 ) -> tuple[str, int]:
        """门店付款明细账归属：原付款登记时的门店与合作方 ID 快照。"""
        row = self.conn.execute(
            "SELECT p.payee_store AS store, p.payee_partner_id AS pid"
            " FROM payment_instruction i"
            " JOIN payable p ON p.id=i.payable_id WHERE i.id=?",
            (instruction_id,)).fetchone()
        if row is None:  # 防御：指令或应付被删（正常流程不会发生）
            raise Conflict("integrity_error",
                           f"付款指令 {instruction_id} 缺少应付归属快照")
        return row["store"], row["pid"]

    # ------------------------------------------------------------ 期间/凭证查询

    def _period_account_map(self, period_id: int
                            ) -> dict[str, tuple[int, int, int, int]]:
        rows = self.conn.execute(
            "SELECT * FROM gl_period_account WHERE period_id=?",
            (period_id,)).fetchall()
        return {r["account"]: (r["opening_cents"], r["debit_cents"],
                               r["credit_cents"], r["closing_cents"])
                for r in rows}

    def _period_detail_map(self, period_id: int) -> dict[tuple[str, int], int]:
        rows = self.conn.execute(
            "SELECT * FROM gl_period_account_detail WHERE period_id=?",
            (period_id,)).fetchall()
        return {(r["store"], r["partner_id"]): r["closing_cents"]
                for r in rows}

    def get_period(self, cutoff_day: str) -> dict[str, Any]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM gl_period WHERE cutoff_day=?",
                (cutoff_day,)).fetchone()
            if row is None:
                raise NotFound(f"截止日 {cutoff_day} 的已发布期间不存在")
            return self._period_view(row)

    def list_periods(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM gl_period ORDER BY id").fetchall()
            return [self._period_summary(r) for r in rows]

    def _period_summary(self, r: sqlite3.Row) -> dict[str, Any]:
        days = self.conn.execute(
            "SELECT day FROM recon_day WHERE seq BETWEEN ? AND ? "
            "ORDER BY seq", (r["from_day_seq"], r["to_day_seq"])).fetchall()
        vouchers = self.conn.execute(
            "SELECT COUNT(*) AS c FROM gl_voucher WHERE period_id=?",
            (r["id"],)).fetchone()["c"]
        return {"seq": r["seq"], "cutoff_day": r["cutoff_day"],
                "from_day": days[0]["day"] if days else None,
                "to_day": days[-1]["day"] if days else None,
                "days": [d["day"] for d in days],
                "voucher_count": vouchers,
                "created_at": r["created_at"]}

    def _period_view(self, r: sqlite3.Row) -> dict[str, Any]:
        view = self._period_summary(r)
        vouchers = self.conn.execute(
            "SELECT * FROM gl_voucher WHERE period_id=? ORDER BY seq",
            (r["id"],)).fetchall()
        view["vouchers"] = [self._voucher_view(v) for v in vouchers]

        accounts = []
        acc_map = self._period_account_map(r["id"])
        detail_rows = self.conn.execute(
            "SELECT * FROM gl_period_account_detail WHERE period_id=? "
            "ORDER BY store, partner_id", (r["id"],)).fetchall()
        detail_by_acc: dict[str, list[sqlite3.Row]] = {}
        for dr in detail_rows:
            detail_by_acc.setdefault(dr["account"], []).append(dr)
        for acc in ACCOUNTS:
            o, d, c, cl = acc_map[acc]
            entry = {"account": acc, "opening_cents": o,
                     "debit_cents": d, "credit_cents": c,
                     "closing_cents": cl}
            if acc in detail_by_acc:
                entry["details"] = [
                    {"store": dr["store"], "partner_id": dr["partner_id"],
                     "opening_cents": dr["opening_cents"],
                     "debit_cents": dr["debit_cents"],
                     "credit_cents": dr["credit_cents"],
                     "closing_cents": dr["closing_cents"]}
                    for dr in detail_by_acc[acc]]
            accounts.append(entry)
        view["accounts"] = accounts
        view["totals"] = {
            "opening_cents": sum(a["opening_cents"] for a in accounts),
            "debit_cents": sum(a["debit_cents"] for a in accounts),
            "credit_cents": sum(a["credit_cents"] for a in accounts),
            "closing_cents": sum(a["closing_cents"] for a in accounts),
        }
        posted = self.conn.execute(
            "SELECT request_no FROM gl_classification WHERE period_id=? "
            "ORDER BY id", (r["id"],)).fetchall()
        view["classifications_posted"] = [p["request_no"] for p in posted]
        return view

    def get_voucher(self, voucher_no: str) -> dict[str, Any]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM gl_voucher WHERE voucher_no=?",
                (voucher_no,)).fetchone()
            if row is None:
                raise NotFound(f"凭证 {voucher_no} 不存在")
            return self._voucher_view(row)

    def _voucher_view(self, v: sqlite3.Row) -> dict[str, Any]:
        lines = self.conn.execute(
            "SELECT * FROM gl_voucher_line WHERE voucher_id=? "
            "ORDER BY line_seq", (v["id"],)).fetchall()
        period = self.conn.execute(
            "SELECT cutoff_day, seq FROM gl_period WHERE id=?",
            (v["period_id"],)).fetchone()
        return {
            "voucher_no": v["voucher_no"],
            "period_seq": period["seq"],
            "period_cutoff_day": period["cutoff_day"],
            "seq": v["seq"],
            "kind": v["kind"],
            "day": v["day"],
            "source": self._voucher_source(v),
            "lines": [{
                "line_seq": l["line_seq"],
                "account": l["account"],
                "store": l["store"],
                "partner_id": l["partner_id"],
                "debit_cents": l["debit_cents"],
                "credit_cents": l["credit_cents"],
            } for l in lines],
            "total_debit_cents": sum(l["debit_cents"] for l in lines),
            "total_credit_cents": sum(l["credit_cents"] for l in lines),
            "created_at": v["created_at"],
        }

    def _voucher_source(self, v: sqlite3.Row) -> dict[str, Any]:
        """凭证 -> 触发它的原始业务记录（可用现有接口继续追查）。"""
        st, ref = v["source_type"], v["source_ref"]
        src: dict[str, Any] = {"type": st, "ref": ref}
        if st == "flow":
            f = self.conn.execute(
                "SELECT f.bank_serial, f.type, f.amount_cents, f.ref_serial,"
                " d.day FROM recon_flow f JOIN recon_day d ON d.id=f.day_id"
                " WHERE f.bank_serial=?", (ref,)).fetchone()
            if f:
                src.update({"bank_serial": f["bank_serial"],
                            "flow_type": f["type"],
                            "amount_cents": f["amount_cents"],
                            "ref_serial": f["ref_serial"],
                            "day": f["day"]})
        elif st == "claim":
            src["claim_id"] = ref
        elif st == "reversal":
            r = self.conn.execute(
                "SELECT r.kind, r.amount_cents, c.claim_no,"
                " w.withdraw_no, rf.bank_serial AS refund_serial,"
                " a.bank_serial, a.instruction_serial, a.line_seq"
                " FROM recon_reversal r"
                " LEFT JOIN recon_claim c ON c.id=r.claim_id"
                " LEFT JOIN recon_withdrawal w ON w.id=r.withdrawal_id"
                " LEFT JOIN recon_flow rf ON rf.id=r.refund_flow_id"
                " LEFT JOIN recon_allocation a ON a.id=r.allocation_id"
                " WHERE r.id=?", (int(ref),)).fetchone()
            if r:
                src.update({"reversal_id": int(ref), "kind": r["kind"],
                            "amount_cents": r["amount_cents"],
                            "claim_id": r["claim_no"],
                            "withdraw_id": r["withdraw_no"],
                            "refund_serial": r["refund_serial"],
                            "bank_serial": r["bank_serial"],
                            "instruction_serial": r["instruction_serial"],
                            "line_seq": r["line_seq"]})
        elif st == "classification":
            c = self.conn.execute(
                "SELECT bank_serial, prev_request_no FROM gl_classification"
                " WHERE request_no=?", (ref,)).fetchone()
            if c:
                src.update({"request_no": ref,
                            "bank_serial": c["bank_serial"],
                            "prev_request_no": c["prev_request_no"]})
        return src

    # ------------------------------------------------------------ 科目总览

    def accounts_overview(self) -> dict[str, Any]:
        """当前账面：科目表 + 最近一期期末余额（未发布期间前为零）。"""
        with self._lock:
            last = self.conn.execute(
                "SELECT * FROM gl_period ORDER BY id DESC LIMIT 1"
            ).fetchone()
            closing = {a: 0 for a in ACCOUNTS}
            details: list[dict[str, Any]] = []
            if last is not None:
                closing = {a: v[3]
                           for a, v in
                           self._period_account_map(last["id"]).items()}
                for dr in self.conn.execute(
                        "SELECT * FROM gl_period_account_detail"
                        " WHERE period_id=? ORDER BY store, partner_id",
                        (last["id"],)).fetchall():
                    details.append({
                        "account": dr["account"], "store": dr["store"],
                        "partner_id": dr["partner_id"],
                        "closing_cents": dr["closing_cents"]})
            return {
                "accounts": [{"account": a, "closing_cents": closing[a]}
                             for a in ACCOUNTS],
                "store_payment_details": details,
                "last_period_cutoff_day": (last["cutoff_day"]
                                           if last else None),
            }
