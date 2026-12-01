# 合作方编号契约切换 · 试行后端

一个零外部依赖（仅 Python 3.11 标准库 + SQLite）的小型后端，支撑运营把合作方编号
契约从"按门店维护、明细可孤儿"切换到"编号跨门店唯一、明细必须引用本门店合作方"。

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
python3 -m contract_switch --db ./data/demo.db --port 8080

# 可复跑的业务测试（17 个，含并发争抢场景；-I 隔离环境，自动建临时库）
python3 -I -m unittest discover -s tests -v
# 或
bash run_tests.sh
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
  db.py          # SQLite 连接与建表
  service.py     # 领域服务：阶段机、违规快照、终态校验、事务落库
  http_app.py    # 标准库 HTTP 路由
tests/
  support.py            # 临时库 + 真实 HTTP 服务夹具
  test_business.py      # 15 个端到端业务用例
  test_concurrency.py   # 启用与清理并发争抢、并发写审计
```
