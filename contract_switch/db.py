"""SQLite 连接与建表脚本（仅针对本地 SQLite，不做通用方言迁移器）。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
    id INTEGER PRIMARY KEY CHECK (id = 1),
    phase TEXT NOT NULL CHECK (phase IN ('LEGACY','TRIAL','FORMAL'))
);

CREATE TABLE IF NOT EXISTS partner(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store TEXT NOT NULL,
    partner_no TEXT NOT NULL,
    name TEXT NOT NULL,
    UNIQUE(store, partner_no)
);

-- 不建外键：旧契约允许孤儿明细（引用的合作方不存在）继续读
CREATE TABLE IF NOT EXISTS detail(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store TEXT NOT NULL,
    partner_no TEXT NOT NULL,
    title TEXT NOT NULL
);

-- 试行开始瞬间快照下来的违规关系；active=1 表示仍未清理
CREATE TABLE IF NOT EXISTS legacy_dup(
    store TEXT NOT NULL,
    partner_no TEXT NOT NULL,
    active INTEGER NOT NULL,
    PRIMARY KEY(store, partner_no)
);

CREATE TABLE IF NOT EXISTS legacy_orphan(
    detail_id INTEGER PRIMARY KEY,
    active INTEGER NOT NULL
);

-- ============================================================
-- 财务付款流程（合作方编号正式启用后使用，旧库启动时增量建表）
-- ============================================================

-- 应付：每条明细至多一笔；payee_* 是首次登记瞬间的收款人快照，
-- 之后合作方改号、旧编号复用、明细改引用都不影响本笔归属。
CREATE TABLE IF NOT EXISTS payable(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    detail_id INTEGER NOT NULL UNIQUE,
    amount INTEGER NOT NULL CHECK (amount > 0),
    payee_partner_id INTEGER NOT NULL,
    payee_store TEXT NOT NULL,
    payee_partner_no TEXT NOT NULL,
    payee_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('OPEN','IN_FLIGHT','SETTLED')),
    fingerprint TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 预付款：同一到账单号只能登记一笔；可用/在途/已抵扣均由 allocation 派生。
CREATE TABLE IF NOT EXISTS prepayment(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bill_no TEXT NOT NULL UNIQUE,
    partner_id INTEGER NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    fingerprint TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payment_batch(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('OPEN','SETTLED')),
    fingerprint TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 批次与应付的对应关系（含当场结清的明细，保证批次内每笔都可查）
CREATE TABLE IF NOT EXISTS batch_payable(
    batch_id INTEGER NOT NULL,
    payable_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY(batch_id, payable_id)
);

-- 每一笔预付款抵扣的去向与状态：
--   HELD      已在批次中占用、随付款指令在途，确认成功才正式抵扣
--   DEDUCTED  已正式抵扣（当场抵扣直接落 DEDUCTED；指令成功后由 HELD 转 DEDUCTED）
--   RELEASED  指令拒付，占用释放，预付款恢复可用
CREATE TABLE IF NOT EXISTS prepayment_allocation(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prepayment_id INTEGER NOT NULL,
    payable_id INTEGER NOT NULL,
    batch_id INTEGER NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    status TEXT NOT NULL CHECK (status IN ('HELD','DEDUCTED','RELEASED')),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alloc_prepay
    ON prepayment_allocation(prepayment_id, status);
CREATE INDEX IF NOT EXISTS idx_alloc_payable
    ON prepayment_allocation(payable_id);

-- 银行付款指令：仅为仍有银行应付金额的明细生成；serial 全局唯一流水号。
-- 一笔应付在拒付后可重新入批，因此 payable_id 不加 UNIQUE，
-- 历史指令（REJECTED）与新批次指令共存，旧流水回传不能改动新批次。
CREATE TABLE IF NOT EXISTS payment_instruction(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    serial TEXT NOT NULL UNIQUE,
    batch_id INTEGER NOT NULL,
    payable_id INTEGER NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    status TEXT NOT NULL
        CHECK (status IN ('PENDING','SUCCESS','REJECTED')),
    created_at TEXT NOT NULL,
    result_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_instr_batch
    ON payment_instruction(batch_id);
CREATE INDEX IF NOT EXISTS idx_instr_status
    ON payment_instruction(status);

-- ============================================================
-- 单账户银行对账流程（封账日、银行流水、认领分摊、冲回/撤回）
-- 旧库启动时随 CREATE TABLE IF NOT EXISTS 增量建表。
-- ============================================================

-- 对账日：同一时刻至多一个 OPEN；SEALED 后才能开更晚日期，
-- 新一期初必须等于上一封账日的银行实报期末 closing_cents。
CREATE TABLE IF NOT EXISTS recon_day(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL UNIQUE,                 -- 对账日期 YYYY-MM-DD
    seq INTEGER NOT NULL,                     -- 开账顺序（单调）
    opening_cents INTEGER NOT NULL,           -- 银行给出的期初余额（整数分）
    closing_cents INTEGER NOT NULL,           -- 银行给出的实报期末余额
    status TEXT NOT NULL CHECK (status IN ('OPEN','SEALED')),
    fingerprint TEXT NOT NULL,                -- 开账原样重送校验
    report_snapshot TEXT,                      -- 封账当时完整结果 JSON（冻结）
    created_at TEXT NOT NULL,
    sealed_at TEXT
);

-- 银行流水：bank_serial 全账户唯一。
--   DEBIT   付款扣款，amount_cents > 0（流出）
--   REFUND  原扣款退款，amount_cents > 0（流入），ref_flow_id 指向原 DEBIT
--   OTHER   其他收支，amount_cents 为带符号整数（正=收入，负=支出，非 0）
CREATE TABLE IF NOT EXISTS recon_flow(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day_id INTEGER NOT NULL,
    bank_serial TEXT NOT NULL UNIQUE,
    type TEXT NOT NULL CHECK (type IN ('DEBIT','REFUND','OTHER')),
    amount_cents INTEGER NOT NULL,
    ref_serial TEXT,
    ref_flow_id INTEGER,
    note TEXT,
    fingerprint TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recon_flow_day ON recon_flow(day_id);
CREATE INDEX IF NOT EXISTS idx_recon_flow_ref ON recon_flow(ref_flow_id);
CREATE INDEX IF NOT EXISTS idx_recon_flow_type ON recon_flow(type);

-- 财务认领请求：claim_no 为财务自定编号，原样重送返回原结果，改内容冲突。
-- 一次提交的多条分摊整组生效或整组拒绝；行序 line_seq 即提交顺序，
-- 退款反序冲回时同次认领按 line_seq 倒序确定先后。
CREATE TABLE IF NOT EXISTS recon_claim(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_no TEXT NOT NULL UNIQUE,
    day_id INTEGER NOT NULL,                  -- 认领入账的对账日（当时开放日）
    fingerprint TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recon_claim_day ON recon_claim(day_id);

-- 认领分摊行：一笔银行扣款的指定金额 -> 一条已存在付款指令。
-- amount_cents 为原始认领额；reversed_cents 为累计被退款冲回/撤回额；
-- 有效额 = amount_cents - reversed_cents。
CREATE TABLE IF NOT EXISTS recon_allocation(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id INTEGER NOT NULL,
    day_id INTEGER NOT NULL,
    line_seq INTEGER NOT NULL,
    flow_id INTEGER NOT NULL,
    bank_serial TEXT NOT NULL,
    instruction_id INTEGER NOT NULL,
    instruction_serial TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    reversed_cents INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'EFFECTIVE'
        CHECK (status IN ('EFFECTIVE','REVERSED')),
    created_at TEXT NOT NULL,
    UNIQUE(claim_id, line_seq)
);
CREATE INDEX IF NOT EXISTS idx_recon_alloc_flow ON recon_allocation(flow_id);
CREATE INDEX IF NOT EXISTS idx_recon_alloc_instr
    ON recon_allocation(instruction_id);
CREATE INDEX IF NOT EXISTS idx_recon_alloc_claim ON recon_allocation(claim_id);

-- 撤回请求：withdraw_no 为财务自定编号；只撤回该次认领尚有效的分摊。
CREATE TABLE IF NOT EXISTS recon_withdrawal(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    withdraw_no TEXT NOT NULL UNIQUE,
    day_id INTEGER NOT NULL,
    claim_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recon_withdraw_claim
    ON recon_withdrawal(claim_id);

-- 冲回/纠正事件流水（该日认领与冲回记录的审计来源）：
--   REFUND_CLAWBACK 银行退款按规则冲掉的分摊（refund_flow_id 指向退款流水）
--   WITHDRAW        财务撤回认领冲掉的分摊（withdrawal_id 指向撤回请求）
CREATE TABLE IF NOT EXISTS recon_reversal(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('REFUND_CLAWBACK','WITHDRAW')),
    refund_flow_id INTEGER,
    withdrawal_id INTEGER,
    claim_id INTEGER NOT NULL,
    allocation_id INTEGER NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recon_rev_day ON recon_reversal(day_id);
CREATE INDEX IF NOT EXISTS idx_recon_rev_alloc ON recon_reversal(allocation_id);
CREATE INDEX IF NOT EXISTS idx_recon_rev_refund
    ON recon_reversal(refund_flow_id);

-- ============================================================
-- 银行资金会计入账（总账）：期间、复式凭证、科目余额、其他收支分类
-- 旧库启动时随 CREATE TABLE IF NOT EXISTS 增量建表。
-- ============================================================

-- 会计期间：每期以一个已封账对账日为截止日；首期从最早对账日纳起，
-- 后续期从上一期截止日之后连续纳入。cutoff_day 唯一保证同一截止日
-- 重复发布只取回同一期，不重复入账。
CREATE TABLE IF NOT EXISTS gl_period(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seq INTEGER NOT NULL,                  -- 期间序号 1..N
    cutoff_day TEXT NOT NULL UNIQUE,       -- 本期截止对账日 YYYY-MM-DD
    cutoff_day_id INTEGER NOT NULL,
    prev_period_id INTEGER,                -- 上一期间（首期 NULL）
    from_day_seq INTEGER NOT NULL,         -- 纳入对账日 seq 区间 [from, to]
    to_day_seq INTEGER NOT NULL,
    bank_opening_cents INTEGER NOT NULL,   -- 首期首日银行期初（后续期=上期期末）
    created_at TEXT NOT NULL
);

-- 复式凭证：每张借贷相等、整数分；source_* 指向触发它的原始业务记录。
CREATE TABLE IF NOT EXISTS gl_voucher(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_no TEXT NOT NULL UNIQUE,       -- JV-0000000001 全局唯一
    period_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,                  -- 期内凭证序号
    kind TEXT NOT NULL,                    -- BANK_DEBIT/BANK_REFUND/BANK_OTHER/
                                           -- CLAIM/REVERSAL_CLAWBACK/
                                           -- REVERSAL_WITHDRAW/CLASSIFY/
                                           -- CLASSIFY_ADJUST
    day TEXT,                              -- 业务归属对账日（分类凭证为流水日）
    source_type TEXT NOT NULL,             -- flow/claim/reversal/classification
    source_ref TEXT NOT NULL,              -- bank_serial/claim_no/reversal_id/request_no
    created_at TEXT NOT NULL,
    UNIQUE(period_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_gl_voucher_period ON gl_voucher(period_id);

-- 凭证分录：门店付款科目带门店+合作方 ID 明细账维度（取自应付登记快照）。
CREATE TABLE IF NOT EXISTS gl_voucher_line(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id INTEGER NOT NULL,
    line_seq INTEGER NOT NULL,
    account TEXT NOT NULL,
    store TEXT,
    partner_id INTEGER,
    debit_cents INTEGER NOT NULL CHECK (debit_cents >= 0),
    credit_cents INTEGER NOT NULL CHECK (credit_cents >= 0),
    UNIQUE(voucher_id, line_seq)
);
CREATE INDEX IF NOT EXISTS idx_gl_line_voucher ON gl_voucher_line(voucher_id);

-- 每期每科目：期初、本期借贷发生额、期末（借方为正、贷方为负）。
CREATE TABLE IF NOT EXISTS gl_period_account(
    period_id INTEGER NOT NULL,
    account TEXT NOT NULL,
    opening_cents INTEGER NOT NULL,
    debit_cents INTEGER NOT NULL,
    credit_cents INTEGER NOT NULL,
    closing_cents INTEGER NOT NULL,
    PRIMARY KEY(period_id, account)
);

-- 门店付款明细账的每期余额（按 门店+合作方 ID 承接上一期期末）。
CREATE TABLE IF NOT EXISTS gl_period_account_detail(
    period_id INTEGER NOT NULL,
    account TEXT NOT NULL,
    store TEXT NOT NULL,
    partner_id INTEGER NOT NULL,
    opening_cents INTEGER NOT NULL,
    debit_cents INTEGER NOT NULL,
    credit_cents INTEGER NOT NULL,
    closing_cents INTEGER NOT NULL,
    PRIMARY KEY(period_id, account, store, partner_id)
);

-- 其他收支分类：request_no 为会计自定请求号（幂等键）；修订必须给出
-- 同一流水上一次接受的请求号 prev_request_no。受理顺序即自增 id。
-- period_id/voucher_id 在发布期间入账时回填（零变化修订 voucher_id 为 NULL）。
CREATE TABLE IF NOT EXISTS gl_classification(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_no TEXT NOT NULL UNIQUE,
    flow_id INTEGER NOT NULL,
    bank_serial TEXT NOT NULL,
    prev_request_no TEXT,
    splits TEXT NOT NULL,                  -- JSON [{account, amount_cents}] 规范化
    total_cents INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    period_id INTEGER,
    voucher_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gl_class_flow ON gl_classification(flow_id);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    row = conn.execute("SELECT phase FROM meta WHERE id=1").fetchone()
    if row is None:
        conn.execute("INSERT INTO meta(id, phase) VALUES (1, 'LEGACY')")
    _migrate_payment_instruction(conn)
    conn.commit()


def _migrate_payment_instruction(conn: sqlite3.Connection) -> None:
    """旧版本在 payment_instruction.payable_id 上建过 UNIQUE。

    拒付后的应付可以重新入批并生成新指令，该约束不成立，需要重建表去掉它。
    仅针对本地 SQLite 的一次性轻量迁移。
    """
    ddl = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' "
        "AND name='payment_instruction'").fetchone()
    if ddl is None or "payable_id INTEGER NOT NULL UNIQUE" not in ddl["sql"]:
        return
    conn.executescript("""
ALTER TABLE payment_instruction RENAME TO payment_instruction_old;
CREATE TABLE payment_instruction(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    serial TEXT NOT NULL UNIQUE,
    batch_id INTEGER NOT NULL,
    payable_id INTEGER NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    status TEXT NOT NULL
        CHECK (status IN ('PENDING','SUCCESS','REJECTED')),
    created_at TEXT NOT NULL,
    result_at TEXT
);
INSERT INTO payment_instruction
    SELECT id, serial, batch_id, payable_id, amount, status,
           created_at, result_at FROM payment_instruction_old;
DROP TABLE payment_instruction_old;
CREATE INDEX IF NOT EXISTS idx_instr_batch
    ON payment_instruction(batch_id);
CREATE INDEX IF NOT EXISTS idx_instr_status
    ON payment_instruction(status);
""")
