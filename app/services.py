"""业务服务层：把逐球回放规则与 SQLite 事务粘合起来。"""

from __future__ import annotations

import json
import sqlite3
import threading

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
    GameConfig,
    InvalidConfigError,
    next_receiver,
    next_server,
    replay,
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


def _scoreboard(
    conn: sqlite3.Connection, game_id: int, config: GameConfig | None = None
) -> ScoreboardResponse:
    """一次读取内回放整局，保证比分/发球员/左右区来自同一入账状态。"""
    row = db.get_game(conn, game_id)
    if row is None:
        raise ServiceError(404, f"局 {game_id} 不存在")
    config = config or build_config(row)
    winners = [(r["seq"], r["winner"]) for r in db.list_rallies(conn, game_id)]
    state = replay(config, winners)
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


def list_rallies(conn: sqlite3.Connection, game_id: int) -> list[RallyOut]:
    if db.get_game(conn, game_id) is None:
        raise ServiceError(404, f"局 {game_id} 不存在")
    return [
        RallyOut(id=r["id"], seq=r["seq"], winner=r["winner"], created_at=r["created_at"])
        for r in db.list_rallies(conn, game_id)
    ]


def create_game(conn: sqlite3.Connection, payload) -> GameCreatedOut:
    team1 = payload.team1.model_dump()
    team2 = payload.team2.model_dump()
    try:
        config = GameConfig(team1=team1, team2=team2, first_server_team=payload.first_server_team)
        config.validate()
    except InvalidConfigError as exc:
        raise ServiceError(422, str(exc)) from exc
    with db.transaction(conn):
        game_id = db.create_game(conn, team1, team2, payload.first_server_team)
    return GameCreatedOut(game_id=game_id, scoreboard=_scoreboard(conn, game_id, config))


def add_rally(conn: sqlite3.Connection, game_id: int, winner: int) -> ScoreboardResponse:
    """助理/裁判报新球：按入账先后追加，并以整局回放核对结果。"""
    with game_lock(game_id):
        row = db.get_game(conn, game_id)
        if row is None:
            raise ServiceError(404, f"局 {game_id} 不存在")
        config = build_config(row)
        with db.transaction(conn):
            # 事务内回放，防止与更正并发交叉
            current = _scoreboard(conn, game_id, config)
            if current.ended:
                raise ServiceError(
                    409,
                    f"本局已结束（胜方：{current.winner_team} 队），不能再入账新球",
                )
            seq = db.next_seq(conn, game_id)
            db.insert_rally(conn, game_id, seq, winner)
            board = _scoreboard(conn, game_id, config)
            if not board.ended:
                return board
            db.update_game_end(conn, game_id, True, board.winner_team)
        # 事务提交后再读一次，返回已落盘的同一状态
        return _scoreboard(conn, game_id, config)


def correct_rally(
    conn: sqlite3.Connection, game_id: int, seq: int, new_winner: int
) -> CorrectionOut:
    """裁判更正旧球胜方。

    预演整局：若更正会让已记的后续球落在局末之后，则整体退回（不写库），
    并指出首个越界球序号；通过则原子替换并重放后续全部球。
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

        # 通过：原子写入更正，再整局回放并同步局结束标记
        with db.transaction(conn):
            db.update_rally_winner(conn, target["id"], new_winner)
            db.record_correction(conn, game_id, seq, old_winner, new_winner, True, None)
            board = _scoreboard(conn, game_id, config)
            db.update_game_end(conn, game_id, board.ended, board.winner_team)
        return CorrectionOut(
            game_id=game_id,
            rally_seq=seq,
            old_winner=old_winner,
            new_winner=new_winner,
            accepted=True,
            reject_reason=None,
            first_extraneous_seq=None,
            scoreboard=_scoreboard(conn, game_id, config),
        )


def list_corrections(conn: sqlite3.Connection, game_id: int) -> list[dict]:
    if db.get_game(conn, game_id) is None:
        raise ServiceError(404, f"局 {game_id} 不存在")
    rows = conn.execute(
        "SELECT * FROM corrections WHERE game_id = ? ORDER BY id", (game_id,)
    ).fetchall()
    return [dict(r) for r in rows]
