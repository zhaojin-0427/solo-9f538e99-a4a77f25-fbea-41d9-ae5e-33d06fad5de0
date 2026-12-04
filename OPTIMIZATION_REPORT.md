# POST /games/{game_id}/rallies 增量续算优化 — 交付报告

日期：2026-12-04 ｜ 分支：`main`（工作区改动，未提交）

## 1. 需求逐条对照

| 题目要求 | 实现方式 | 实测证据 |
| --- | --- | --- |
| 优化报球接口，不再每球重读整局 | 新增 `game_checkpoints` 续算快照 + 末尾 4 球滑动窗口增量续算 | 45 次报球热路径整局读 `rallies` 次数为 **0**；详见 §3 |
| 每次报球最多读取末尾 4 个已记球 | `db.list_tail_rallies(..., limit=4)`：`ORDER BY seq DESC LIMIT 4`，SQL 硬上限 | 间谍计数序列 `[0,1,2,3,4,4,…]`；28 项 pytest 全绿 |
| 重启后也按这个上限 | 快照持久化在原 SQLite 卷；新进程/新连接从快照锚点重放 ≤4 球 | `verify_live.py` SIGTERM 后同库重启，球17 成功且尾窗=4（29/29） |
| 沿用原 SQLite 卷 | 不改 `SCORE_DB_PATH=/data/badminton.db` 与 compose 命名卷 `badminton-data`；启动时 `CREATE TABLE IF NOT EXISTS game_checkpoints` 就地加表 | 用**旧 schema** 播种的 `/tmp/.../badminton.db` 直接被新代码打开并迁移成功 |
| 旧局升级后首次成功报球前可重放整局 | 快照缺失/锚点失配时 `_resolve_continuation` 整局重放一次并建快照，同事务随新球写入 | 旧卷 G1（10 球）首报读到全部 10 行（`full_counts==[10]`），迁移后 anchor=7 |
| 新球和本次更新的续算数据一起入账 | 单个 `BEGIN IMMEDIATE` 事务内 `INSERT rallies` + `UPSERT game_checkpoints`（+局末 `games` 更新） | 计数间谍：12 次报球 = 12 次 rally INSERT + 12 次 checkpoint UPSERT |
| 提交失败后下一次报球从上次成功局面继续 | 事务异常即 `ROLLBACK`，快照与球日志停在上次提交；连接代理/触发器两种故障注入验证 | pytest 提交失败用例 + live 触发器故障：500 后 rallies=5、anchor=1，重试 seq 1..6 连续 |
| 裁判改分入账后，下一球按改过的比分/站位/发球权计 | 接受更正的同一事务内用更正后整局重放重建快照 | live G1 更正球1 后球16 回包与更正后预言逐字段一致（含发球球员/区） |
| 更正退回时仍用原局面 | 退回分支只写 `corrections` 审计，不碰 `rallies`/`game_checkpoints` | live G3 退回前后快照 `anchor_seq` 与 `state_json` 字节级一致；球42 按原 21:20 续到 21:21 |
| 回包给出该球入账后的局面 | 回包由应用新球后的 `GameState` 直接组装 `ScoreboardResponse` | 每个回包都与整局重放预言逐字段比对（测试 + live 29 项） |
| 已结束的局拒收新球 | 续算出的 `state.ended` → 409（迁移出的已结束旧局先补快照再 409） | 原 e2e 第 8 步、live G2/G4 局末用例均 409 |
| Docker Compose 单进程服务，/docs 演示 | compose/Dockerfile 未改启动命令：单 `uvicorn` 进程（无 `--workers`）；`/docs` 200 | `docker compose config` 校验通过；沙箱无 Docker 守护进程，改用**同一 CMD** 本地实测，`/docs` HTTP 200 |
| 交付前核对、实测改分/重启/提交失败、写明数量与结果 | 28 个 pytest + `scripts/verify_live.py` 29 项 + 原 `scripts/e2e.sh` 全流程 + ruff | 见 §5 |

## 2. 实现内容

### 2.1 续算模型（滑动锚点窗口）

完整局面 `GameState`（比分、双方左右站位、发球队、局末标记）本身是马尔可夫状态；
为把“读旧球”限制在固定小窗口，新增持久化**锚点快照**，并维持不变量：

> 每次成功提交后，`game_checkpoints.anchor_seq = max(0, 已入账最大 seq - 4)`，
> `state_json` 是该锚点球入账后的完整局面。

报新球时：

1. `SELECT ... FROM game_checkpoints WHERE game_id=?` 取快照；
2. `SELECT ... FROM rallies WHERE game_id=? ORDER BY seq DESC LIMIT 4` 取末尾 ≤4 球，
   反转为升序；
3. 校验 `anchor_seq == max(0, head-4)` 且 JSON 可还原；从锚点局面依次重放这 ≤4 球
   （同时捕获“本次新球提交后的新锚点”局面），得到当前局面；
4. 应用本次新球 → 回包局面；
5. 一个写事务内：插入新球、UPSERT 新锚点快照、局末则更新 `games`。

因此稳态下每次报球读取的旧球数就是 `min(4, head)`：第 1～4 球分别读 0/1/2/3 条，
第 5 球起恒为 4 条；快照让更早的历史不必重读。

### 2.2 改动文件

| 文件 | 改动 |
| --- | --- |
| `app/scoring.py` | 新增常量 `TAIL_WINDOW = 4`；新增 `state_to_dict()` / `state_from_dict()` 局面 JSON 序列化；新增 `replay_with_snapshot()`（一次整局回放同时捕获指定锚点局面深拷贝，供迁移/改分重建）。规则函数零改动。 |
| `app/db.py` | `SCHEMA` 新增 `game_checkpoints` 表（`game_id` 主键、`anchor_seq`、`state_json`、时间戳，`CREATE TABLE IF NOT EXISTS` 随启动对旧卷就地升级）；新增 `max_seq()`（索引聚合，不读球行）、`list_tail_rallies(limit=4)`（带 `LIMIT` 的末尾窗口查询）、`get_checkpoint()`、`upsert_checkpoint()`（`INSERT ... ON CONFLICT DO UPDATE`）。 |
| `app/services.py` | 新增 `board_from_state()`、`_Continuation`、`_checkpoint_to_state()`、`_resolve_continuation()`（快照+窗口续算、校验与一次性整局迁移/自愈）、`_reconcile_ended_checkpoint()`；`create_game()` 在开局事务内写 `anchor_seq=0` 初始快照；重写 `add_rally()` 为窗口续算 + 单事务原子入账；`correct_rally()` 接受分支在同一事务内用更正后整局重放重建快照；退回分支保持只写审计；`_scoreboard()` 改为复用 `board_from_state()`（GET 记分屏仍整局回放，作为权威核对）。局锁、鉴权、错误码、响应模型均不变。 |
| `tests/test_checkpoint.py` | 新增 9 个专项测试（计数间谍、长序列逐球预言、新连接/重启式重初始化、旧卷迁移、旧已结束局、提交失败代理、改分重建、退回保快照、`/docs`）。 |
| `scripts/verify_live.py` | 新增可复现实测脚本：播种旧 schema 卷 → 以 Dockerfile 同一 uvicorn 命令拉起单进程 → 29 项 HTTP+DB 断言（含 SIGTERM 重启、SQLite 触发器注入写入失败、快照字节比对）。 |
| `README.md` | 重写数据模型/优化说明/测试章节/待补项。 |
| `OPTIMIZATION_REPORT.md` | 本报告。 |

`Dockerfile`、`docker-compose.yml`、`requirements*.txt`、路由路径与请求/响应 schema
**均未改动**，不引入新依赖；镜像仍只 `COPY app ./app`，新逻辑全部在 `app/` 内。

### 2.3 事务与失败语义

- 报球路径只有一个写事务：`BEGIN IMMEDIATE` → `INSERT rallies` →
  `UPSERT game_checkpoints` → （局末）`UPDATE games` → `COMMIT`。
  任何一步抛错，上下文管理器 `ROLLBACK`，新球与快照都不生效。
- 提交失败的两种实测注入：
  - pytest 用透明连接代理让第一次 `commit()` 抛 `sqlite3.OperationalError`（真实提交边界）；
  - live 脚本在库上建 `BEFORE UPDATE ON game_checkpoints` 触发器
    `SELECT RAISE(ABORT, ...)`（真实库内写入失败），故障后删除触发器再重试。
- 进程内按局锁仍覆盖同局报球/更正串行；SQLite `BEGIN IMMEDIATE` + `busy_timeout`
  保留跨连接写串行能力（单容器单进程为交付形态）。

## 3. 每次报球读取的旧球数（实测）

计量方式：在进程内用计数间谍包装 `db.list_tail_rallies` / `db.list_rallies`，
对真实临时 SQLite 库调用 `services.add_rally`（与 HTTP 同一服务层）。

**场景 A：新局连续 12 次报球（间谍逐次记录返回行数）**

| 报球序号 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 | 11 | 12 |
| --- | - | - | - | - | - | - | - | - | - | - | - | - |
| 读取 `rallies` 旧球行数 | 0 | 1 | 2 | 3 | **4** | **4** | **4** | **4** | **4** | **4** | **4** | **4** |

断言：`tail_counts == [0,1,2,3] + [4]*8`；热路径整局读取 `full_counts == []`。

**场景 B：45 次交替报球（45 球后 23:22，进行中）**

- 前 4 次同上 `[0,1,2,3]`，第 5～45 次每次恰好 **4** 行；
- 末尾窗口累计读取旧球 **170 行**；热路径整局读取 **0 次**；
- 对照：旧实现每次报球都 `list_rallies` 整局重读，且 `add_rally` 内对
  `_scoreboard` 有 3 次调用（事务内结束核对、插入后核对、提交后回读），
  45 次报球仅逐球读取的累计量级即约 `3×Σk ≈ 3060` 行（新实现 170 行，
  且每次请求有硬性 4 行上限）。

**一次性例外（题目允许）**：升级前旧卷无快照时，该局首次成功报球整局重放。
live 实测播种 10 球旧卷：首次报球整局读取 **10** 行（间谍 `full_counts == [10]`），
同请求尾窗读 4 行；第二次报球起 `full_counts` 不再增加、尾窗恒 4。
另：升级前已结束的 21 球旧局首次 409 时，补齐锚点快照会整局重放一次（21 行）。
更正接口的预演/重建仍整局读取（低频管理路径，不计入报球 4 球预算）。

## 4. 续算数据（`game_checkpoints`）写入次数（实测）

| 操作 | 续算快照写入 | 其他同事务写入 | 实测 |
| --- | --- | --- | --- |
| `POST /games` 开局 | 1 次 INSERT（anchor=0 初始局面） | `games` 1 行 | 代码路径 + 测试 |
| 每次成功 `POST /games/{id}/rallies` | **1 次 UPSERT**（锚点随新头推进） | `rallies` 1 行；局末另 `games` UPDATE | 12 次报球间谍计数 `cp_writes==12`、`rally_inserts==12`；45 次场景 `45/45` |
| 裁判更正被接受 `PATCH .../rallies/{seq}` | 1 次 UPSERT（更正后整局重放重建锚点） | `rallies` UPDATE 1 + `corrections` INSERT 1 + 局末 `games` UPDATE | live G1 更正后库内 anchor=11 且 `state_json` 等于更正后第 11 球预言快照 |
| 更正被退回（越界） | **0 次** | 仅 `corrections` INSERT 1（拒绝审计） | live G3 退回前后 `anchor_seq=37`、`state_json` 完全相同 |
| 旧已结束局首次 409 的快照补齐 | 1 次 UPSERT（独立小事务，anchor=head-4） | `games` 结束标记校正 | live G2 anchor=17 |
| 报球事务失败 | 0 次生效（事务回滚，UPSERT 随之一并撤销） | rally 插入一并回滚 | 触发器故障后库内 rallies=5、cp anchor=1 |

即：**稳态下“每球一次续算写入”，且与该球入账在同一事务**；没有额外的
后台/定时写、没有每请求多次快照写。

## 5. 实测结果

### 5.1 自动化测试

- `.venv/bin/python -m pytest` → **28 passed**（原 19 个全部保留通过 + 新增 9 个）。
  新增用例：
  - `test_warm_path_reads_at_most_four_tail_rallies_and_one_checkpoint_write_per_rally`
  - `test_incremental_boards_match_full_replay_for_long_sequence`（30 球逐球预言一致）
  - `test_checkpoint_survives_new_connection_and_restart_like_reinit`
  - `test_legacy_volume_full_replay_once_then_bounded_warm_path`
  - `test_legacy_ended_game_rejected_and_checkpoint_reconciled`
  - `test_commit_failure_rolls_back_and_next_report_continues`
  - `test_accepted_correction_rebuilds_checkpoint_and_next_rally_uses_corrected_state`
  - `test_rejected_correction_keeps_original_checkpoint_and_next_rally_uses_it`
  - `test_docs_and_openapi_expose_rally_endpoint`
- `.venv/bin/ruff check app/ tests/ scripts/verify_live.py` → **All checks passed!**
  （项目 pyproject 的 E/F/UP/B、行宽 100 配置）。

### 5.2 真实进程端到端（`scripts/verify_live.py`，29/29 PASS）

脚本用 `.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8011`
启动（与 `Dockerfile` CMD 完全相同的命令，仅主机/端口按脚本调整），
`SCORE_DB_PATH` 指向脚本新建的“卷目录”，并先用**旧版 schema** 播种：

- 旧卷 G1：10 球交替（5:5，进行中）；G2：21 球全胜（已结束）。

关键实测输出（全部 PASS）：

- `/docs` HTTP 200（Swagger 页面）；`/openapi.json` 含 POST 报球路径；无 Key 401。
- 旧局首次报球（球11）200，回包 == 整局预言；库内 `game_checkpoints`
  `anchor_seq=7`，`state_json` == 旧 10 球回放第 7 球局面。
- 球12～15 每球回包均与增量+窗口预言一致；15 球后锚点=11。
- **改分**：PATCH G1 球1 `1→2` 接受；更正回包 `score={'1':7,'2':8}`、
  `next_server={'team':1,'side':'left','player':'甲左'}`，与更正后整局重放一致；
  事务内快照重建为 anchor=11 的更正后局面；**改分后球16** 回包
  `score={'1':7,'2':9}`、`next_server={'team':2,'side':'left','player':'乙右'}`，
  证明下一球按改过的比分/站位/发球权计算。
- **更正退回**：G3 打到 21:20（41 球），PATCH 球40 `1→2` →
  `accepted=false, first_extraneous_seq=41`；退回前后快照 anchor 均 37、
  `state_json` 字节相同；球42（winner=2）回包 `21:21`，与原局面预言一致。
- **已结束旧局** G2 报球 → 409（`本局已结束（胜方：1 队）…`），
  快照补齐 anchor=17；再次报球仍 409 且不再整局读。
- **提交失败**：G4 报满 5 球后建触发器令快照 UPDATE 报错；球6 POST → **HTTP 500**；
  直连库核对 `rallies=5`、`game_checkpoints.anchor_seq=1`（上次成功局面）；
  删除触发器后重发球6 → 200，回包与 `[1,2,1,2,1,2]` 预言一致；
  库内 seq = `[1,2,3,4,5,6]` 无重复、快照 anchor=2；服务日志留有
  `injected checkpoint write failure` 异常痕迹。
- **重启**：SIGTERM 停掉服务进程，用同一 DB 文件重新拉起；G1 球17 → 200，
  与更正后 16 球 + 球17 的预言一致；快照 anchor 推进到 13（17-4）；
  重启后 GET 记分屏与报球回包一致（entry_seq=17）。
- 汇总：**实测汇总: 29/29 项通过**。

### 5.3 原 e2e 回归与 /docs（端口 8000）

- 以 `SCORE_DB_PATH=/tmp/gsb-demo/badminton.db` 在 8000 端口启动同一 uvicorn，
  `BASE=http://127.0.0.1:8000 bash scripts/e2e.sh` → 走完 9 个步骤并打印
  `ALL E2E STEPS DONE`（含权限 401/403、改分发球位置、越界退回 first=41、
  局末 409、30 分封顶）；服务日志无 traceback。
- `curl http://127.0.0.1:8000/docs` → **HTTP 200**；
  `/openapi.json` 标题与全部 6 条路径正常。
- 另在 8000 服务上手工走了 5 球混合序列，逐球 `next_server` 与规则
  （换位/接发夺权/奇偶区）完全相符。

### 5.4 Docker Compose 核对（含环境限制说明）

- 用 Docker Compose v2.32.4 独立二进制执行
  `docker-compose -f docker-compose.yml config` → **exit 0**：
  单服务 `scoreboard`、`build.context=/workspace`、端口 `8000:8000`、
  环境 `SCORE_DB_PATH=/data/badminton.db`、命名卷 `badminton-data → /data`，
  与“沿用原 SQLite 卷、单进程”一致。
- **本沙箱内没有 Docker 守护进程/CLI 运行条件**（无 `docker`、无
  `/var/run/docker.sock`、非 root、内核禁止 unprivileged user namespace，
  rootless dockerd 不可行），因此未能在本机实际 `docker compose up --build`。
  已用 Dockerfile 的**同一启动命令**（`uvicorn app.main:app --host 0.0.0.0
  --port 8000`，单 worker）和相同环境变量/库路径语义完成全部运行时实测；
  镜像仅依赖 `requirements.txt` 中既有包（无新增依赖），`COPY app ./app`
  覆盖全部改动。交付环境执行：

  ```bash
  docker compose up --build        # 单进程服务；http://localhost:8000/docs
  BASE=http://localhost:8000 bash scripts/e2e.sh
  # 深度实测（脚本会自建临时卷与 8011 端口并自动重启/故障注入）：
  .venv/bin/python scripts/verify_live.py
  ```

## 6. 交付前核对

- [x] `POST /games/{game_id}/rallies` 热路径只读末尾 ≤4 球（SQL LIMIT 硬上限 + 间谍计数）。
- [x] 重启（真实进程 SIGTERM 再起、同库文件）后上限与局面连续。
- [x] 原 SQLite 卷/路径/ compose 卷不变；旧 schema 库就地加表并一次性迁移。
- [x] 新球 + 续算快照同一事务；失败回滚后下一次报球接续上次成功局面（两种故障注入）。
- [x] 接受改分后快照在同事务重建，下一球用改过的比分/站位/发球权（逐字段预言）。
- [x] 更正退回不改快照，下一球用原局面（快照字节比对 + 后续球预言）。
- [x] 回包为入账后局面；已结束局 409。
- [x] 原 19 个测试与 e2e 9 步全部保持通过；新增 9 测试 + 29 项 live 断言全绿；ruff 干净。
- [x] `/docs` 可访问；Compose 配置校验通过；单进程启动命令未变。
- [x] 工作区改动仅限 `app/`（4 文件）、`tests/test_checkpoint.py`（新）、
  `scripts/verify_live.py`（新）、`README.md`、本报告；未改依赖与部署文件。

## 7. 待补项 / 后续建议

1. **容器级回归待在有 Docker 的环境补跑**：本沙箱无 Docker 守护进程；
   交付后请在目标环境 `docker compose up --build` 并运行 `scripts/e2e.sh`
   与 `scripts/verify_live.py`（后者当前自管 uvicorn 子进程与临时卷；
   如需直接打容器服务，可再加 `--base/--db-path` 模式通过 docker 卷访问做触发器注入）。
2. 故障注入目前在验证脚本/测试中通过触发器与连接代理完成，生产代码无故障开关；
   如需常态化混沌演练，可加仅测试镜像生效的注入点或专用 chaos 作业。
3. 滑动窗口常量固定为 4（`TAIL_WINDOW`），快照锚点滞后头最多 4 球；
   若未来规则出现更长的历史依赖，应把快照升级为“最新局面”并去掉窗口重放。
4. 进程内局锁 + 单进程 Compose 是当前串行化边界；多副本部署需依赖
   `BEGIN IMMEDIATE` 跨进程串行并评估锁等待/重试（现有 `busy_timeout=5000`）。
5. 演示级静态 API Key、单局模型、UTC 时间戳等既有边界沿用 README“待补项”，本版未扩展。
6. Git 工作区处于归档后的特殊索引状态（基线文件在索引中为 staged-deleted、
   工作区为未跟踪）；本次未执行 commit，如需提交请在交付仓库按正常
   `git add app tests scripts README.md OPTIMIZATION_REPORT.md` 后提交。
