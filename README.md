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

# 可复跑的业务测试（42 个，含并发争抢、重启持久化场景；-I 隔离环境，自动建临时库）
python3 -I -m unittest discover -s tests -v
# 或
bash run_tests.sh

# 财务全流程演示（临时库起真实 HTTP 服务，含本地 JSON 银行请求/回传）
python3 -I demo_finance.py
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
  db.py          # SQLite 连接、建表与旧库增量迁移
  errors.py      # 业务错误类型（两个服务共用）
  service.py     # 领域服务：阶段机、违规快照、终态校验、事务落库
  finance.py     # 财务付款：登记、批次抵扣、银行指令与回传、余额/批次查询
  http_app.py    # 标准库 HTTP 路由
tests/
  support.py                   # 临时库 + 真实 HTTP 服务夹具
  test_business.py             # 合作方契约端到端业务用例
  test_concurrency.py          # 启用与清理并发争抢、并发写审计
  test_finance_business.py     # 财务流程 20 个端到端业务用例
  test_finance_concurrency.py  # 并发开批/回传、重启持久化、金额守恒
demo_finance.py                # 财务全流程可执行演示（本地 JSON 银行交互）
```
