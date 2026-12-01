# Device Heartbeat Online Migration & Delivery API

设备心跳周期从**整秒**迁移到**毫秒**的在线迁移服务，同时提供心跳设置的**目标下发与回执确认**闭环：旧版配置器（v1，秒）和新版配置器（v2，毫秒）在整个迁移期间同时可读写；值班员保存后，设备领取当前目标（编号 + 启停 + 实际毫秒周期），凭本机领过的编号发回执，服务按目标版本先后推进确认，查询接口同时返回当前目标、最后确认的配置与当前目标是否已确认。迁移按批进行、可查剩余条数、重启后续迁。

技术栈：FastAPI + SQLite（WAL 模式），Docker Compose 一键启动。

---

## 1. 数据模型与迁移思路

旧库（见 `sample/legacy_devices.db`，只按秒存）：

```text
devices(id, name UNIQUE, heartbeat_period INTEGER /* 秒 */, enabled, revision)
```

服务启动时做**只增不改**的在线升级：

```text
devices(..., heartbeat_period INTEGER, heartbeat_period_ms INTEGER NULL, enabled, revision)
migration_state(id CHECK(id=1), last_migrated_id, updated_at)
```

- `heartbeat_period_ms` 为 NULL 表示该行尚未回填，是迁移的唯一判据；
- `migration_state.last_migrated_id` 是高水位检查点，与每批转换在**同一事务**提交，重启后从下一行继续；
- 回填 SQL 只更新 `heartbeat_period_ms`，**不碰 `revision`、也不碰目标表**——纯单位换算不是配置修改，原目标编号与配置原样保留；
- 回填条件带 `heartbeat_period_ms IS NULL`，任何已保存（v1/v2 写入）的周期都不会被覆盖。

两列始终同步维护：v2 写毫秒时，秒列写 `ceil(ms/1000)`；v1 写秒时，毫秒列写 `秒*1000`。因此迁移完成后旧版 API 照常可用。

### 1.1 目标下发与回执表（本次新增）

```text
device_targets(device_id PK/FK, target_no /* 每设备单调递增的目标编号，从 1 开始 */,
               heartbeat_period_ms /* 该版实际毫秒周期 */, enabled, source /* v1|v2|bootstrap */, updated_at)
device_claims(device_id, target_no, heartbeat_period_ms /* 领取时的配置快照 */,
              enabled, claimed_at, claim_times, PRIMARY KEY(device_id, target_no))
device_confirmations(device_id PK/FK, last_confirmed_no, heartbeat_period_ms, enabled, updated_at)
device_ack_log(id, device_id, target_no, advanced, result /* advanced|duplicate|older */, received_at)
```

关键语义：

- 每个设备**只保留一行当前目标**。每次被接受的 v1/v2 保存都在同一个事务里把 `target_no + 1` 并覆盖配置；**改回旧值也得到新编号**（编号按版本序列推进，不按内容复用）；v1 原样秒数回存但只改启停，同样推进目标。
- 首次被领取/查询时若还没有目标行，就用设备现有配置物化出编号 1 的 `bootstrap` 目标（未回填行按 `秒*1000` 取实际毫秒）。
- 没被领过的中间版本会被下一次改配覆盖，**不在任何表中累积**；`device_claims` 只记录设备真正领过的编号。
- 回执只能引用 `device_claims` 中存在的 `(device_id, target_no)`——即“本机领过的编号”；领取记录落 SQLite，服务重启后仍可处理此前领取的回执。
- 确认状态只按编号大小单调推进：回执编号 `> last_confirmed_no` 才记为最后确认（配置取领取快照，所以旧目标晚到也能还原其配置）；相同编号为重复、更小为更早，均保持原确认结果。
- `current_confirmed = (last_confirmed_no == 当前 target_no)`。

## 2. 并发与修订号规则

| 规则 | 实现 |
|---|---|
| 两版保存都必须带所见 `revision` | PUT body 必填 `revision`；与库内不一致整笔拒绝，返回 `409`，一行都不改（含目标版本） |
| 回填不得覆盖已保存配置 | 回填只选 `heartbeat_period_ms IS NULL` 的行，UPDATE 同样带该条件 |
| 纯转换不改修订号、不动目标 | 回填 UPDATE 列表中没有 `revision`，也不写 `device_targets` |
| 旧版读到向上取整的秒数 | v1 读取统一 `ceil(ms/1000)` |
| 旧版原样回存（秒数没变） | 只更新 `enabled`，保留真实毫秒周期，**不 bump devices.revision**；但**目标编号 +1** |
| 旧版改了秒数 | 秒→毫秒覆盖真实周期，revision +1，目标编号 +1 |
| 新版按毫秒读写 | v2 以 `heartbeat_period_ms` 为权威值，revision +1，目标编号 +1 |
| 改回旧值 | 配置值与历史版本相同，目标仍分配新编号 |
| 领取与改配并发 | 领取在 `BEGIN IMMEDIATE` 中读取单行 `device_targets`，编号与配置来自同一行；保存与设备更新、目标推进在同一事务提交 |
| 回执乱序/重复 | 按 `target_no` 单调比较，advanced/duplicate/older 全部留痕到 `device_ack_log` |
| 迁移期间两版照常读写、设备离线也能保存 | 所有读写与回填互不阻塞（SQLite WAL + 行级条件更新 + 乐观锁 + busy_timeout） |

## 3. API 一览

### v1 旧版配置器（秒）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/devices` | 列表，周期为向上取整的秒；每项带当前 `target_no` |
| GET | `/api/v1/devices/{id}` | 单台 |
| POST | `/api/v1/devices` | 新建：`{name, heartbeat_period(秒), enabled}`，同时建立目标 1 |
| PUT | `/api/v1/devices/{id}` | 保存：`{revision, heartbeat_period(秒), enabled}`，revision 过期 → 409；成功响应带新 `target_no` |

### v2 新版配置器（毫秒）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v2/devices` | 列表，周期为毫秒（未回填行读取时即时换算，不落库）；每项带当前 `target_no` |
| GET | `/api/v2/devices/{id}` | 单台 |
| POST | `/api/v2/devices` | 新建：`{name, heartbeat_period_ms, enabled}`，同时建立目标 1 |
| PUT | `/api/v2/devices/{id}` | 保存：`{revision, heartbeat_period_ms, enabled}`，revision 过期 → 409；成功响应带新 `target_no` |

### 目标领取 / 回执 / 查询（本次新增，版本中立）

| 方法 | 路径（主） | 说明 |
|---|---|---|
| POST/GET | `/api/devices/{id}/claim` | 设备领取当前目标；返回 `target_no`（亦以 `version`/`number`/`id` 等别名给出）、`enabled`、`heartbeat_period_ms`（实际毫秒）、`heartbeat_period`（向上取整秒）、`repeated`/`claim_times`。重复领取同一目标沿用原编号，幂等 |
| POST | `/api/devices/{id}/ack` | 回执：body `{"target_no": N}`（也接受 `version`/`number`/`id`/`target_id`/camelCase 等字段，或 `{"target": {...}}` 嵌套）；只接受本机领过的编号，否则 `404`；返回 `result = advanced\|duplicate\|older`、`advanced` 及最新查询视图 |
| GET | `/api/devices/{id}/delivery` | 值班员查询：`current_target`（当前目标）、`last_confirmed`（最后确认的配置，可为 `null`）、`current_confirmed`（当前目标是否已确认），另含 `last_confirmed_no`、`claimed_target_nos`、`claims`、`receipts` |
| GET | `/api/delivery` | 全部设备的投递状态总览 |
| POST | `/api/claims` | 顶层领取资源，body 带 `{"device_id": N}`（等价于 `/api/devices/{id}/claim`） |
| POST | `/api/receipts` | 顶层回执资源，body 带 `{"device_id": N, "target_no": M}`（等价于 `/api/devices/{id}/ack`） |

另有 `app/routers/receipts.py` 作为 `delivery` 路由的兼容别名模块（重新导出同一 `router` 与处理器，不在 `main` 中重复挂载）。

兼容别名（同一处理器，方便不同固件/看板对接）：

- 领取：`/api/v1/devices/{id}/claim`、`/api/v2/devices/{id}/claim`、`/api/devices/{id}/pull`、`/api/delivery/{id}/claim`（均支持 POST 与 GET）；
- 回执：`/api/v1|v2/devices/{id}/ack`、`/api/devices/{id}/receipt`、`/api/v1|v2/devices/{id}/receipt`、`/api/devices/{id}/receipts`、`/api/devices/{id}/confirm`、`/api/delivery/{id}/ack`、`/api/receipts/{id}`；回执路径的 GET 等价于查询视图；
- 查询：`/api/v1|v2/devices/{id}/delivery`、`/api/devices/{id}/confirmation(s)`、`/api/devices/{id}/status`、`/api/devices/{id}/target`、`/api/v1|v2/devices/{id}/target`、`/api/delivery/{id}`、`/api/receipts/{id}`。

领取响应示例：

```json
{
  "device_id": 1,
  "target_no": 1, "version": 1, "number": 1, "id": 1,
  "enabled": true,
  "heartbeat_period_ms": 1500,
  "heartbeat_period": 2,
  "source": "v2",
  "claimed_at": "2026-12-01 19:40:42",
  "repeated": false,
  "claim_times": 1,
  "current_confirmed": false,
  "last_confirmed_no": null
}
```

查询响应（乱序回执后的典型状态）：

```json
{
  "device_id": 1,
  "current_target": {"target_no": 4, "enabled": true, "heartbeat_period_ms": 1500, "...": "..."},
  "last_confirmed": {"target_no": 4, "enabled": true, "heartbeat_period_ms": 1500},
  "last_confirmed_no": 4,
  "current_confirmed": true,
  "claimed_target_nos": [1, 2, 3, 4],
  "receipts": [{"target_no": 4, "advanced": false, "result": "duplicate"}, "..."]
}
```

### 运维迁移接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/migration/status` | 总数、已迁、剩余、高水位、是否完成 |
| GET | `/admin/migration/remaining` | 仅返回 `{remaining_rows, done}`，便于轮询 |
| POST | `/admin/migration/run` | body `{"batch_limit": N}`，本批最多迁 N 条；省略时用 `DEFAULT_BATCH_LIMIT`；超过 `MAX_BATCH_LIMIT` 返回 422 |

另：`GET /health` 健康检查；`GET /docs` Swagger UI（包含全部领取/回执/查询路由）。

## 4. Docker Compose 启动

```bash
docker compose up --build
# 首次启动自动把镜像内的旧库样例复制到命名卷 device_data，再执行在线升级
```

服务监听 `http://localhost:8000`。重启容器会复用卷中的库，回填从检查点继续、领取与回执记录也保留；想从头演示可执行 `docker compose down -v` 后再 up。

可用环境变量：`DB_PATH`、`DEFAULT_BATCH_LIMIT`（默认 3，便于观察分批）、`MAX_BATCH_LIMIT`（默认 10000）。

## 5. API 演示

容器（或本地服务）启动后：

```bash
./scripts/demo.sh                 # 迁移/两版读写/409/回填全流程（默认 http://localhost:8000）
./scripts/demo_receipts.sh        # 领取、回执、查询 + 改配与乱序回执全流程
BASE_URL=http://127.0.0.1:8000 ./scripts/demo_receipts.sh
DEMO_RESTART=1 ./scripts/demo_receipts.sh   # 额外执行 docker compose restart 并验证重启后回执
```

`demo_receipts.sh` 以设备 1 为例，动态读取 revision 与编号，可重复运行（编号持续递增），覆盖：

1. v2 保存 1500 ms → 目标 1；保存后查询（未确认）；
2. 领取得到 `编号=1 周期=1500ms 启用=True`，重复领取沿用编号；
3. 回执 1 → `advanced`，查询 `current_confirmed=true`；
4. v1 原样秒数回存只关启停 → 目标 2（revision 不变）；v2 改 2500 ms → 目标 3；v2 改回 1500 旧值 → 目标 4（同配置新编号）；每版均领取；
5. 乱序回执：晚到的旧目标 2（比上次确认的 1 新 → 记为最后确认）→ 最新 4（推进）→ 重复 4（duplicate）→ 更早的 3、1（older，结果不变）；
6. 回执从未领取的 999 → `404`，确认结果不变；
7. 可选：`docker compose restart` 后重复回执仍被处理。

也可以手动三条请求走一遍核心闭环：

```bash
# 值班员保存（revision 先用 GET /api/v2/devices/1 取得）
curl -X PUT localhost:8000/api/v2/devices/1 -H 'Content-Type: application/json' \
  -d '{"revision": 1, "heartbeat_period_ms": 1500, "enabled": true}'
# 设备领取
curl -X POST localhost:8000/api/devices/1/claim -H 'Content-Type: application/json' -d '{}'
# 设备回执（编号用上一步返回的 target_no）
curl -X POST localhost:8000/api/devices/1/ack -H 'Content-Type: application/json' -d '{"target_no": 1}'
# 值班员查询
curl localhost:8000/api/devices/1/delivery
```

## 6. 本地开发与自测

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt

python scripts/create_sample_db.py sample/legacy_devices.db   # 重新生成旧库样例
python -m pytest -q                                          # 39 个自测用例（21 迁移/两版 + 18 下发回执）

# 本地起服务（不依赖 Docker）
DB_PATH=/tmp/devices.db python -m uvicorn app.main:app --reload
# 另开终端
./scripts/demo_receipts.sh
```

`tests/test_delivery.py` 覆盖：领取字段与重复沿用编号、未知设备 404、查询三要素与未确认态、裸设备基线物化、两版改配/改回旧值/ v1 只改启停/未回填行、陈旧 revision 不产生目标、回填保留原目标且不为未保存设备建目标、离线多次保存不累积中间版本、回执领取校验与设备隔离、乱序/重复/更早回执的单调结果与日志、别名路径与 `id` 字段、顶层 `/api/claims`、`/api/receipts` 与 `receipts` 兼容模块、总览、**重启后领取/回执仍有效**、领取与并发改配的一致性压力测试。

## 7. 目录结构

```text
app/
  config.py              # 环境变量配置
  database.py            # 连接、在线 DDL、两版读写、乐观锁、分批回填；目标/领取/确认/回执的数据层
  schemas.py             # 请求/响应模型与校验（DeviceV1/V2 增加 target_no）
  main.py                # 应用工厂，启动时幂等升级库结构，挂载全部路由
  routers/
    devices_v1.py        # 旧版 API（秒，向上取整），保存同事务推进目标
    devices_v2.py        # 新版 API（毫秒），保存同事务推进目标
    migration.py         # 运维迁移接口
    delivery.py          # 领取 / 回执 / 查询（主路径 + v1/v2 及多种命名别名 + 顶层资源）
    receipts.py          # delivery 路由的兼容别名模块
sample/legacy_devices.db # 只按秒存的旧库样例（10 台设备，无 ms 列）
scripts/create_sample_db.py
scripts/demo.sh          # 迁移与两版 API 演示
scripts/demo_receipts.sh # 领取、回执、查询 + 改配/乱序回执演示
tests/                   # pytest：迁移机制 / v1 / v2 / 并发冲突 / 下发回执，共 39 例
docker/entrypoint.sh     # 首次启动播种旧库样例，之后复用现有库
Dockerfile, docker-compose.yml
```

## 8. 交付说明

**已实现**：在原有在线迁移服务之上，完整实现心跳设置的目标下发与回执闭环——每设备单调目标编号（两版任何被接受的保存都在同一事务推进，v1 仅改启停、改回旧值均生效；纯单位回填不碰目标）；领取返回同版的编号/启停/实际毫秒周期且重复领取沿用编号，`BEGIN IMMEDIATE` + 单行读取保证领取与改配并发时编号与配置同版；离线保存不受影响，未领取的中间版本覆盖不累积；回执只接受本机领过的编号并持久化领取记录，重启可处理；确认按编号先后单调推进，旧目标晚到且新于上次确认时记为最后确认，重复/更早保持结果并留痕；查询同时返回当前目标、最后确认配置与 `current_confirmed`；新增 18 个 pytest 用例（全套 39/39 通过，连续 5 轮无抖动）、`scripts/demo_receipts.sh` 演示脚本与 README 文档；Compose 文件经 Compose v2.32.4 `config` 校验通过，`.dockerignore` 排除本地 `.venv`。

**已验证**：

- `python -m pytest -q`：39/39 通过（原 21 例全部保持通过，含并发回填/读写与重启续迁），连跑 5 轮稳定；
- 用真实 uvicorn 进程 + 旧库样例（无 ms 列、无新表）启动，`scripts/demo_receipts.sh` 全程 exit 0：T1→T4 改配、重复领取、乱序回执（advanced/duplicate/older）、999 回执 404、最终 `current_confirmed=true` 均符合预期；脚本重复运行编号正确续增；
- 原 `scripts/demo.sh` 对全新库真实跑通，两个预期 409 出现、回填 `done=true`，且其三次成功保存对应目标 1/2/3、最终配置 42000 ms；
- **真实进程重启**（杀掉 uvicorn 再以同一 DB 文件启动）后：查询恢复 current=4/last_confirmed=4/claimed=[1..4]，重发 T4 回执为 duplicate，T2（上一进程领取）回执为 older 且确认不变，未领取的 999 仍 404；
- 并发压力测试（领取线程 + v2 读改写线程）下，每条领取响应都与 `device_claims` 快照一致，无错误；
- `docker compose config` 渲染成功；`bash -n` 校验两个演示脚本与 entrypoint；`compileall` 通过；OpenAPI 50 个操作无重复 operationId。

**未完成/未验证**：当前沙箱内没有 Docker 守护进程也没有 docker socket（非特权用户），因此 `docker compose build/up` 未在本环境实际构建运行；已用与镜像完全相同的 pinned 依赖（requirements.txt 已装入本地 venv）执行同一条 `uvicorn app.main:app` 命令并完成上述全部真实 HTTP 验证，Compose/Dockerfile 未改动构建逻辑（新路由在 `app/` 目录内会被 `COPY app ./app` 自动带入）。与既有服务一致，新增领取/回执/查询接口未做鉴权，建议仅在内网或经网关暴露；未提供设备端 SDK，演示以 curl/TestClient 形式给出。
