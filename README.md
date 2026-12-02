# 社区电台周播节目单服务（FastAPI + SQLite）

管理社区电台栏目周播节目单的 HTTP 服务。栏目保存 **IANA 时区、首周周一、播出周数**；
每期按周次（1 起）编号，常规时段保存为**当地星期 + 时分**，并显式处理夏令时：

- 春令时跳变中**不存在的当地时刻 → 该期停播**（`skipped`）；
- 秋令时回拨中**重复的当地时刻 → 取较早一刻**（`fold=0`）；
- 编辑可从指定周起修改常规时段；也可按期号把单期改到指定 **UTC 时刻**或停播，
  **单期安排优先，期号不变**；
- 同一 UTC 时刻撞期时**整笔事务退回，旧表照用**；
- 按 UTC 半开区间 `[start, end)` 查询实际播出时刻，走索引，**不从首周逐周展开**；
- **交班**：开班填 UTC 半开区间 `[start, end)`，从已提交的节目单快照本班应播栏目、
  期号与原定时刻；改期/停播不重写开班清单；某期已归另一张未结单时新单标原单号，
  实播仍登在原单；结班冻结结果并列出缺记录栏目与期号，结果凭单号可查。

## 目录结构

```
radio/
  scheduling.py   # 纯逻辑：周次日期、DST gap/fold 解析、单期落位
  db.py           # SQLite schema、WAL、事务内物化重建与撞期检测、交班表
  handover.py     # 交班领域逻辑：开班快照、归属判定、实播登记、结班冻结
  schemas.py      # Pydantic 请求/响应模型
  seed.py         # /docs 演示数据（含美/欧 2026 两次 DST 切换）
  main.py         # FastAPI 路由
tests/            # pytest + TestClient：节目单 18 个、交班 12 个用例
Dockerfile, docker-compose.yml
```

## 数据模型与关键设计

| 表 | 作用 |
| --- | --- |
| `shows` | 栏目：名称、IANA 时区、首周周一（任意日期自动归一到当周周一）、周数 |
| `slot_rules` | 常规时段规则，`valid_from_week` 起生效；同栏目可多条，按周次取最新一条 |
| `episode_overrides` | 单期安排：`reschedule`（固定 UTC 时刻）/ `cancel`（停播）/ `clear`（清除） |
| `episodes` | **物化表**：每次编辑在同一事务内按该栏目重建，存最终状态与实际 UTC 时刻 |
| `handovers` | 交班单：UTC 半开区间 `[start_utc, end_utc)`、`open`/`closed` 状态 |
| `handover_items` | 开班快照：栏目、期号、原定 UTC 时刻、开班状态、原单号；结班冻结实播结果 |
| `broadcast_log` | 每期**唯一**的实播记录，落在拥有该期的交班单上 |

`episodes` 上的部分唯一索引保证同一时刻不可能有两期同时播出：

```sql
CREATE UNIQUE INDEX ux_episodes_air_utc
    ON episodes(air_utc) WHERE air_utc IS NOT NULL;
```

- **查询不展开**：`GET /schedule` 只是对物化表做一次带索引的区间扫描
  （`EXPLAIN QUERY PLAN` 可见 `SEARCH episodes USING INDEX ux_episodes_air_utc`），
  停播/跳过的期号 `air_utc IS NULL`，天然不进结果。
- **校验期间仍可查旧表**：SQLite 开 **WAL**，写事务（`BEGIN IMMEDIATE`）不阻塞读连接；
  撞期时事务回滚，物化表与规则表都恢复原样，旧节目单继续可用。
  应用层另有显式撞期预检查，返回带冲突明细的 `409`；唯一索引是并发下的硬兜底。
- **单期优先、期号不变**：重建时先查 `episode_overrides`，命中即按 override 落位，
  常规时段再怎么改，被改期的那一期仍固定在约定 UTC 时刻，编号始终保留。

### 交班（Shift handover）

- **开班快照**：`POST /handovers` 用 UTC 半开区间 `[start_utc, end_utc)`（含起点、
  不含终点）从**已提交的物化节目单**取本班应播的栏目、期号、原定 UTC 时刻和当期状态，
  写入 `handover_items`。之后的改期/停播只改 `episodes`，不会重写已开班的清单，
  凭单号查原单仍能看到开班时的安排。
- **归属（实播记在哪张单）**：每期实播记录只存一条（`broadcast_log`），落在拥有该期的
  交班单上。拥有者 = 最早一张**未结**、且开班清单包含该期的单。
  - 某期已归另一张未结单时，新开一张单仍会列出该期，并在 `original_handover_id`
    标出原单号；向新单登记实播会**改登到原单**（响应 `handover_id` 告知实际落在哪张单）。
  - 跨班起播（节目改到下一班才播）仍因归属不变而登在原单；
  - 原单结班后，下一张包含该期的未结单接替成为归属；向已结单登记返回 `409`。
- **结班**（`POST /handovers/{id}/close`）：在同一写事务里把各期实播时刻冻结进
  `handover_items`，`missing` 列出没有任何实播记录的栏目与期号；结果与关闭响应一致，
  可用 `GET /handovers/{id}/result` 凭单号复查（未结单返回 `409`）。
- **并发**：登记与结班都走 `BEGIN IMMEDIATE`。先提交的登记会纳入结班结果；结班提交后的
  登记看到 `closed` 状态被拒（`409`），因此不会出现“结班后再丢进来的登记”。

## 接口

| 方法/路径 | 说明 |
| --- | --- |
| `POST /shows` | 建栏目，带首条常规时段 |
| `GET /shows`、`GET /shows/{id}` | 栏目信息 |
| `PUT /shows/{id}/slot` | 从 `valid_from_week` 起改常规时段（撞期 409，整笔回退） |
| `GET /shows/{id}/slot-rules` | 查看常规时段规则 |
| `PUT /shows/{id}/episodes/{n}` | 单期改到 UTC 时刻 / 停播 / 清除安排 |
| `GET /shows/{id}/episodes` | 该栏目全部期号与落位（含 skipped/cancelled） |
| `GET /schedule?start=…Z&end=…Z` | UTC 半开区间节目单，含起点不含终点 |
| `POST /handovers` | 开班：UTC 半开区间，快照本班应播安排 |
| `GET /handovers`、`GET /handovers/{id}` | 交班单列表 / 原单（含快照与当前实播） |
| `POST /handovers/{id}/broadcasts` | 按栏目 + 期号登记实播 UTC 起播时刻（跨班登原单） |
| `POST /handovers/{id}/close` | 结班：保存实播、返回缺记录栏目期号 |
| `GET /handovers/{id}/result` | 凭单号查已结班结果 |
| `GET /health`、`GET /docs` | 健康检查、Swagger 演示页 |

时间参数必须带时区（如 `2026-03-15T23:00:00Z`），无时区返回 422。

## Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs （根路径 / 会自动跳转）
```

容器首次启动且数据库为空时会写入演示数据（`RADIO_SEED=1`），数据保存在命名卷
`radio-data` 中；之后重启不会重复播种。

### 在 /docs 走一遍交班

演示数据里 Midnight Wave 第 1 期在 `2026-01-11T07:30:00Z`。

1. `POST /handovers` 开班（第一班）：
   ```json
   {"start_utc": "2026-01-11T06:00:00Z", "end_utc": "2026-01-12T06:00:00Z"}
   ```
   返回单号（如 `1`）与开班清单：Midnight Wave 第 1 期，原定 `07:30:00Z`。
2. `PUT /shows/1/episodes/1` 临时改期到下一班：
   ```json
   {"action": "reschedule", "air_utc": "2026-01-12T15:00:00Z"}
   ```
3. `POST /handovers` 开第二班：
   ```json
   {"start_utc": "2026-01-12T12:00:00Z", "end_utc": "2026-01-13T00:00:00Z"}
   ```
   该期出现在第二班清单，`original_handover_id` 为 `1`（原单）。
4. `POST /handovers/2/broadcasts` 在第二班登记跨班起播：
   ```json
   {"show_id": 1, "episode_no": 1, "actual_air_utc": "2026-01-12T15:03:00Z"}
   ```
   响应 `handover_id` 为 `1`，实播登在原单。
5. `POST /handovers/1/close` 结班第一班：`entries` 里该期带实播时刻，
   `missing` 列出本班其它没有实播记录的栏目/期号。
6. `GET /handovers/1/result` 凭单号复查；`GET /handovers/1` 仍能看到开班时的原定 `07:30:00Z`。
   再向已结的第一班登记会返回 `409`。

## 本地开发（无 Docker 时）

```bash
python3 -m venv --without-pip .venv        # 本环境用 get-pip.py 引导了 pip
.venv/bin/pip install -r requirements.txt pytest httpx
RADIO_DB_PATH=/tmp/radio.db RADIO_SEED=1 \
  .venv/bin/uvicorn radio.main:app --reload --port 8000

# 测试
RADIO_DB_PATH=/tmp/test.db .venv/bin/python -m pytest tests/ -v
```

## 演示数据（2026 年，首周周一 2026-01-05，共 52 周）

- **Midnight Wave**（America/New_York，周日 02:30）
  - 第 9 期（2026-03-08）落在春令时缺口 → `skipped`；
  - 第 43 期（2026-11-01）回拨日重复时刻 → 取较早一刻（EST，UTC-5）`07:30Z`；
  - 第 45 期起常规时段改为周六 21:00；第 5 期单期改到 `2026-02-10T23:00Z`；第 30 期停播。
- **World Music Hour**（Europe/Berlin，周日 02:30）
  - 第 12 期（2026-03-29）缺口 → `skipped`；第 42 期（2026-10-25）取较早一刻（CEST，UTC+2）`00:30Z`。

交班演示用第 1 期（`2026-01-11T07:30:00Z`），步骤见上文“在 /docs 走一遍交班”。
