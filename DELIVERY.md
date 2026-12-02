# 交付报告：维修工单批量验收（闭馆巡查服务增量）

- 任务：在既有 FastAPI + SQLite 闭馆巡查服务上新增**批量验收 API**——同一轮试门
  可能落在多张维修工单的时段内，领班按批报验，每张单填单号、门号、试门起止时刻
  与所需轮数；按每扇门的已生效记录配轮（先看实际时刻、同刻按登记顺序；开门记录
  紧接关门记录且两条都在时段内含两端算一轮）；时段重叠能配齐就整批验收；配不齐 /
  批内单号重复 / 单号已验收则整批退回、不占用任何记录；每条记录只用一次；验收以
  存单时已生效的门记录为准；凭单号查验收当时用到的开关门记录；沿用 Docker Compose
  启动、从 /docs 演示。
- 交付位置：`/workspace`（git 仓库 `main` 分支；本次在基线归档之上新增/修改文件，
  未执行 git commit——用户未要求提交）。
- 结论：**26/26 自动化测试通过（基线 12 + 新增 14）；巡查主线 e2e 48/48、
  验收主线 e2e 40/40 通过；并发探针（验收与门岗上报并发）无 5xx、凭据单用成立**。
  任务点名的三个实测场景（时段重叠仍能验收、两批争用、补登后的凭据查询）全部
  在真实 uvicorn 服务上验证通过。Docker Compose 配置沿用基线并重新校验；
  本沙箱仍无 Docker 守护进程，容器级启动需在验收环境执行（见第 5 节）。

---

## 1. 实现概览

### 1.1 数据模型（`app/db.py`，新增三张表）

| 表 | 作用 | 关键字段 |
| --- | --- | --- |
| `acceptance_batches` | 验收批次（整批原子） | `order_count`、`actor`、`note`、`created_at` |
| `work_orders` | 已验收工单 | `order_no` 唯一、`door_id`、`window_start/end`（ISO 与 µs 排序键各一份）、`rounds_required`、`rounds_assigned`、`batch_id` |
| `acceptance_rounds` | 验收凭据（每轮用到的开/关记录） | `order_id`、`round_no`、`open_event_id` UNIQUE、`close_event_id` UNIQUE |

- `acceptance_rounds` 上两个 UNIQUE 约束在数据库层面落实“每条记录只能用一次”，
  并发批次撞记录时由约束兜底为 409 整批退回。
- 凭据只增不改：验收后不回写，之后的补登不改变已存凭据。

### 1.2 配轮引擎（`app/acceptance.py`，纯计算）

- `find_candidate_rounds(events, consumed_ids)`：在单扇门按
  `(occurred_us, reg_seq, id)` 排序的记录序列上扫描，`open` 后紧邻 `close`
  即配成一轮（扫描指针一次跳过两条）；含已占用记录的轮次被过滤。
  **配对结构只取决于完整记录序列**（“紧接”是物理时序关系），占用只影响可用性——
  因此补登给已占用记录“配上”新记录后，该记录仍不可复用。
- `allocate_door_rounds(rounds, demands)`：候选轮次即“槽位”，其 open/close 时刻
  均随序号单调，故每张单可用槽位是连续区间 `[L,R]`；按槽位时刻升序扫描、
  分给“可接且截止最早（R 最小，平局按报单先后）”的单。对区间需求这是最优
  分配（存在可行方案必能配齐），且结果确定。测试
  `test_allocation_prefers_tightest_window` 锁定该口径：宽窗口单报单在前也不会
  抢走窄窗口单唯一可用的轮次。

### 1.3 用例层与 API（`app/service.py`、`app/main.py`、`app/schemas.py`）

- `POST /api/acceptances`（201/409/404/422）：校验顺序为
  批内单号查重（409）→ 门存在性（404）→ 单号已验收（409）→ 按门分组整批配轮
  （配不齐 409，明细给出每单所需轮数与窗口内当前可用轮数）→ 全部配齐后
  **单事务**写入批次/工单/凭据。任一失败路径都不写库（“整批退回，不占用任何
  新记录”）；`IntegrityError` 兜底并发冲突并显式回滚。
- `GET /api/acceptances`：已验收工单列表（含每单轮次凭据）。
- `GET /api/acceptances/{order_no}`：凭单号查验收当时用到的开关门记录
  （动作/实际时刻/登记序/来源 live/backfill），未验收单号 404。
- 请求模型：`AcceptanceOrderIn`（单号规则、时段起止、轮数 ≥1、时段倒置 422）、
  `AcceptanceBatchCreate`（整批 1–200 单）。
- `/docs` 新增分组“5. 维修工单验收（批量配轮 / 凭据查询）”；首页看板新增
  “已验收工单”卡片与 JSON 入口；`/api/admin/reset` 现在同时清空验收数据。

### 1.4 顺带修复的两个基线缺陷（实测中发现）

1. **SQLite 连接线程安全**：uvicorn 线程池下依赖注入与端点可能运行在不同线程，
   并发时 `sqlite3.ProgrammingError`（500）。`db.connect()` 增加
   `check_same_thread=False`（连接按请求创建、随请求关闭，不跨请求共享，安全）。
   这是“配轮次时门岗上报照常入账”在并发下的前提。
2. **重置的循环外键**：`door_events.backfill_id` 与 `backfills.applied_event_id`
   互相引用，库中一旦存在已生效补登，`POST /api/admin/reset` 的 DROP 序列必然
   触发 `FOREIGN KEY constraint failed`（500，且库被删成半残）。`reset_all`
   改为先 `PRAGMA foreign_keys = OFF` 再按子到父顺序 DROP、最后恢复。
   回归测试：`test_reset_clears_acceptances`（含已生效补登 + 已验收工单时重置）。

### 1.5 需求逐条对照

| 题目要求 | 落地位置 / 验证 |
| --- | --- |
| 批量验收 API：单号、门号、试门起止、所需轮数 | `POST /api/acceptances`，`AcceptanceOrderIn` |
| 按每扇门已生效记录判断，先看实际时刻、同刻按登记顺序 | 排序键 `(occurred_us, reg_seq, id)`；测试 `test_same_timestamp_pairing_uses_registration_order` |
| 开门紧接关门、两条都在时段内（含两端）算一轮 | `find_candidate_rounds`；测试 `test_round_requires_open_immediately_followed_by_close`、`test_window_bounds_inclusive`（±1µs 边界） |
| 时段重叠，能给整批配齐就验收 | 整批最优分配；测试 `test_overlapping_windows_batch_accepted`；e2e 主线 A |
| 配不齐整批退回、不占用任何新记录 | 409 + 一行不写；测试 `test_shortage_rejects_whole_batch_and_consumes_nothing`；e2e 主线 B |
| 批内单号重复整批退回 | 409 `duplicates_in_batch`；测试 `test_duplicate_order_no_in_batch_rejected` |
| 单号已验收整批退回 | 409 `already_accepted`；测试 `test_already_accepted_order_no_rejected` |
| 配轮次时门岗上报照常入账，验收以存单时已生效记录为准 | 配轮+写库单事务；并发探针 90/90 上报 201、无 5xx；测试 `test_live_events_still_recorded_during_acceptance` |
| 每条记录只能用一次，即使后来的补登给它配上另一条记录 | 占用集合 + UNIQUE 约束；测试 `test_backfill_after_acceptance_keeps_credential_and_single_use`；e2e 主线 C 步骤 12 |
| 凭单号查验收当时用到的开关门记录 | `GET /api/acceptances/{order_no}`；e2e 主线 C 步骤 11 |
| 沿用 Docker Compose 启动、从 /docs 演示 | Compose/Dockerfile 未变仍适用；/docs 新增验收分组 |
| 交付前核对改动并实测三个场景 | 见第 2、3 节 |

---

## 2. 实测结果

### 2.1 自动化测试（pytest，26/26 通过）

命令：`/tmp/venv311/bin/python -m pytest tests/ -v`（Python 3.11.2，
fastapi 0.165.0 / pydantic 2.14.4 / httpx 0.29.0，与锁定依赖一致）。
基线 12 个用例全部保持通过；新增 14 个验收用例：

```
tests/test_acceptance.py::test_single_order_accept_and_credential_query PASSED
tests/test_acceptance.py::test_round_requires_open_immediately_followed_by_close PASSED
tests/test_acceptance.py::test_window_bounds_inclusive PASSED
tests/test_acceptance.py::test_same_timestamp_pairing_uses_registration_order PASSED
tests/test_acceptance.py::test_overlapping_windows_batch_accepted PASSED
tests/test_acceptance.py::test_allocation_prefers_tightest_window PASSED
tests/test_acceptance.py::test_shortage_rejects_whole_batch_and_consumes_nothing PASSED
tests/test_acceptance.py::test_duplicate_order_no_in_batch_rejected PASSED
tests/test_acceptance.py::test_already_accepted_order_no_rejected PASSED
tests/test_acceptance.py::test_two_batches_contend_records PASSED
tests/test_acceptance.py::test_backfill_after_acceptance_keeps_credential_and_single_use PASSED
tests/test_acceptance.py::test_live_events_still_recorded_during_acceptance PASSED
tests/test_acceptance.py::test_acceptance_validation_errors PASSED
tests/test_acceptance.py::test_reset_clears_acceptances PASSED
======================== 26 passed, 1 warning in 4.70s =========================
```

原始输出：[`docs/pytest-transcript.txt`](docs/pytest-transcript.txt)
（warning 仅为 Starlette 对新版 httpx 测试客户端的弃用提示，不影响结果）。

### 2.2 真实 HTTP 端到端实测（验收主线 40/40，巡查主线 48/48）

以全新 SQLite 库启动真实 uvicorn（命令与 Docker CMD 同款），依次运行
`scripts/e2e_acceptance.py` 与 `scripts/e2e_demo.py`。
原始记录：[`docs/e2e-acceptance-transcript.txt`](docs/e2e-acceptance-transcript.txt)、
[`docs/e2e-transcript.txt`](docs/e2e-transcript.txt)。

任务点名的三个实测场景，关键观察如下：

**(a) 时段重叠仍能验收（e2e 主线 A，步骤 1–4）**

- 门 `DA…` 登记 4 轮（R1–R4）；同批报两张单：A1 窗口覆盖 R2/R3 要 1 轮、
  A2 窗口覆盖 R3/R4 要 2 轮，两窗重叠 → **201 整批验收**；
- 确定性分配：A1 配到 R2，A2 配到 R3+R4，两单凭据无交集（每条记录只用一次）；
- `GET /api/acceptances/WO-…-A2` 返回验收当时用到的 4 条记录明细；
- 同步骤还验证：批内单号重复 409、单号已验收 409，且两次退回均未落单。

**(b) 两批争用（e2e 主线 B，步骤 5–8）**

- 门 `DB…` 有 2 轮；第一批 B1 要 1 轮 → 201，占用最早一轮；
- 第二批 B2 时段重叠、要 2 轮 → **409 整批退回**，明细“所需 2 轮、当前可用 1 轮”，
  B2 未落单（查询 404）；
- B2 改要 1 轮再报 → 201，配到剩余的 R2；B1 凭据仍是 R1 不变。

**(c) 补登后的凭据查询（e2e 主线 C，步骤 9–13）**

- 门 `DC…` 一轮（-100m 开 / -90m 关）验收给 C1；
- 补登一条 -95m 关门（落在 C1 凭据的开、关之间，使已占用的开门记录在时间线上
  “紧接”新记录）→ 补登成功；
- **凭据查询**：`GET /api/acceptances/WO-…-C1` 仍返回验收当时的开/关两条记录；
- **记录单用**：新单 C2 在同一时段要 1 轮 → 409（候选轮次含已占用记录，不可用），
  C2 未落单；
- 再补登一对全新开/关 → 新单 C3 用补登记录验收 201；C1 凭据第三次核对仍不变。

附加校验（步骤 14–15）：`open,open,close` 只算一轮；窗口恰好等于开/关时刻
（含两端）验收通过；未知门 404、时段倒置 422、轮数为 0 422、空批 422。

### 2.3 并发探针（“配轮次时门岗上报照常入账”）

对运行中的服务以 6 线程并发：3 线程发 90 条门岗上报、3 线程发 30 批验收。
结果（[`docs/concurrent-probe.txt`](docs/concurrent-probe.txt)）：

- 门岗上报 **90/90 全部 201**（照常入账）；
- 验收 201/409 均为正常业务结论（争用失败者整批退回），**无 5xx、无锁错误**；
- 全部落单工单的凭据记录 id 无重复（记录单用在并发下成立，UNIQUE 兜底）。

> 该探针同时暴露了基线的 SQLite 线程安全检查缺陷（并发下 500），
> 已修复（见 1.4-1），修复后探针通过。

### 2.4 README 演示序列核对

README 第 3 节的工单验收 curl 序列（重置 → 4 轮记录 → 重叠双单 201 →
凭单号查凭据 → 争用 409 → 补登新记录验收 → 凭据不变）已在运行中的服务上
逐步执行核对，输出与文档注释一致（WO-001→09:10/09:12 一轮，
WO-002→09:20/09:22、09:30/09:32 两轮，WO-003 409，WO-004 用补登记录 201，
WO-001 凭据不变）。巡查主线 curl 序列（基线）亦保持可用。

### 2.5 容器等价验证（因沙箱无 Docker）

- `docker-compose.yml` 与 `Dockerfile` 未改动，沿用基线校验结论
  （YAML 结构、端口、卷、健康检查）；
- 实测使用 Python 3.11 + 锁定依赖（fastapi 0.165.0 / uvicorn 0.55.0），
  启动命令与容器 CMD 完全一致；基线已在 Python 3.12（镜像同系）验证过同一
  依赖集可安装可启动，本次无新增依赖（`requirements.txt` 未变）。

## 3. 交付前核对（改动核对）

- `python -m compileall app scripts tests` 通过。
- 全量 pytest 26/26 通过；两个 e2e 脚本在最终代码、干净库上复跑
  48/48 与 40/40 通过；并发探针通过。
- 改动清单（相对基线归档）：
  - 新增：`app/acceptance.py`、`tests/test_acceptance.py`、
    `scripts/e2e_acceptance.py`、`docs/e2e-acceptance-transcript.txt`、
    `docs/concurrent-probe.txt`；
  - 修改：`app/db.py`（3 张新表、reset 修复、连接线程安全）、
    `app/service.py`（批量验收与凭据查询）、`app/schemas.py`（验收请求模型）、
    `app/main.py`（3 条路由、/docs 分组、看板卡片）、`app/__init__.py`
    （版本 1.1.0）、`README.md`、`DELIVERY.md`、`tests/test_acceptance.py` 回归、
    `docs/pytest-transcript.txt`、`docs/e2e-transcript.txt`、
    `test-results/pytest.txt`；
  - 未改动：`Dockerfile`、`docker-compose.yml`、`requirements.txt`、
    `app/adjudication.py`、`app/timeutil.py`、`tests/test_adjudication.py`、
    `tests/conftest.py`、`scripts/e2e_demo.py`。
- 未在 `/workspace` 留下任何 `*.db`（实测库均在 `/tmp`）。

## 4. 设计取舍（需要评审知晓的口径）

1. **“紧接”按完整记录序列判定**：配对结构不剔除已占用记录；占用只过滤可用性。
   这保证“补登给已占用记录配上新记录”不会释放该记录，也不会改变既有凭据。
2. **整批分配用最优匹配而非先到先得**：按“槽位时刻升序 + 截止最早优先”分配，
   只要存在可行配法就能验收（更贴合“能给整批配齐轮数就验收”）；同优先级按
   报单先后，结果确定。
3. **退回语义**：配不齐 / 批内单号重复 / 单号已验收统一 409 并在 `details`
   中给出结构化原因；未知门 404、参数非法 422（与基线错误风格一致）。
4. **验收快照**：凭据以事件 id 形式落库（门记录只增不删，内容不可变），
   查询时联表取出即“验收当时用到的记录”。
5. 批次内的工单不校验“同一单号在不同门/不同时段”之外的业务冲突（如窗口
   完全相同的两个不同单号允许同时验收，只要轮数配得齐）。

## 5. 未完成项 / 限制

1. **未在本沙箱实际执行 `docker compose up --build`**：环境中没有
   `docker`/`dockerd`，无 `/var/run/docker.sock`，user namespace 不可用，
   rootless Docker 无法搭建。已用“锁定依赖 + 与 Dockerfile 相同的 uvicorn
   启动命令 + Compose YAML 校验”做等价验证；**需在有 Docker 的验收环境执行
   一次 `docker compose up --build` 完成容器级验收**。
2. **并发探针为自研脚本而非正式压测**：验证了功能正确性（无 5xx、单用成立、
   上报不丢），未测吞吐量；高并发场景应迁移 PostgreSQL（SQLite 写串行化）。
3. **无身份认证**：领班/巡查员/验收人共用同一 API 面，未做角色与审计。
4. **验收不可撤销**：未提供作废/冲正接口（题目未要求）；如需，应新增
   “作废批次”接口并释放记录占用。
5. **未提交 git commit**：按约定仅在用户明确要求时提交。
