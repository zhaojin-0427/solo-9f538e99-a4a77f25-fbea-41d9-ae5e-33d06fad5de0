# 羽毛球双打单局记分服务（FastAPI + SQLite）

记错一球也能改，记分屏始终给出**同一入账状态**下的正确比分、下一发球员与左右区；
裁判更正旧球时按入账先后整局重放，若更正会让已记的后续球落在局末之后，
整笔更正退回并指出首个越界球。

## 规则实现

采用 BWF 21 分每球得分制双打规则：

| 事件 | 加分 | 发球权 | 站位 |
| --- | --- | --- | --- |
| 发球队赢球 | 胜方 +1 | 保留 | **交换本队左右位** |
| 接发队赢球 | 胜方 +1 | 接过发球权 | 双方都**不换位** |

- 发球方当前分数**偶数在右区、奇数在左区**，发球员取本队该区队员。
- 结束条件：一方到 21 分且至少领先 2 分；20:20 后需领先 2 分，
  但**先到 30 分立即结束**（30 封顶）。
- 左/右区均以持拍该队自己的场区视角命名，随每队交换站位更新。

## 数据模型（SQLite，WAL 模式）

- `games`：双方初始左右站位（JSON）、首发队、局结束标记与胜方。
- `rallies`：逐球记录，`(game_id, seq)` 唯一，`seq` 即局内入账先后序号。
- `corrections`：更正审计（含被退回的更正、退回原因、首个越界球号）。

任何局面都从开局配置 + 逐球胜方**重放**得到，不缓存易腐状态：

1. 报新球：局锁 + `BEGIN IMMEDIATE` 事务内追加，再整局回放核对，
   局末同步写 `ended/winner`；已结束的局再报球返回 409。
2. 更正旧球：事务外先预演整局（替换该球胜方后重放），
   若发现首个越界球则**不修改任何逐球数据**，仅写一条拒绝审计；
   通过则在单事务内替换胜方、写接受审计、更新局末标记。
3. 记分屏：一次请求、一个连接内重放整局，比分/下一发球/左右区/胜方
   必然来自同一入账状态，响应里带 `entry_seq`（已入账生效球数）便于核对。

并发：进程内按局互斥锁 + SQLite 立即型写事务 + `busy_timeout`，
裁判更正与助理同时报球按入账先后串行化。

## 角色与鉴权

请求头 `X-API-Key`（可在环境变量覆盖，见下）：

| Key（默认值） | 角色 | 权限 |
| --- | --- | --- |
| `umpire-key` | 裁判 | 开局、报新球、**更正旧球**、查审计 |
| `assistant-key` | 助理 | 开局、报新球 |

无 Key/错 Key → 401；助理调更正接口 → 403。

## 启动（Docker Compose）

```bash
docker compose up --build
# 服务： http://localhost:8000
# 演示文档（可直接在页面 Authorize 后试接口）： http://localhost:8000/docs
```

数据保存在命名卷 `badminton-data` 的 `/data/badminton.db`。
生产环境请通过环境变量覆盖 Key：`UMPIRE_API_KEY`、`ASSISTANT_API_KEY`、
`SCORE_DB_PATH`、`SQLITE_BUSY_TIMEOUT_MS`。

本地无 Docker 时的等价启动：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/games` | 开局：双方初始左右站位 + 首发队 |
| GET | `/games/{id}/scoreboard` | 记分屏：比分、下一发球/接发球员、左右区、胜方 |
| POST | `/games/{id}/rallies` | 报新球（裁判/助理） |
| PATCH | `/games/{id}/rallies/{seq}` | 裁判更正第 seq 球胜方 |
| GET | `/games/{id}/rallies` | 逐球胜方（按入账先后） |
| GET | `/games/{id}/corrections` | 更正审计记录 |
| GET | `/health` | 健康检查 |

记分屏响应示例（进行中）：

```json
{
  "game_id": 2,
  "entry_seq": 3,
  "score": {"1": 1, "2": 2},
  "positions": {
    "1": {"left": "甲右", "right": "甲左"},
    "2": {"left": "乙右", "right": "乙左"}
  },
  "next_server": {"team": 2, "side": "right", "player": "乙左"},
  "next_receiver": {"team": 1, "side": "right", "player": "甲左"},
  "ended": false,
  "winner_team": null,
  "end_reason": null
}
```

更正被退回时（HTTP 200，业务拒绝，数据不变）：

```json
{
  "accepted": false,
  "first_extraneous_seq": 41,
  "reject_reason": "更正第 39 球会使本局提前结束，第 41 球及之后的已记球落在局末之后，更正已退回",
  ...
}
```

## 测试与实测

```bash
pip install -r requirements-dev.txt
pytest -q                     # 19 个测试：规则单测 + API 集成（含并发）
bash scripts/e2e.sh           # 对运行中的服务做 curl 端到端实测
```

## 待补项 / 已知边界

- 鉴权为演示级静态 API Key；生产应换 OIDC/JWT 或网关鉴权，并经密钥管理注入。
- 进程内局锁只覆盖单容器单进程；多副本水平扩展时需把串行化下沉到数据库
  （`BEGIN IMMEDIATE` 已具备跨进程写串行，必要时再加应用层分布式锁）。
- 仅支持单局；多局团体赛、换边间歇、弃权判定、分页查询未纳入本版。
- 更正采用“替换胜方后整局重放”模型，不支持插入/删除球（改入账长度）。
- 时间戳使用 SQLite `datetime('now')`（UTC），未做本地化展示。
