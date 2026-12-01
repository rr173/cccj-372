# 合作方编号契约切换 · 试行后端

一个零外部依赖（仅 Python 3.11 标准库 + SQLite）的小型后端，支撑两件事：

1. 运营把合作方编号契约从"按门店维护、明细可孤儿"切换到
   "编号跨门店唯一、明细必须引用本门店合作方"；
2. **合作方编号正式启用（FORMAL）后，财务从现有门店明细生成付款批次**：
   应付/预付款登记、预付款抵扣、银行付款指令与回传。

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

# 可复跑的业务测试（70 个，含并发争抢、重启持久化、旧库升级场景；-I 隔离环境，自动建临时库）
python3 -I -m unittest discover -s tests -v
# 或
bash run_tests.sh

# 财务全流程演示（临时库起真实 HTTP 服务，含本地 JSON 银行请求/回传）
python3 -I demo_finance.py

# 银行对账全流程演示（拆扣/合扣/退款反序冲回/撤回改配/封账快照对比）
python3 -I demo_reconciliation.py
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
# 全部 70 个测试（原 42 + 对账业务 22 + 对账并发/重启/旧库升级 6），临时库、-I 隔离
bash run_tests.sh
python3 -I -m unittest discover -s tests -p "test_reconciliation_business.py" -v
python3 -I -m unittest discover -s tests -p "test_reconciliation_concurrency.py" -v
# 对账全流程演示（临时库起真实 HTTP，含拆扣/合扣/次日退款/撤回改配/快照对比）
python3 -I demo_reconciliation.py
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
  db.py             # SQLite 连接、建表与旧库增量迁移（含对账 6 张表）
  errors.py         # 业务错误类型（两个服务共用）
  service.py        # 领域服务：阶段机、违规快照、终态校验、事务落库
  finance.py        # 财务付款：登记、批次抵扣、银行指令与回传、余额/批次查询
  reconciliation.py # 银行对账：对账日/流水/认领组/退款反序冲回/撤回/封账快照/差异
  http_app.py       # 标准库 HTTP 路由（含 /reconciliation 及同义前缀）
tests/
  support.py                   # 临时库 + 真实 HTTP 服务夹具
  test_business.py             # 合作方契约端到端业务用例
  test_concurrency.py          # 启用与清理并发争抢、并发写审计
  test_finance_business.py     # 财务流程 20 个端到端业务用例
  test_finance_concurrency.py  # 并发开批/回传、重启持久化、金额守恒
  test_reconciliation_business.py     # 对账 22 个端到端业务用例（规则全链路+封账后幂等重放）
  test_reconciliation_concurrency.py  # 对账并发额度/幂等/混合守恒/重启快照/旧库升级
demo_finance.py                # 财务付款全流程可执行演示（本地 JSON 银行交互）
demo_reconciliation.py         # 银行对账全流程可执行演示（拆扣/合扣/退款/撤回/快照）
```
