# 闭馆巡查服务：查空生效 · 开门触发复查 · 漏报补登重判 · 维修工单批量验收

用 **FastAPI + SQLite + Docker Compose** 实现的闭馆巡查后端。巡查员上报“查空”，
领班通过接口拿到**当前还得再巡的展厅**；系统按事件的**实际时刻**回放全部记录
（同一时刻按**登记顺序**），并完整实现“门全关查空才生效”“开门触发整个连通
区域重巡且关门不撤销”“漏报开关门可补登、补登成功后全量重判、失败维持原判定”。

在此之上还提供**维修工单批量验收**：同一轮试门可能落在多张工单的时段内，
领班按批报验——每张单填单号、门号、试门起止时刻与所需轮数；系统按每扇门的
已生效记录配轮（开门记录紧接关门记录、两条都在时段内含两端算一轮），整批
配齐才验收，每条门记录全库只用一次，凭单号可查到验收当时用到的开关门记录。

启动后打开 **<http://localhost:8000/docs>** 即可在 Swagger UI 中逐接口演示；
根路径 <http://localhost:8000/> 有一个简易状态看板。

---

## 1. 快速开始（Docker Compose，推荐）

```bash
# 在本目录（含 docker-compose.yml）执行
docker compose up --build

# 看到 uvicorn 启动后：
#   演示文档 : http://localhost:8000/docs
#   状态看板 : http://localhost:8000/
#   领班接口 : http://localhost:8000/api/foreman/halls
#   健康检查 : http://localhost:8000/api/health
```

- 数据库在容器内 `/data/museum.db`，由命名卷 `museum-patrol-data` 持久化；
  首次启动自动建表并写入演示拓扑（6 厅 4 门，初始无任何记录：各厅待查、门全关）。
- 端口 `8000`；停止：`docker compose down`；清空数据重来：`docker compose down -v`
  （或调用 `POST /api/admin/reset`，body `{"confirm": true}`）。

## 2. 本地直接运行（没有 Docker 时）

需要 Python 3.11+：

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 可选：跑自动化测试（需要 pytest、httpx）
pip install pytest httpx

uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或：python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MUSEUM_DB` | `museum_patrol.db`（当前目录） | SQLite 文件路径；Compose 中为 `/data/museum.db` |
| `MUSEUM_SEED` | `1` | 模块级启动时是否播种演示拓扑（`0` 关闭） |

## 3. 从 /docs 演示的推荐路线

Swagger 中按分组操作即可；也可以直接跑无人值守的端到端脚本（纯标准库）：

```bash
# 服务在 8000 上运行时（容器或本地均可，脚本在宿主机执行）
python3 scripts/e2e_demo.py --base-url http://localhost:8000        # 巡查主线（48 项断言）
python3 scripts/e2e_acceptance.py --base-url http://localhost:8000  # 工单验收主线（40 项断言）
```

脚本会创建带时间戳的独立展厅/门，自动验证两条主线并打印断言结果，
完整输出见 [`docs/e2e-transcript.txt`](docs/e2e-transcript.txt) 与
[`docs/e2e-acceptance-transcript.txt`](docs/e2e-acceptance-transcript.txt)。

手工 curl 最小演示（演示库已预置 A–F 六厅、D1–D4 四门；下面用一组自洽的
历史时刻，可反复执行，第 0 步会先重置）：

```bash
BASE=http://localhost:8000

# 0) 重置为干净演示拓扑（6 厅 A-F、4 门 D1-D4，无任何记录：各厅待查、门全关）
curl -s -X POST $BASE/api/admin/reset -H 'Content-Type: application/json' \
  -d '{"confirm": true}'

# 1) 初始：领班拿到 6 个待巡厅 [A,B,C,D,E,F]
curl -s $BASE/api/foreman/needs

# 2) 09:00 A 厅查空（D1 全关）-> 生效，A 销项，待巡变为 [B,C,D,E,F]
curl -s -X POST $BASE/api/checks -H 'Content-Type: application/json' \
  -d '{"hall_code":"A","occurred_at":"2026-12-01T09:00:00+00:00","inspector":"甲"}'

# 3) 09:10 打开 D1（A-B）。D1-D2-D3 把 A/B/C/D 连成同一拓扑连通区域，
#    其中 B/C/D 仍待查 -> 整个 {A,B,C,D} 重巡，A 由 clear 变回 awaiting_recheck
curl -s -X POST $BASE/api/door-events -H 'Content-Type: application/json' \
  -d '{"door_code":"D1","action":"open","occurred_at":"2026-12-01T09:10:00+00:00","actor":"门岗丙"}'
curl -s $BASE/api/foreman/needs

# 4) 09:30 巡查员对 A 报查空：09:20 的关门漏报尚未补登，已生效门记录里 D1 仍开，
#    本条查空被收单但判定不生效（记录保留，补登后会自动重判）
curl -s -X POST $BASE/api/checks -H 'Content-Type: application/json' \
  -d '{"hall_code":"A","occurred_at":"2026-12-01T09:30:00+00:00","inspector":"甲"}'

# 5) 补登 09:20 漏报的 D1 关门（pending；此刻领班查询仍只按已生效门记录判定）
curl -s -X POST $BASE/api/backfills -H 'Content-Type: application/json' \
  -d '{"door_code":"D1","action":"close","occurred_at":"2026-12-01T09:20:00+00:00","note":"对讲机故障漏报"}'
#    用上一步返回的 backfill.id 生效（重置后首个补登单 id 为 1）：
curl -s -X POST $BASE/api/backfills/1/apply

# 6) 重判结果：补齐的 09:20 关门早于 09:30 查空 -> A 的那条查空变为生效、A 销项；
#    链上剩 B,C,D 待巡；另一连通块 E,F 从未查空，仍在待巡列表
curl -s $BASE/api/foreman/needs
curl -s $BASE/api/checks | python3 -m json.tool | grep -E '"(id|hall_code|effective)"' | head -30

# 7) 补登失败示例：在开门时刻之前（08:00）补一条关门，时间线矛盾 -> HTTP 409，
#    补登单 rejected，门记录与领班判定保持不变
curl -s -i -X POST $BASE/api/door-events/backfill -H 'Content-Type: application/json' \
  -d '{"door_code":"D1","action":"close","occurred_at":"2026-12-01T08:00:00+00:00"}'
```

工单批量验收的最小演示（紧接上文的演示拓扑；先重置，再给 D1 登记 4 轮试门记录）：

```bash
BASE=http://localhost:8000
curl -s -X POST $BASE/api/admin/reset -H 'Content-Type: application/json' -d '{"confirm": true}'

# 1) D1 上报 4 轮试门记录：09:00/09:02、09:10/09:12、09:20/09:22、09:30/09:32
for spec in "open 09:00:00" "close 09:02:00" "open 09:10:00" "close 09:12:00" \
            "open 09:20:00" "close 09:22:00" "open 09:30:00" "close 09:32:00"; do
  set -- $spec
  curl -s -X POST $BASE/api/door-events -H 'Content-Type: application/json' \
    -d "{\"door_code\":\"D1\",\"action\":\"$1\",\"occurred_at\":\"2026-12-01T$2+00:00\"}" > /dev/null
done

# 2) 批量验收：WO-001 窗口 [09:05,09:25] 要 1 轮，WO-002 窗口 [09:15,09:35] 要 2 轮
#    两单时段重叠，整批能配齐 -> 201
#    -> WO-001 配到 09:10/09:12 一轮；WO-002 配到 09:20/09:22、09:30/09:32 两轮
curl -s -X POST $BASE/api/acceptances -H 'Content-Type: application/json' -d '{
  "actor": "领班-老赵",
  "orders": [
    {"order_no":"WO-001","door_code":"D1","window_start":"2026-12-01T09:05:00+00:00","window_end":"2026-12-01T09:25:00+00:00","rounds_required":1},
    {"order_no":"WO-002","door_code":"D1","window_start":"2026-12-01T09:15:00+00:00","window_end":"2026-12-01T09:35:00+00:00","rounds_required":2}
  ]}'

# 3) 凭单号查验收当时用到的开关门记录
curl -s $BASE/api/acceptances/WO-002

# 4) 两批争用：WO-003 在 [08:55,09:35] 要 2 轮 -> 只剩 09:00/09:02 一轮可用
#    -> 409 整批退回，不占用任何记录
curl -s -X POST $BASE/api/acceptances -H 'Content-Type: application/json' \
  -d '{"orders":[{"order_no":"WO-003","door_code":"D1","window_start":"2026-12-01T08:55:00+00:00","window_end":"2026-12-01T09:35:00+00:00","rounds_required":2}]}'

# 5) 补登一对新记录（10:00 开 / 10:02 关）-> WO-004 用补登的新记录验收
curl -s -X POST $BASE/api/door-events/backfill -H 'Content-Type: application/json' \
  -d '{"door_code":"D1","action":"open","occurred_at":"2026-12-01T10:00:00+00:00","note":"漏报补登"}'
curl -s -X POST $BASE/api/door-events/backfill -H 'Content-Type: application/json' \
  -d '{"door_code":"D1","action":"close","occurred_at":"2026-12-01T10:02:00+00:00","note":"漏报补登"}'
curl -s -X POST $BASE/api/acceptances -H 'Content-Type: application/json' \
  -d '{"orders":[{"order_no":"WO-004","door_code":"D1","window_start":"2026-12-01T09:58:00+00:00","window_end":"2026-12-01T10:05:00+00:00","rounds_required":1}]}'

# 6) 再查 WO-001：补登之后凭据仍是验收当时的那对记录
curl -s $BASE/api/acceptances/WO-001
```

> 时间戳也可以不传（默认服务器当前时刻）；补登必须显式给出漏报事件的**实际时刻**。
> 同一时刻的事件用相同 ISO 时间即可，系统按全局登记序号 `reg_seq` 定先后。

## 4. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 中文状态看板（HTML） |
| GET | `/docs` | Swagger 演示文档 |
| GET | `/api/health` | 健康检查 |
| POST | `/api/halls` | 登记展厅（初始即待查） |
| GET | `/api/halls` | 展厅列表 |
| POST | `/api/doors` | 登记门，指定 `hall_a_code`/`hall_b_code`（门连着哪两个厅） |
| GET | `/api/doors` | 门列表（含两端编码） |
| POST | `/api/door-events` | 实时上报开关门（立即作为已生效门记录） |
| GET | `/api/door-events` | 开关门记录（按实际时刻+登记序） |
| POST | `/api/checks` | 巡查员报查空（始终收单；返回本次是否生效） |
| GET | `/api/checks` | 查空记录及回放后的生效结论 |
| POST | `/api/backfills` | 提交补登申请（`pending`，不改变当前判定） |
| GET | `/api/backfills` | 补登单列表 |
| POST | `/api/backfills/{id}/apply` | 校验并生效补登；失败驳回（409），原判定不变 |
| POST | `/api/backfills/{id}/cancel` | 取消 pending 补登单 |
| POST | `/api/door-events/backfill` | 一步式补登（申请+生效；失败 409 且不写门记录） |
| POST | `/api/acceptances` | **批量验收维修工单**：整批配齐轮数才验收（201），否则整批退回（409） |
| GET | `/api/acceptances` | 已验收工单列表（含每单轮次凭据） |
| GET | `/api/acceptances/{order_no}` | **凭单号查验收当时用到的开关门记录** |
| GET | `/api/foreman/needs` | **领班极简接口：还得再巡的展厅编码** |
| GET | `/api/foreman/halls` | 领班完整快照（每厅状态/依据、门状态、查空判定、触发链、pending 补登） |
| POST | `/api/admin/reset` | 演示重置（需 `{"confirm": true}`） |

## 5. 判定语义（实现口径）

1. **统一时间线**：开关门记录与查空记录共用全局单调登记序号 `reg_seq`；
   每条记录带实际时刻 `occurred_us`（UTC 微秒）。回放排序键为
   `(occurred_us, reg_seq)` —— 先按实际时刻，同一时刻按登记顺序。
   见 [`app/adjudication.py`](app/adjudication.py) 的 `recompute()`。
2. **初始状态**：所有展厅 `needs_patrol=true`（`pending`），所有门 `closed`。
3. **查空生效条件**：回放至该查空的逻辑位置时，该厅所有关联门均为关闭；
   否则该条查空标记 `effective=false` 并记录原因，且不改变待巡状态。
   查空记录永远保留，补登重判时会重新计算其结论。
4. **开门触发复查**：每条 `open` 记录回放后，取该门在“门—厅拓扑图”中的
   **静态连通分量**（门表的每条边就是“门连着的两个厅”，BFS 求分量）。
   若分量内任一厅此刻仍需巡查，则分量内**所有厅**置为待巡（`awaiting_recheck`），
   并在快照 `triggers` 与各厅 `reasons` 中留下触发依据。
5. **关门不撤销**：`close` 只把该门状态置为关闭，不清除任何复查标记；
   只有之后在“全部门关闭”的时刻收到对该厅的生效查空，才会销项。
6. **补登与重判**：
   - `POST /api/backfills` 只创建 `pending` 补登单，**不写** `door_events`，
     所以领班查询仍严格按已生效门记录判定；补登期间查空照常受理。
   - `apply` 时做确定性时间线校验：把候选事件放回其实际时刻位置，
     用既有记录折叠出此前门状态，要求 `open` 前为 closed、`close` 前为 open，
     并拒绝同一门/动作/时刻的重复记录。校验失败 → 补登单 `rejected`（留原因）、
     返回 409、不新增门记录，查询结论与原门记录完全一致。
   - 校验通过 → 写入 `source='backfill'` 的门记录并把补登单置 `applied`；
     此后任何领班查询都从全部 `door_events` + 全部 `check_records` 全量回放，
     等价于“用补齐的门记录及此前收到的全部查空重判”。

> 口径说明：题目中“相通的厅 / 连通区域”按门表定义的**拓扑连通分量**实现
> （门是否关闭不改变“这扇门连着哪两个厅”的拓扑关系；开门是触发时机，
> 开关状态用于查空生效判定）。若业务上希望只按“当前开着的门”做动态连通，
> 只需调整 `app/adjudication.py` 中开门分支的分量计算（约 10 行），
> 测试 `test_static_component_propagates_transitively` 锁定了当前口径。

### 5.1 工单验收语义（实现口径）

1. **一轮的判定**：取该门全部已生效门记录（`door_events`，含补登成功的记录），
   按 `(实际时刻 occurred_us, 登记序 reg_seq)` 排序；一条 `open` 记录**紧接**
   一条 `close` 记录（排序后相邻的两条）构成一轮，且两条的实际时刻都落在
   工单时段 `[window_start, window_end]` 内（**含两端**）。
   例：`open, open, close` 只算一轮（后两条）；单独的 `close` 或末尾未配对
   的 `open` 都不算。
2. **整批原子**：一批工单统一配轮——全部配齐才在**单个事务**里写入批次、
   工单与凭据（验收 201）；任一单配不齐、批内单号重复、或单号已验收，
   整批退回（409），一行不写、不占用任何记录。
3. **每条记录只用一次**：已被验收工单占用的开/关门记录不再参与后续任何
   批次（`acceptance_rounds` 上 `open_event_id`/`close_event_id` 的 UNIQUE
   约束兜底）。配对结构先在完整记录序列上确定，再过滤含已占用记录的轮次——
   所以后来的补登即使给某条已占用记录“配上了”另一条记录，该记录也不可复用。
4. **时段可重叠**：同一批内多张单的时段（甚至同一扇门）可以重叠，只要整批
   能配齐就验收。分配按“槽位（候选轮次）时刻升序扫描、分给当前可接且时段
   截止最早的单”进行——对区间需求是最优分配（存在可行方案时必能配齐），
   且结果确定（同优先级按报单先后）。
5. **验收时点**：配轮与写库在同一事务内完成，验收以存单时已生效的门记录
   为准；配轮期间门岗上报、补登照常入账（互不影响，SQLite 行级写入串行化，
   并发冲突由 UNIQUE 约束兜底为 409 整批退回）。已验收的凭据只增不改，
   之后的补登不改变已配凭据。
6. **凭据查询**：`GET /api/acceptances/{order_no}` 返回验收当时配定的每轮
   开/关门记录（含动作、实际时刻、登记序、来源 live/backfill）。

## 6. 测试与实测

```bash
# 单元/接口测试（26 个用例，FastAPI TestClient + 临时 SQLite）
pip install pytest httpx
python -m pytest tests/ -v
# 最近一次结果：26 passed，见 docs/pytest-transcript.txt

# 对运行中的服务做端到端断言：巡查主线 48 项 + 工单验收主线 40 项
python3 scripts/e2e_demo.py --base-url http://localhost:8000
python3 scripts/e2e_acceptance.py --base-url http://localhost:8000
# 最近一次结果：48/48、40/40 全部通过，
# 见 docs/e2e-transcript.txt 与 docs/e2e-acceptance-transcript.txt
```

交付说明（实现细节、实测过程与未完成项）见 [`DELIVERY.md`](DELIVERY.md)。

## 7. 目录结构

```
app/
  main.py          FastAPI 应用、路由、中文看板、异常处理
  schemas.py      请求模型（含 /docs 字段说明）
  db.py           SQLite schema、连接、全局登记序号、演示拓扑播种、重置
  adjudication.py 事件回放 / 全量重判核心（纯只读计算）
  acceptance.py   工单验收配轮引擎：候选轮次配对 + 整批最优分配（纯计算）
  service.py      用例层：登记、补登状态机与时间线校验、批量验收与凭据查询
  timeutil.py     实际时刻解析与排序键
scripts/
  e2e_demo.py       巡查主线端到端实测脚本（48 项断言）
  e2e_acceptance.py 工单验收主线端到端实测脚本（40 项断言）
tests/
  test_adjudication.py  巡查判定规则/接口测试（12 个用例）
  test_acceptance.py    工单批量验收规则/接口测试（14 个用例）
  conftest.py
Dockerfile        python:3.12-slim + uvicorn，含 HEALTHCHECK
docker-compose.yml  服务 + 命名卷 + 端口 + 健康检查
requirements.txt  固定版本依赖
docs/             实测记录（pytest / e2e / 并发探针原始输出）
```
