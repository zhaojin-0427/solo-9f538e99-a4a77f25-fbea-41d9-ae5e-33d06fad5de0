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
- `game_checkpoints`：**续算数据（局面快照）**，每局一行，`anchor_seq` 标记
  快照局面所处球号，`state_json` 存完整局面（比分、双方左右站位、发球权、
  局末标记、胜方、结束原因）。

### 报球热路径：续算快照 + 末尾 4 球窗口（本次优化）

旧实现每报一球都把整局 `rallies` 读出重放（且一次请求内回放多遍）。
现改为滑动锚点增量续算，规则仍是同一套纯函数 `app/scoring.py`：

1. 进程内按局互斥锁内，读 `game_checkpoints` 快照；
2. 用 `SELECT ... ORDER BY seq DESC LIMIT 4` **只读末尾至多 4 个已记球**
   （SQL 层硬上限，与局长度、重启次数无关），从快照锚点重放这 ≤4 球，
   得到上次成功入账的局面；
3. 在该局面上应用本次新球，得到回包局面；
4. 单事务（`BEGIN IMMEDIATE`）内同时写入：新 `rallies` 行、本次更新的
   `game_checkpoints` UPSERT、（局末时）`games.ended/winner`。
   新球与续算数据**一起入账**，提交失败则整体回滚，下一次报球仍从上次
   成功局面继续。

锚点不变量：每次成功提交后 `anchor_seq = max(0, 已入账球数 - 4)`，
即快照始终锚定“末尾 4 球窗口之前”的局面；窗口重放条数恒为
`min(4, 当前球数)`（开局前 4 球为 0/1/2/3 条）。

- **重启**：快照在 SQLite 卷里，新进程打开同一库即按同一上限续算。
- **旧卷升级**：沿用原 SQLite 卷（compose 的 `badminton-data` → `/data/badminton.db`，
  路径不变）。旧库没有 `game_checkpoints` 行；旧局在升级后**首次成功报球**时
  允许整局重放一次以重建快照（该次读取全部旧球），之后（含重启）恒走 ≤4 窗口。
  升级前已结束的旧局首次被报球（409）时也会补齐快照。
- **裁判改分**：更正仍按入账先后整局预演/重放（低频管理操作，不受 4 球预算限制）；
  接受后在同一事务内替换胜方、写审计、**按更正后整局重放重建快照**、更新局末标记，
  因此下一球直接按改过的比分、站位和发球权续算。
- **更正退回**：越界更正只写拒绝审计，不碰 `rallies` 与 `game_checkpoints`，
  快照与局面保持原样，下一球仍用原局面。
- **记分屏 `GET .../scoreboard`** 保留一次连接内整局回放作为权威核对；
  报球回包来自增量续算，二者由测试中的逐球预言比对保证一致。
- 已结束的局再报球返回 409。

并发：进程内按局互斥锁 + SQLite 立即型写事务 + `busy_timeout`，
裁判更正与助理同时报球按入账先后串行化；事务原子性保证“新球 + 续算数据”
要么同时落盘、要么都不落。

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
pytest -q                     # 28 个测试：规则单测 + API 集成（含并发）+ 续算窗口专项
bash scripts/e2e.sh           # 对运行中的服务做 curl 端到端实测（原 9 步流程）
.venv/bin/python scripts/verify_live.py   # 拉起与 Dockerfile CMD 相同的单进程 uvicorn，
                                          # 自动实测旧卷迁移/改分/退回/重启/提交失败/docs（29 项）
```

`tests/test_checkpoint.py` 用计数间谍精确计量热路径：12 次报球读取的旧球行数为
`[0,1,2,3,4,4,4,4,4,4,4,4]`（每次 ≤4），且每次成功报球恰好 1 次
`game_checkpoints` UPSERT；另含旧 schema 卷迁移、新连接/重启续算、
提交失败回滚、改分重建快照、退回保原局面、`/docs` 可访问等用例。
完整的改动说明与实测数字见 [`OPTIMIZATION_REPORT.md`](OPTIMIZATION_REPORT.md)。

## 待补项 / 已知边界

- 鉴权为演示级静态 API Key；生产应换 OIDC/JWT 或网关鉴权，并经密钥管理注入。
- 进程内局锁只覆盖单容器单进程（Compose 固定单进程 `uvicorn`，无 `--workers`）；
  多副本水平扩展时需把串行化下沉到数据库（`BEGIN IMMEDIATE` 已具备跨进程写串行，
  必要时再加应用层分布式锁）。
- 续算锚点窗口固定为末尾 4 球（`app/scoring.py: TAIL_WINDOW`）；快照保存的是
  锚点局面而非最新局面，属有意的滑动窗口设计；若未来规则出现跨 >4 球的状态依赖，
  应把快照改为最新局面或调整窗口。
- 仅支持单局；多局团体赛、换边间歇、弃权判定、分页查询未纳入本版。
- 更正采用“替换胜方后整局重放”模型，不支持插入/删除球（改入账长度）；
  更正路径仍读整局（低频操作），其快照在接受事务内重建。
- 时间戳使用 SQLite `datetime('now')`（UTC），未做本地化展示。
- 提交失败实测通过 SQLite 触发器与连接代理在验证脚本/测试中注入，
  生产代码未内置故障开关；CI 中建议用 `docker compose up --build` 后运行
  `scripts/verify_live.py` 与 `scripts/e2e.sh` 做容器级回归。
