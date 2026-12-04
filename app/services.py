"""业务服务层：续算快照 + 末尾窗口增量回放，与 SQLite 事务粘合。

报新球热路径（``add_rally``）的读模式：

1. 读一行 ``game_checkpoints`` 续算快照（完整局面：比分/站位/发球权/局末）；
2. 用一条 ``ORDER BY seq DESC LIMIT 4`` 只读末尾至多 4 个已记球，
   从快照锚点重放这 ≤4 球，得到上次成功入账的局面；
3. 在该局面上应用本次新球；
4. 同一 ``BEGIN IMMEDIATE`` 事务内写入新球、更新续算快照（以及局末标记）。

旧库升级（``game_checkpoints`` 尚不存在或锚点失配）时，该局第一次成功报球
允许整局重放一次以重建快照；此后（含进程重启）恒走 ≤4 球窗口。
更正旧球仍按入账先后整局重放（低频管理操作，不受 4 球预算限制），
接受后在同一事务内重建续算快照；被退回的更正只写审计，快照保持原局面。
"""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
from dataclasses import dataclass

from . import db
from .schemas import (
    CorrectionOut,
    GameCreatedOut,
    PlayerInfo,
    RallyOut,
    ScoreboardResponse,
    TeamPositions,
)
from .scoring import (
    TAIL_WINDOW,
    GameConfig,
    GameState,
    InvalidConfigError,
    initial_state,
    next_receiver,
    next_server,
    play_rally,
    replay,
    replay_with_snapshot,
    state_from_dict,
    state_to_dict,
)

# 进程内按局互斥：同一局的入账/更正串行化，不同局互不阻塞。
# 数据库层 BEGIN IMMEDIATE 再保证跨连接（以及多进程下）的写串行。
_locks_guard = threading.Lock()
_game_locks: dict[int, threading.Lock] = {}


def game_lock(game_id: int) -> threading.Lock:
    with _locks_guard:
        lock = _game_locks.get(game_id)
        if lock is None:
            lock = threading.Lock()
            _game_locks[game_id] = lock
        return lock


class ServiceError(Exception):
    """带 HTTP 状态码的业务错误。"""

    def __init__(self, status_code: int, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.extra = extra or {}


def build_config(row: sqlite3.Row) -> GameConfig:
    config = GameConfig(
        team1=json.loads(row["team1_positions"]),
        team2=json.loads(row["team2_positions"]),
        first_server_team=row["first_server_team"],
    )
    config.validate()
    return config


def board_from_state(
    game_id: int, config: GameConfig, state: GameState
) -> ScoreboardResponse:
    """把同一入账状态下的完整局面组装成记分屏响应。"""
    srv = next_server(state)
    rcv = next_receiver(state)
    return ScoreboardResponse(
        game_id=game_id,
        entry_seq=state.rallies_played,
        score=state.score,
        positions={
            1: TeamPositions(**state.positions[1]),
            2: TeamPositions(**state.positions[2]),
        },
        next_server=PlayerInfo(**srv) if srv else None,
        next_receiver=PlayerInfo(**rcv) if rcv else None,
        ended=state.ended,
        winner_team=state.winner,
        end_reason=state.end_reason,
    )


def _replay_state(conn: sqlite3.Connection, game_id: int, config: GameConfig) -> GameState:
    winners = [(r["seq"], r["winner"]) for r in db.list_rallies(conn, game_id)]
    return replay(config, winners)


def _scoreboard(
    conn: sqlite3.Connection, game_id: int, config: GameConfig | None = None
) -> ScoreboardResponse:
    """记分屏：一次读取内回放整局，保证比分/发球员/左右区来自同一入账状态。

    记分屏是只读展示接口（非报球热路径），保留整局回放作为权威核对；
    报球接口的增量续算见 ``add_rally``。
    """
    row = db.get_game(conn, game_id)
    if row is None:
        raise ServiceError(404, f"局 {game_id} 不存在")
    config = config or build_config(row)
    return board_from_state(game_id, config, _replay_state(conn, game_id, config))


def list_rallies(conn: sqlite3.Connection, game_id: int) -> list[RallyOut]:
    if db.get_game(conn, game_id) is None:
        raise ServiceError(404, f"局 {game_id} 不存在")
    return [
        RallyOut(id=r["id"], seq=r["seq"], winner=r["winner"], created_at=r["created_at"])
        for r in db.list_rallies(conn, game_id)
    ]


@dataclass
class _Continuation:
    """一次报球所需的续算解析结果。"""

    head: int                       # 已入账最大 seq
    state: GameState                # head 球入账后的局面（内存中，可继续应用新球）
    next_anchor_seq: int            # 新球提交后，续算快照应锚定的序号
    next_anchor_state: GameState    # 该锚点处的局面（深拷贝，供写入 game_checkpoints）
    migrated: bool                  # 是否因缺少/失配快照而整局重放（旧局升级）


def _checkpoint_to_state(cp: sqlite3.Row) -> GameState:
    state = state_from_dict(json.loads(cp["state_json"]))
    # 锚点序号是快照对应已入账球数的权威值
    state.rallies_played = int(cp["anchor_seq"])
    return state


def _resolve_continuation(
    conn: sqlite3.Connection, game_id: int, config: GameConfig
) -> _Continuation:
    """读取续算快照 + 末尾至多 4 球，重建上次成功入账的局面。

    不变量：每个成功提交后 ``game_checkpoints.anchor_seq == max(0, head-4)``，
    快照局面恰为该锚点球之后的状态；因此末尾窗口（≤4 球）重放即可追到 head。
    快照缺失/损坏/锚点失配（典型为升级前的旧 SQLite 卷）时，整局重放一次重建。
    """
    head = db.max_seq(conn, game_id)
    cp = db.get_checkpoint(conn, game_id)

    # 热路径唯一的逐球读取：硬上限 TAIL_WINDOW 行（SQL 层 LIMIT）。
    tail_rows = db.list_tail_rallies(conn, game_id, TAIL_WINDOW)
    tail = [(int(r["seq"]), int(r["winner"])) for r in reversed(tail_rows)]  # 升序

    cp_anchor_expected = max(0, head - TAIL_WINDOW)
    # 本次新球 seq = head+1 提交后，新锚点 = max(0, (head+1)-4)
    next_anchor_seq = max(0, head + 1 - TAIL_WINDOW)

    if cp is not None and int(cp["anchor_seq"]) == cp_anchor_expected:
        try:
            state = _checkpoint_to_state(cp)
        except (ValueError, KeyError, json.JSONDecodeError):
            state = None  # 快照 JSON 损坏：落到整局重建
        if state is not None:
            anchor_snapshot: GameState | None = None
            if next_anchor_seq == 0:
                anchor_snapshot = initial_state(config)
            for seq, winner in tail:
                play_rally(state, winner, rally_no=seq)
                if (
                    anchor_snapshot is None
                    and state.rallies_played == next_anchor_seq
                ):
                    anchor_snapshot = copy.deepcopy(state)
            if state.rallies_played == head and anchor_snapshot is not None:
                return _Continuation(
                    head=head,
                    state=state,
                    next_anchor_seq=next_anchor_seq,
                    next_anchor_state=anchor_snapshot,
                    migrated=False,
                )
            # 重放后球数对不上（快照与逐球日志失配）：自愈为整局重建

    # 旧局升级 / 快照缺失或失配：允许这一次整局重放。
    all_rows = db.list_rallies(conn, game_id)
    winners = [(int(r["seq"]), int(r["winner"])) for r in all_rows]
    state, anchor_snapshot = replay_with_snapshot(config, winners, next_anchor_seq)
    return _Continuation(
        head=head,
        state=state,
        next_anchor_seq=next_anchor_seq,
        next_anchor_state=anchor_snapshot,
        migrated=True,
    )


def _reconcile_ended_checkpoint(
    conn: sqlite3.Connection, game_id: int, config: GameConfig, head: int
) -> None:
    """为升级后首次碰到的已结束旧局补齐续算快照（独立事务提交）。

    已结束的局不会再有成功报球；补快照后，后续 409 拒收与重启都走 ≤4 球窗口。
    """
    ended_anchor = max(0, head - TAIL_WINDOW)
    rows = db.list_rallies(conn, game_id)
    winners = [(int(r["seq"]), int(r["winner"])) for r in rows]
    final_state, snapshot = replay_with_snapshot(config, winners, ended_anchor)
    with db.transaction(conn):
        db.upsert_checkpoint(
            conn,
            game_id,
            ended_anchor,
            json.dumps(state_to_dict(snapshot), ensure_ascii=False),
        )
        db.update_game_end(conn, game_id, final_state.ended, final_state.winner)


def create_game(conn: sqlite3.Connection, payload) -> GameCreatedOut:
    team1 = payload.team1.model_dump()
    team2 = payload.team2.model_dump()
    try:
        config = GameConfig(team1=team1, team2=team2, first_server_team=payload.first_server_team)
        config.validate()
    except InvalidConfigError as exc:
        raise ServiceError(422, str(exc)) from exc
    initial = initial_state(config)
    with db.transaction(conn):
        game_id = db.create_game(conn, team1, team2, payload.first_server_team)
        # 开局即写锚点 seq=0 的续算快照：新局第一次报球同样只走末尾窗口（读 0 条旧球）
        db.upsert_checkpoint(
            conn,
            game_id,
            0,
            json.dumps(state_to_dict(initial), ensure_ascii=False),
        )
    return GameCreatedOut(game_id=game_id, scoreboard=board_from_state(game_id, config, initial))


def add_rally(conn: sqlite3.Connection, game_id: int, winner: int) -> ScoreboardResponse:
    """助理/裁判报新球：末尾 ≤4 球 + 续算快照增量续算，新球与快照同事务入账。"""
    with game_lock(game_id):
        row = db.get_game(conn, game_id)
        if row is None:
            raise ServiceError(404, f"局 {game_id} 不存在")
        config = build_config(row)

        continuation = _resolve_continuation(conn, game_id, config)
        state = continuation.state

        if state.ended:
            # 已结束的局拒收新球；若来自旧局迁移，先把快照补齐再返回 409。
            if continuation.migrated:
                _reconcile_ended_checkpoint(conn, game_id, config, continuation.head)
            raise ServiceError(
                409,
                f"本局已结束（胜方：{state.winner} 队），不能再入账新球",
            )

        new_seq = continuation.head + 1
        # 在“上次成功入账的局面”上应用本次新球，得到回包局面
        play_rally(state, winner, rally_no=new_seq)
        new_state = state

        # 新球与本次需要更新的续算数据一起入账：
        # 提交失败（含写库异常/提交异常）时事务整体回滚，
        # 下一次报球仍从 game_checkpoints + rallies 所记录的上次成功局面继续。
        with db.transaction(conn):
            seq = db.next_seq(conn, game_id)
            db.insert_rally(conn, game_id, seq, winner)
            db.upsert_checkpoint(
                conn,
                game_id,
                continuation.next_anchor_seq,
                json.dumps(state_to_dict(continuation.next_anchor_state), ensure_ascii=False),
            )
            if new_state.ended:
                db.update_game_end(conn, game_id, True, new_state.winner)

        return board_from_state(game_id, config, new_state)


def correct_rally(
    conn: sqlite3.Connection, game_id: int, seq: int, new_winner: int
) -> CorrectionOut:
    """裁判更正旧球胜方。

    预演整局：若更正会让已记的后续球落在局末之后，则整体退回（不修改任何
    逐球数据、不触碰续算快照），仅写一条拒绝审计，并指出首个越界球序号；
    通过则在单事务内替换胜方、写接受审计、按更正后整局重放重建续算快照、
    同步局末标记。更正提交后，下一球即按改过的比分、站位与发球权续算。
    """
    with game_lock(game_id):
        row = db.get_game(conn, game_id)
        if row is None:
            raise ServiceError(404, f"局 {game_id} 不存在")
        config = build_config(row)
        target = db.get_rally_by_seq(conn, game_id, seq)
        if target is None:
            raise ServiceError(404, f"局 {game_id} 第 {seq} 球不存在，无法更正")
        old_winner = int(target["winner"])
        if old_winner == new_winner:
            raise ServiceError(
                422,
                f"第 {seq} 球原胜方已是 {old_winner} 队，无需更正",
            )

        # 预演：替换该球后按入账先后重放整局，检查越界
        trial_winners = [
            (r["seq"], new_winner if r["seq"] == seq else r["winner"])
            for r in db.list_rallies(conn, game_id)
        ]
        trial_state = replay(config, trial_winners, stop_on_extraneous=True)
        if trial_state.first_extraneous is not None:
            reason = (
                f"更正第 {seq} 球会使本局提前结束，"
                f"第 {trial_state.first_extraneous} 球及之后的已记球落在局末之后，"
                "更正已退回"
            )
            with db.transaction(conn):
                db.record_correction(conn, game_id, seq, old_winner, new_winner, False, reason)
            # 退回：逐球数据与续算快照均保持原局面
            return CorrectionOut(
                game_id=game_id,
                rally_seq=seq,
                old_winner=old_winner,
                new_winner=new_winner,
                accepted=False,
                reject_reason=reason,
                first_extraneous_seq=trial_state.first_extraneous,
                scoreboard=_scoreboard(conn, game_id, config),
            )

        # 通过：原子写入更正 + 审计，并用更正后的整局重放重建续算快照
        head = len(trial_winners)  # seq 从 1 连续，长度即最大 seq
        anchor_seq = max(0, head - TAIL_WINDOW)
        final_state, anchor_snapshot = replay_with_snapshot(
            config, trial_winners, anchor_seq
        )
        with db.transaction(conn):
            db.update_rally_winner(conn, target["id"], new_winner)
            db.record_correction(conn, game_id, seq, old_winner, new_winner, True, None)
            db.upsert_checkpoint(
                conn,
                game_id,
                anchor_seq,
                json.dumps(state_to_dict(anchor_snapshot), ensure_ascii=False),
            )
            db.update_game_end(conn, game_id, final_state.ended, final_state.winner)

        return CorrectionOut(
            game_id=game_id,
            rally_seq=seq,
            old_winner=old_winner,
            new_winner=new_winner,
            accepted=True,
            reject_reason=None,
            first_extraneous_seq=None,
            scoreboard=board_from_state(game_id, config, final_state),
        )


def list_corrections(conn: sqlite3.Connection, game_id: int) -> list[dict]:
    if db.get_game(conn, game_id) is None:
        raise ServiceError(404, f"局 {game_id} 不存在")
    rows = conn.execute(
        "SELECT * FROM corrections WHERE game_id = ? ORDER BY id", (game_id,)
    ).fetchall()
    return [dict(r) for r in rows]
