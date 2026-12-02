# 合作方编号契约切换 · 试行后端

一个零外部依赖（仅 Python 3.11 标准库 + SQLite）的小型后端，支撑三件事：

1. 运营把合作方编号契约从"按门店维护、明细可孤儿"切换到
   "编号跨门店唯一、明细必须引用本门店合作方"；
2. **合作方编号正式启用（FORMAL）后，财务从现有门店明细生成付款批次**：
   应付/预付款登记、预付款抵扣、银行付款指令与回传；
3. **银行对账完成后的会计入账**：按已封账对账日划分会计期间，发布复式
   凭证与各科目期初、本期借贷发生额、期末余额，并支持其他收支的分类
   与修订调账。

## 业务规则与落地方式

| 需求 | 落地 |
| --- | --- |
| 切换前已有重号/孤儿可继续读 | `start_trial` 瞬间把违规快照进 `legacy_dup` / `legacy_orphan`，数据不删，读路径照常 |
| 每条违规只保留原有具体参与者，不能扩大、转借、清除后重现 | 试行期每笔写入按**终态**算违规：不在快照内 = `new_violation` 拒绝；快照已 `active=0` 又出现 = `reintroduced_after_cleared` 拒绝 |
| 切换前数据种子载入，不搭旧服务 | `POST /admin/seed`，仅 `LEGACY` 阶段可用 |
| 试行期继续受理正常业务 | 合法的新建/改号/改引用/删除全程可用 |
| 多步改号、改引用放同一请求，按整笔变更后事实判断 | `POST /changes` 在内存副本上完成全部变更后统一校验；落库用"哨兵号"两阶段 UPDATE，避免互换编号时撞 `UNIQUE`；终态不合法整笔回滚 |
| 独立查询解释剩余阻碍 | `GET /admin/violations`，列出剩余重号、孤儿明细、已清除数、`can_activate` |
| 清理完尝试启用，且与业务写入不能用两套规则各认成功 | 所有写操作（含 `activate`）共用同一把 `RLock` 且在单个 SQLite 事务内完成；启用时仍按当前事实重算违规，有残留即 409 |
| 试行期按门店查；正式后支持全局编号查；明细始终按原门店隔离 | 全局查 `/partners/by-no/{no}` 仅 `FORMAL` 开放；明细查询全部带 `store` 条件 |

阶段机：`LEGACY` →（`/admin/trial/start`）→ `TRIAL` →（`/admin/activate`）→ `FORMAL`，单向。

## 运行

```bash
# 启动本地 HTTP 服务（默认 127.0.0.1:8080，数据库 ./data/contract.db）
python3 -m contract_switch --db ./data/demo.db --port 8080 \
    --bank-dir ./data/bank

# 可复跑的业务测试（88 个，含并发争抢、重启持久化、旧库升级场景；-I 隔离环境，自动建临时库）
python3 -I -m unittest discover -s tests -v
# 或
bash run_tests.sh

# 财务全流程演示（临时库起真实 HTTP 服务，含本地 JSON 银行请求/回传）
python3 -I demo_finance.py

# 银行对账全流程演示（拆扣/合扣/退款反序冲回/撤回改配/封账快照对比）
python3 -I demo_reconciliation.py

# 会计入账演示（首期发布/分类/修订调账/退款冲回/跨期承接/幂等重发）
python3 -I demo_accounting.py
```

## 财务付款流程（FORMAL 阶段开放）

金额一律为**正整数分**。所有写操作与合作方服务共用同一把进程锁、在单个
SQLite 事务内提交；预付款"可用/在途/已抵扣"全部从抵扣行状态派生，无双写漂移。

### 业务规则与落地

| 需求 | 落地 |
| --- | --- |
| 按明细 ID 登记应付，每明细一笔；收款人按首次登记时该明细实际引用的本店合作方认定 | `payable` 对 `detail_id` 建 UNIQUE；登记瞬间把合作方 id/门店/编号/名称**快照**进 `payable`，此后改号、复用旧编号、改明细引用都不改变归属 |
| 按到账单号 + 合作方 ID 登记可抵扣预付款 | `prepayment` 对 `bill_no` 建 UNIQUE |
| 原样重送返回原记录；同一明细/到账单号输入改变报冲突 | 请求字段拼成 `fingerprint` 落库；相同指纹幂等返回（HTTP 200，带 `created:false`），不同指纹 409 |
| 整批只接收当前未结清且未在途的明细 | 生成前整批预校验：未登记/非 `OPEN` 即 409，任一不合格整批拒绝、**零占用零指令** |
| 同一收款人明细按 ID 升序抵扣，预付款按登记先后用到足额或余额耗尽 | 内存先算完整抵扣方案再落库；预付款按 `id` 升序、按收款人隔离，每笔抵扣落 `prepayment_allocation` 并记录来源到账单与金额 |
| 完全抵扣当场结清，无需银行指令 | 抵扣行直接 `DEDUCTED`、应付 `SETTLED`，不生成指令 |
| 尚欠银行部分生成带唯一流水号的付款指令 | 仍有欠款的份额先 `HELD`（在途不可用），欠款生成 `payment_instruction`，流水号 `PAY-0000000001` 全局唯一 |
| 按批次号重复取回同一份指令；同号同组返回原批次，换组报冲突 | `payment_batch.batch_no` UNIQUE + 明细集合指纹；`GET /finance/batches/{no}` 与 bank-request 均可重复取回 |
| 银行可分次、乱序回传成功/拒付 | `POST /finance/bank/callbacks` 支持单条或批量；先整批校验再单事务入账 |
| 在途份额不能再用；成功才正式抵扣并结清，拒付只释放占用、明细可入新批次 | `HELD` 不计入可用；SUCCESS：`HELD→DEDUCTED` + 应付结清；REJECTED：`HELD→RELEASED` + 应付回 `OPEN`，可重新入批（历史指令保留，`payable_id` 不加唯一约束） |
| 相同结果重复送达不入账；相反结果/未知流水拒绝且整次零副作用；旧流水不影响新批次 | 指令已有终态时：相同结果回 `duplicate_ignored`，相反结果 409；未知流水 404；校验先于任何写入 |
| 并发开批/回传、服务重启不重复占用/结清/丢结果 | 共用 RLock + 单事务 + UNIQUE 约束兜底；监听 backlog 调大到 128；状态全部落库，重启后 HELD/终态/批次完整保留 |
| 旧库直接升级 | 新表全部 `CREATE TABLE IF NOT EXISTS`；旧版本 `payment_instruction` 上的 `payable_id UNIQUE` 由 `_migrate_payment_instruction` 一次性重建移除 |

### 财务 HTTP API（均为 JSON，写入口仅 FORMAL）

- `POST /finance/payables` `{detail_id, amount}` — 登记应付（201 新建 / 200 幂等）
- `GET  /finance/payables` — 全部应付及状态、已抵扣/在途/银行应付金额
- `POST /finance/prepayments` `{bill_no, partner_id, amount}` — 登记预付款
- `GET  /finance/prepayments` — 每笔预付款 `available_cents / in_flight_cents / deducted_cents`
- `GET  /finance/prepayments/bills/{bill_no}` — 按到账单号查
- `POST /finance/batches` `{batch_no, detail_ids:[...]}` — 生成批次（201/200/409）
- `GET  /finance/batches/{batch_no}` — 批次内每笔的抵扣来源、银行应付金额、指令结果
- `GET  /finance/batches/{batch_no}/bank-request` — 发给银行的 JSON 请求（也落盘到 `--bank-dir`）
- `POST /finance/bank/callbacks` — 银行回传，单条 `{serial,result}` 或批量 `{results:[...]}`，`result` 取 `SUCCESS`/`REJECTED`

银行交互以本地 JSON 演示：批次生成后把指令写入
`{bank-dir}/bank_request_{batch_no}.json`；银行"回传"即把对应 `serial` 与
`SUCCESS/REJECTED` POST 到回调接口。`demo_finance.py` 串起了完整过程。

### 数据模型（新增表，见 `contract_switch/db.py`）

```
payable(detail_id UNIQUE, amount, payee_*快照, status[OPEN/IN_FLIGHT/SETTLED], fingerprint)
prepayment(bill_no UNIQUE, partner_id, amount, fingerprint)
payment_batch(batch_no UNIQUE, status, fingerprint)
batch_payable(batch_id, payable_id, seq)
prepayment_allocation(prepayment_id, payable_id, batch_id, amount,
                      status[HELD/DEDUCTED/RELEASED])   -- 每笔抵扣来源可追溯
payment_instruction(serial UNIQUE, batch_id, payable_id, amount,
                    status[PENDING/SUCCESS/REJECTED], result_at)
```


## 单账户银行对账流程（在现有付款服务之上新增）

财务日结时用银行实际出入账流水核对付款指令：银行可能拆扣、合扣、次日退款，
回执与实际扣款也可能不一致。新增 `contract_switch/reconciliation.py` 与
`/reconciliation/*` 路由（另挂同义前缀 `/finance/reconciliation/*`、`/recon/*`），
复用同一个 SQLite 库、同一把进程锁与现有付款指令/回执接口；**对账只读
`payment_instruction` 与回执状态，绝不写回原付款或回执**。金额一律整数分。

### 业务规则与落地

| 需求 | 落地 |
| --- | --- |
| 开启对账日，登记银行期初/期末，再录当日流水 | `POST /reconciliation/days` 一次登记 `day`(YYYY-MM-DD)、`opening_cents`、`closing_cents`；流水随后逐笔录入 |
| 同一时刻只处理一个对账日；封账后才能开更晚日期；新期初=上次实报期末 | `recon_day.status` 唯一开放日约束 + 开账校验：存在 OPEN 日即 409 `recon_day_already_open`；新日期必须晚于上次 SEALED 日（`recon_day_order_violation`）；`opening_cents` 必须等于上一封账日 `closing_cents`（`recon_opening_mismatch`，details 给期望值） |
| 流水全账户唯一银行流水号；类型 扣款/退款/其他收支 | `recon_flow.bank_serial UNIQUE`；`DEBIT`/`REFUND` 金额正整数（流出/流入）；`OTHER` 的 `amount_cents` 为**带符号非零整数**（正=收入，负=支出，只参与余额核对） |
| 退款引用原扣款，不超过原扣款尚未退还金额 | `REFUND` 必填 `ref_serial`，目标必须是已存在 `DEBIT`（否则 404/409）；累计退款 + 本次 ≤ 原扣款额，否则 409 `refund_exceeds_original`（含已退/可退余额） |
| 余额勾稽才能封账；未配平业务差额留在当日结果 | 封账校验 `opening + Σ signed(flow) == closing`，不平 409 `balance_not_reconciled` 并回传余额明细，日保持 OPEN（可补录 OTHER 调整流水后重试）；算术配平后即使有未认扣款/未核实指令/回执差异也允许封账，差额全部进报告 |
| 多笔扣款指定金额分认给不同付款流水；分次扣、合扣分摊 | 认领组 `items:[{bank_serial, instruction_serial, amount_cents}]` 可任意组合；一笔指令可被多笔扣款覆盖、一笔扣款可拆给多条指令；行序 `line_seq` 保留提交顺序 |
| 只用已存在付款指令；原银行应付额与扣款尚可认领额双上限 | 每条分摊校验：`amount ≤ 指令未核实额 = instruction.amount − 有效分摊` 且 `amount ≤ 扣款未认领池 = debit.amount − 累计退款 − 有效分摊`；同组内累计占用也参与校验；未知流水/指令、对退款/其他收支认领一律进 `claim_rejected` details |
| 一次认领多条全组一起生效或拒绝 | 先在锁内对整组做全部预校验（含组内累计），任一不合格 409 且零写入；合格后单事务插入 claim + 全部 allocation |
| 退款先冲未认领池，不足按认领生效反序冲有效分摊；同次按提交顺序 | 退款入账同事务执行冲回：先吸收扣款未认领池；剩余按 `claim.id DESC, line_seq DESC`（晚生效先冲、同组提交靠后先冲）逐行冲减 `reversed_cents`，落 `recon_reversal(kind=REFUND_CLAWBACK)`；冲掉额回到指令未核实额 |
| 撤回一次认领纠正错配，只撤回尚有效分摊，金额重新可认领 | `POST .../withdrawals {withdraw_id, claim_id}`：把该认领各 allocation 当前有效额（`amount − reversed`）全部反转，已被退款冲完的行跳过；落 `WITHDRAW` 冲回记录；扣款池与指令未核实额同步恢复 |
| 未认完扣款/未核实指令留到后续工作日，可处理已封账日期的扣款认领、退款、纠正 | 认领/撤回/退款流水都挂在**当前开放日**；可引用任意历史日的扣款与指令；已封账日不可再写（409 `recon_day_sealed`），新事件进后续日报告 |
| 流水号、认领/撤回自定编号原样重送只返回原结果，改内容冲突 | `bank_serial`/`claim_id`/`withdraw_id` 各存内容指纹：同指纹幂等返回（200 `created:false`，冲回明细原样重建），异指纹 409 `bank_serial_conflict`/`claim_input_conflict`/`withdrawal_input_conflict`；认领 items 顺序计入指纹 |
| 按日查询核对余额、当日认领与冲回、所有已录扣款未认领、所有已发指令未核实、三类回执差异 | `GET /reconciliation/days/{day}` 一次返回全部；另附 `GET /reconciliation/overview` 当前全局 |
| 列明 回执成功但实扣不足 / 仍在途却已有实扣 / 拒付却仍有实扣 的指令及金额 | 报告 `anomalies`：`receipt_success_under_deducted`（SUCCESS 且有效认领 < 指令额，差额=缺口）、`pending_with_actual_debit`（PENDING 且有效认领 > 0，金额=已认领）、`rejected_with_actual_debit`（REJECTED 且有效认领 > 0），均带 `matched_cents`/`difference_cents` |
| 未封账按当前事实；封账以封账当时为准，晚到回执/退款/纠正后仍可查原结果 | 封账时把完整报告 JSON 存入 `recon_day.report_snapshot`；SEALED 日查询永远返回快照（带 `frozen:true`）；晚到事件只改变开放日/overview 与后续日快照 |
| 封账、录入、认领、撤回与原回执可并发，结果对应一致先后顺序；重启续办查账 | 全部对账写与合作方/付款写共用同一把 `RLock` + 单 SQLite 事务；UNIQUE 约束兜底；所有状态落库，重启后快照与事件完整保留（见并发/重启测试） |

### 对账 HTTP API（均为 JSON；写入口要求 FORMAL）

```
POST /reconciliation/days
  { "day": "2026-12-01", "opening_cents": 2000000, "closing_cents": 1794500 }
  -> 201 新建 / 200 同日期同内容重送（created:false）/ 409 各种日规则冲突

GET  /reconciliation/days                      # 日列表：状态、期初/实报期末、净流、配平标志
GET  /reconciliation/days/{day}                # 日报告（OPEN=当前事实；SEALED=封账快照）
POST /reconciliation/days/{day}/seal           # 封账；不平 409 balance_not_reconciled；重复封账返回原快照

POST /reconciliation/days/{day}/flows
  扣款：{ "bank_serial": "BK-001", "type": "DEBIT", "amount_cents": 60000, "note": "..." }
  退款：{ "bank_serial": "BK-R1",  "type": "REFUND", "amount_cents": 30000, "ref_serial": "BK-001" }
  其他：{ "bank_serial": "BK-FEE", "type": "OTHER", "amount_cents": -500 }   # 负=支出
  -> 201/200；退款响应额外带 clawbacks（本次冲回的分摊行）

POST /reconciliation/days/{day}/claims
  { "claim_id": "CLM-20261201-01", "items": [
      {"bank_serial": "BK-001", "instruction_serial": "PAY-0000000001", "amount_cents": 60000},
      {"bank_serial": "BK-002", "instruction_serial": "PAY-0000000001", "amount_cents": 40000},
      {"bank_serial": "BK-003", "instruction_serial": "PAY-0000000002", "amount_cents": 50000} ] }
  -> 201/200；返回每行 line_seq、allocation_id、reversed/effective 金额

POST /reconciliation/days/{day}/withdrawals
  { "withdraw_id": "WDR-001", "claim_id": "CLM-20261201-01" }
  -> 201/200；reversed[] 为本次实际反转的分摊（已被退款冲掉的行不重复处理）

GET  /reconciliation/claims/{claim_id}         # 取回一次认领及其全部分摊
GET  /reconciliation/overview                  # 当前事实：open_day + debits + instructions + anomalies

# 不带日路径的等价入口（day 可放请求体；缺省取唯一开放日）：
POST /reconciliation/flows | /claims | /withdrawals
```

错误响应沿用统一形态 `{"error":{"code","message","details"}}`：

- `bad_request` / `invalid_amount`（400）：字段、日期格式、金额符号；
- `not_found`（404）：对账日、原扣款流水、付款指令、认领编号不存在；
- 409：`finance_not_active`、`recon_day_already_open`、`recon_day_order_violation`、
  `recon_opening_mismatch`、`recon_day_sealed`、`recon_no_open_day`、
  `balance_not_reconciled`、`bank_serial_conflict`、`refund_exceeds_original`、
  `ref_target_not_debit`、`claim_rejected`（整组 details 逐行给原因）、
  `claim_input_conflict`、`withdrawal_input_conflict`、`recon_day_input_conflict`。

### 日报告 `GET /reconciliation/days/{day}` 结构（节选）

```json
{
  "day": "2026-12-01", "status": "SEALED", "frozen": true,
  "balances": {
    "opening_cents": 2000000, "closing_reported_cents": 1794500,
    "flow_net_cents": -205500, "computed_closing_cents": 1794500,
    "balanced": true, "difference_cents": 0 },
  "flows":   [ { "bank_serial", "type", "direction", "amount_cents",
                 "signed_cents", "ref_serial" } ],
  "claims": [ { "claim_id", "day", "items": [ { "line_seq",
                 "bank_serial", "instruction_serial", "amount_cents",
                 "reversed_cents", "effective_cents", "status" } ],
                 "total_cents", "effective_cents" } ],
  "reversals": [ { "kind": "REFUND_CLAWBACK|WITHDRAW", "amount_cents",
                   "claim_id", "withdraw_id", "refund_serial",
                   "bank_serial", "instruction_serial", "line_seq" } ],
  "debits":      [ { "bank_serial", "day", "amount_cents", "refunded_cents",
                     "claimed_effective_cents", "unclaimed_cents" } ],
  "instructions": [ { "serial", "status", "amount_cents", "payee",
                     "matched_cents", "unverified_cents" } ],
  "anomalies":   [ { "code": "receipt_success_under_deducted|pending_with_actual_debit|rejected_with_actual_debit",
                     "instruction_serial", "instruction_status",
                     "instruction_amount_cents", "matched_cents",
                     "difference_cents" } ]
}
```

守恒恒等式（任意时刻成立）：

```
扣款原额 = 累计退款额 + Σ有效分摊额 + 未认领额
指令原额 = Σ有效分摊额 + 未核实额
日勾稽   = 期初 + Σ signed(当日流水) = 银行实报期末
```

### 对账数据模型（新增表，见 `contract_switch/db.py`）

```
recon_day(day UNIQUE, seq, opening_cents, closing_cents,
          status[OPEN/SEALED], fingerprint, report_snapshot, sealed_at)
recon_flow(bank_serial UNIQUE, day_id, type[DEBIT/REFUND/OTHER],
           amount_cents, ref_serial, ref_flow_id, note, fingerprint)
recon_claim(claim_no UNIQUE, day_id, fingerprint)
recon_allocation(claim_id, line_seq, flow_id, bank_serial,
                 instruction_id, instruction_serial, amount_cents,
                 reversed_cents, status[EFFECTIVE/REVERSED],
                 UNIQUE(claim_id, line_seq))
recon_withdrawal(withdraw_no UNIQUE, day_id, claim_id, fingerprint)
recon_reversal(day_id, kind[REFUND_CLAWBACK/WITHDRAW], refund_flow_id,
               withdrawal_id, claim_id, allocation_id, amount_cents)
```

### 复跑测试与演示

```bash
# 全部 88 个测试（原 42 + 对账 28 + 会计入账业务 12 + 会计并发/重启/旧库升级 6），临时库、-I 隔离
bash run_tests.sh
python3 -I -m unittest discover -s tests -p "test_reconciliation_business.py" -v
python3 -I -m unittest discover -s tests -p "test_reconciliation_concurrency.py" -v
# 对账全流程演示（临时库起真实 HTTP，含拆扣/合扣/次日退款/撤回改配/快照对比）
python3 -I demo_reconciliation.py
```


## 银行资金会计入账（在对账流程之上新增）

对账封账后，财务还要知道每笔钱在总账上记到哪里。新增
`contract_switch/accounting.py` 与 `/accounting/*` 路由（另挂同义前缀
`/finance/accounting/*`），复用同一个 SQLite 库、同一把进程锁；**入账只读
对账与付款数据，绝不写回**。金额一律整数分；余额**借方为正、贷方为负**。

科目表（固定）：银行存款、待认领付款、门店付款（按 门店+合作方 ID 记明细账）、
待分类收支、利息收入、其他收入、银行手续费、其他费用、期初结转。

### 业务规则与落地

| 需求 | 落地 |
| --- | --- |
| 会计指定一个已封账对账日作为本期截止日 | `POST /accounting/periods {cutoff_day}`；截止日不存在 404、未封账 409 `period_cutoff_unsealed` |
| 首期从最早对账日、后续期从上一期截止日之后连续纳入截至该日的全部对账日 | `gl_period` 记录纳入的对账日 seq 区间 `[from_day_seq, to_day_seq]`；区间内必须全部已封账（409 `period_day_unsealed`） |
| 首期以首日银行期初作为银行存款期初，另一方记入期初结转，其余科目零开始 | 首期 `银行存款.期初 = 首日 opening_cents`、`期初结转.期初 = -opening_cents`；后续各期逐科目（含门店付款明细账）承接上一期期末 |
| 每张凭证整数分、借贷相等、能查到触发它的原始业务记录 | `gl_voucher` 记 `source_type/source_ref`（flow/claim/reversal/classification + 流水号/认领号/冲回号/分类请求号），`GET /accounting/vouchers/{no}` 返回分录与来源，可继续用对账接口追查；落库前逐张校验借贷相等 |
| 银行扣款借待认领付款、贷银行存款；退款反向 | DEBIT→`BANK_DEBIT`、REFUND→`BANK_REFUND` 凭证 |
| 认领把金额从待认领付款转入门店付款，按原付款登记时的门店+合作方 ID 记明细账 | CLAIM 凭证分录取 `payable` 首次登记快照（`payee_store/payee_partner_id`）；之后改号、改引用、回执到达都不改变归属 |
| 退款/撤回引发的分摊冲回按原分摊归属转回待认领付款 | 每条 `recon_reversal` 一张 `REVERSAL_CLAWBACK`/`REVERSAL_WITHDRAW` 凭证：借待认领付款、贷门店付款（原分摊归属） |
| 退款本身把实际退回金额从待认领付款转回银行存款 | REFUND 凭证：借银行存款、贷待认领付款 |
| 原付款回执不触发资金凭证 | 回执只改指令状态，不生成任何凭证 |
| 其他收支以待分类收支作为银行存款的对方科目 | OTHER 流水→`BANK_OTHER` 凭证（流入 借银行存款/贷待分类收支；流出反之） |
| 已封账的其他收支可整笔分类，拆多科目且合计=原流水绝对值 | `POST /accounting/classifications`；流水日未封账 409 `class_flow_day_unsealed`、非 OTHER 409、合计不符 409 `class_split_mismatch`；流入只能分利息收入/其他收入、流出只能分银行手续费/其他费用 |
| 分类带自定请求号；修订须给同一流水上一次接受的请求号；过期修订或同号异内容拒绝，原样重送返回首次回执 | `request_no` 全局 UNIQUE + 内容指纹：同指纹幂等返回（200 `created:false`），异指纹 409 `classification_input_conflict`；`prev_request_no` 不等于该流水最近接受的请求号即 409 `class_stale_revision`（details 给期望值） |
| 发布时纳入本期及以前流水上所有未入账分类，按受理顺序计入 | 发布事务内取 `period_id IS NULL AND 流水日 seq ≤ 截止 seq` 的分类按自增 id（受理序）逐张入账；晚于截止的流水及其分类留待后期 |
| 首次分类从待分类收支转入指定科目；修订按各科目净变化记调账凭证，零变化只留记录 | 首次→`CLASSIFY` 凭证；修订→按科目 新-旧 差额生成 `CLASSIFY_ADJUST`（费用类增加记借/减少记贷，收入类反之，合计恒平衡）；差额全零则只回填分类的入账期间、不产生凭证 |
| 分类和修订都不再记银行存款；已入账分类及凭证仍可查 | 分类/调账凭证分录不含银行存款；`GET /accounting/classifications/{request_no}` 返回入账期间与凭证号 |
| 已发布期间按截止日重复取回相同内容；重复发布不重复入账 | `gl_period.cutoff_day UNIQUE`：同截止日再发布返回原期（200 `created:false`）；`GET /accounting/periods/{cutoff_day}` 永远返回同一组凭证与科目余额 |
| 失败的发布不占用期间或分类 | 全部校验先于落库；期间+凭证+科目余额+分类回填在**单个事务**内提交，失败整体回滚 |
| 截止日只能顺序向后 | 新截止日 seq ≤ 上期截止 seq 即 409 `period_cutoff_not_forward` |
| 发布与分类提交、银行封账并发时结果对应一致先后顺序 | 全部写操作与合作方/付款/对账共用同一把 `RLock` + 单 SQLite 事务：分类要么完整进入该期、要么完整留待下期；封账前发布必 409、封账后必成功 |
| 已有 SQLite 对账库直接走通首期 | 会计 6 张表全部 `CREATE TABLE IF NOT EXISTS` 增量建表；旧库的对账日/流水/认领原样参与首期发布（见升级测试） |

### 会计 HTTP API（均为 JSON；写入口要求 FORMAL）

```
POST /accounting/periods
  { "cutoff_day": "2026-12-02" }
  -> 201 发布（返回本期全部凭证 + 各科目期初/本期借贷/期末）
     200 同截止日重发（created:false, already_published:true）/ 409 各种期间规则

GET  /accounting/periods                      # 期间列表（纳入对账日、凭证数）
GET  /accounting/periods/{cutoff_day}         # 取回已发布期间（内容恒定）

POST /accounting/classifications
  首次：{ "request_no": "CLS-1", "bank_serial": "BK-FEE",
          "splits": [{"account": "银行手续费", "amount_cents": 500}] }
  修订：同上 + "prev_request_no": "CLS-1"
  -> 201 受理 / 200 原样重送 / 409 过期修订、同号异内容、合计不符等

GET  /accounting/classifications[?bank_serial=BK-FEE]   # 分类列表（可按流水过滤）
GET  /accounting/classifications/{request_no}           # 单次分类及入账凭证
GET  /accounting/vouchers/{voucher_no}                  # 凭证分录 + 原始业务记录来源
GET  /accounting/accounts                               # 科目表与最近一期期末（含门店付款明细账）
```

新增错误码：`period_cutoff_unsealed`、`period_cutoff_not_forward`、
`period_day_unsealed`、`class_target_not_other`、`class_flow_day_unsealed`、
`class_split_mismatch`、`class_stale_revision`、`classification_input_conflict`。

### 期间响应结构（节选）

```json
{ "seq": 1, "cutoff_day": "2026-12-02", "days": ["2026-12-01", "2026-12-02"],
  "vouchers": [ { "voucher_no": "JV-0000000001", "seq": 1, "kind": "BANK_DEBIT",
      "day": "2026-12-01",
      "source": {"type": "flow", "bank_serial": "BK-A", "flow_type": "DEBIT"},
      "lines": [ {"account": "待认领付款", "debit_cents": 60000, "credit_cents": 0},
                 {"account": "银行存款",   "debit_cents": 0, "credit_cents": 60000} ],
      "total_debit_cents": 60000, "total_credit_cents": 60000 } ],
  "accounts": [ { "account": "门店付款", "opening_cents": 0, "debit_cents": 140000,
      "credit_cents": 140000, "closing_cents": 0,
      "details": [ {"store": "S1", "partner_id": 1, "opening_cents": 0,
                    "debit_cents": 140000, "credit_cents": 140000,
                    "closing_cents": 0} ] } ],
  "totals": {"opening_cents": 0, "debit_cents": 0, "credit_cents": 0,
             "closing_cents": 0},
  "classifications_posted": ["CLS-1"] }
```

恒等式（任意已发布期间成立）：

```
每科目 期末 = 期初 + 本期借方 − 本期贷方        （借方正、贷方负）
全科目 Σ期初 = Σ期末 = 0，Σ借方发生 = Σ贷方发生
银行存款期末 = 截止日银行实报期末
待认领付款期末 = 全部已入账扣款的未认领池合计
```

### 会计数据模型（新增表，见 `contract_switch/db.py`）

```
gl_period(cutoff_day UNIQUE, seq, from_day_seq, to_day_seq,
          prev_period_id, bank_opening_cents)
gl_voucher(voucher_no UNIQUE[JV-0000000001], period_id, seq, kind, day,
           source_type, source_ref)              -- 原始业务记录指针
gl_voucher_line(voucher_id, line_seq, account, store, partner_id,
                debit_cents, credit_cents)       -- 门店付款带明细账维度
gl_period_account(period_id, account, opening/debit/credit/closing_cents)
gl_period_account_detail(period_id, account, store, partner_id,
                         opening/debit/credit/closing_cents)
gl_classification(request_no UNIQUE, flow_id, bank_serial, prev_request_no,
                  splits JSON, total_cents, fingerprint,
                  period_id, voucher_id)         -- 发布时回填入账位置
```

### 复跑测试与演示

```bash
python3 -I -m unittest discover -s tests -p "test_accounting_business.py" -v
python3 -I -m unittest discover -s tests -p "test_accounting_concurrency.py" -v
# 入账+更正全流程演示（首期发布/分类/修订调账/退款冲回/跨期承接/幂等重发）
python3 -I demo_accounting.py
```



## HTTP API（均为 JSON）

### 管理
- `POST /admin/seed` `{partners:[{store,partner_no,name}], details:[{store,partner_no,title}]}`
- `POST /admin/trial/start` — 冻结当前全部违规的具体参与者
- `POST /admin/activate` — 零违规才允许进入 FORMAL，否则 409 并附残留清单
- `GET  /admin/violations` — 阻碍正式启用的剩余旧关系

### 合作方
- `POST /partners` `{store,partner_no,name}`
- `GET  /stores/{store}/partners`、`GET /stores/{store}/partners/{no}` — 按门店查
- `GET  /partners/by-no/{no}` — 全局编号查，仅 FORMAL 开放
- `PATCH /partners/{id}` `{partner_no}`、`DELETE /partners/{id}`

### 明细（门店不可变，查询始终按原门店隔离）
- `POST /details` `{store,partner_no,title}`
- `GET  /stores/{store}/details[?partner_no=...]`、`GET /stores/{store}/details/{id}`
- `PATCH /details/{id}` `{partner_no}`、`DELETE /details/{id}`

### 整笔变更
`POST /changes`，请求体可含任意组合，按终态整体提交或整体回滚：

```json
{
  "partner_creates":   [{"store":"S1","partner_no":"N1","name":"x"}],
  "partner_renumbers": [{"id":1,"partner_no":"N2"}],
  "detail_creates":    [{"store":"S1","partner_no":"N1","title":"t"}],
  "detail_references": [{"id":7,"partner_no":"N2"}]
}
```

错误统一为 `4xx` + `{"error":{"code","message","details"}}`；`details` 中
`reason` 取 `new_violation` / `reintroduced_after_cleared`，可直接给运营解释。

## 关键设计说明

- **终态校验而非逐步校验**：服务把数据载入内存工作副本，执行完整请求后再调用
  `_find_violations`，因此互换编号等"中途必撞、终态合法"的请求不会误报。
- **快照按具体参与者冻结**：重号冻结到 `(store, partner_no)` 行级，孤儿冻结到
  `detail_id` 行级；同一编号被别的门店/别的明细引用不继承豁免。
- **并发**：进程内写锁串行化所有变更；SQLite 开 WAL + busy_timeout。`activate`
  与业务写不可能交叉出现在两个规则版本里——并发测试
  `test_activate_vs_cleanup_under_http` 专门压这条不变量。
- **不做通用方言迁移器**：schema 只针对本地 SQLite，见 `contract_switch/db.py`。

## 目录

```
contract_switch/
  db.py             # SQLite 连接、建表与旧库增量迁移（含对账 6 张表、会计 6 张表）
  errors.py         # 业务错误类型（三个服务共用）
  service.py        # 领域服务：阶段机、违规快照、终态校验、事务落库
  finance.py        # 财务付款：登记、批次抵扣、银行指令与回传、余额/批次查询
  reconciliation.py # 银行对账：对账日/流水/认领组/退款反序冲回/撤回/封账快照/差异
  accounting.py     # 会计入账：期间发布/复式凭证/科目余额/其他收支分类与调账
  http_app.py       # 标准库 HTTP 路由（含 /reconciliation、/accounting 及同义前缀）
tests/
  support.py                   # 临时库 + 真实 HTTP 服务夹具
  test_business.py             # 合作方契约端到端业务用例
  test_concurrency.py          # 启用与清理并发争抢、并发写审计
  test_finance_business.py     # 财务流程 20 个端到端业务用例
  test_finance_concurrency.py  # 并发开批/回传、重启持久化、金额守恒
  test_reconciliation_business.py     # 对账 22 个端到端业务用例（规则全链路+封账后幂等重放）
  test_reconciliation_concurrency.py  # 对账并发额度/幂等/混合守恒/重启快照/旧库升级
  test_accounting_business.py         # 会计入账 12 个端到端业务用例（期间/凭证/分类/调账/明细账）
  test_accounting_concurrency.py      # 发布/分类/封账并发一致性、重启持久化、旧对账库走通首期
demo_finance.py                # 财务付款全流程可执行演示（本地 JSON 银行交互）
demo_reconciliation.py         # 银行对账全流程可执行演示（拆扣/合扣/退款/撤回/快照）
demo_accounting.py             # 会计入账可执行演示（首期发布/分类/修订调账/跨期承接）
```
