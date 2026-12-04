"""SQLite 持久层。

并发模型：
* WAL 模式 + busy_timeout，多读单写；
* 所有写操作使用 ``BEGIN IMMEDIATE`` 直接拿写锁，配合路由层按局加的
  进程内互斥锁，保证“裁判更正旧球”和“助理同时报新球”按入账先后串行化，
  整局核对（逐球回放）基于一致的快照完成。
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    team1_positions     TEXT NOT NULL,          -- JSON: {"left":..., "right":...}
    team2_positions     TEXT NOT NULL,
    first_server_team   INTEGER NOT NULL,
    ended               INTEGER NOT NULL DEFAULT 0,
    winner_team         INTEGER,
    created_at          TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS rallies (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id     INTEGER NOT NULL REFERENCES games(id),
    seq         INTEGER NOT NULL,               -- 局内入账先后序号，从 1 起
    winner      INTEGER NOT NULL,               -- 1 或 2
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (game_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_rallies_game_seq ON rallies(game_id, seq);

CREATE TABLE IF NOT EXISTS corrections (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id         INTEGER NOT NULL REFERENCES games(id),
    rally_seq       INTEGER NOT NULL,
    old_winner      INTEGER NOT NULL,
    new_winner      INTEGER NOT NULL,
    accepted        INTEGER NOT NULL,
    reject_reason   TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_corrections_game ON corrections(game_id);
"""


def connect() -> sqlite3.Connection:
    # check_same_thread=False：每请求一个连接，FastAPI 线程池可能把请求
    # 分派到不同线程；写串行性由 BEGIN IMMEDIATE + 局锁保证。
    conn = sqlite3.connect(
        settings.db_path,
        timeout=settings.busy_timeout_ms / 1000,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {settings.busy_timeout_ms}")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    os.makedirs(os.path.dirname(settings.db_path) or ".", exist_ok=True)
    conn = connect()
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """立即型写事务：进入即拿写锁，提交/回滚由上下文负责。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# ---------- games ----------


def create_game(
    conn: sqlite3.Connection,
    team1: dict[str, str],
    team2: dict[str, str],
    first_server_team: int,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO games (team1_positions, team2_positions, first_server_team)
        VALUES (?, ?, ?)
        """,
        (
            json.dumps(team1, ensure_ascii=False),
            json.dumps(team2, ensure_ascii=False),
            first_server_team,
        ),
    )
    return int(cur.lastrowid)


def get_game(conn: sqlite3.Connection, game_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()


def update_game_end(
    conn: sqlite3.Connection, game_id: int, ended: bool, winner_team: int | None
) -> None:
    conn.execute(
        "UPDATE games SET ended = ?, winner_team = ? WHERE id = ?",
        (1 if ended else 0, winner_team, game_id),
    )


# ---------- rallies ----------


def next_seq(conn: sqlite3.Connection, game_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM rallies WHERE game_id = ?",
        (game_id,),
    ).fetchone()
    return int(row["next_seq"])


def insert_rally(conn: sqlite3.Connection, game_id: int, seq: int, winner: int) -> int:
    cur = conn.execute(
        "INSERT INTO rallies (game_id, seq, winner) VALUES (?, ?, ?)",
        (game_id, seq, winner),
    )
    return int(cur.lastrowid)


def list_rallies(conn: sqlite3.Connection, game_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, seq, winner, created_at FROM rallies WHERE game_id = ? ORDER BY seq",
        (game_id,),
    ).fetchall()


def get_rally_by_seq(conn: sqlite3.Connection, game_id: int, seq: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM rallies WHERE game_id = ? AND seq = ?",
        (game_id, seq),
    ).fetchone()


def update_rally_winner(conn: sqlite3.Connection, rally_id: int, new_winner: int) -> None:
    conn.execute("UPDATE rallies SET winner = ? WHERE id = ?", (new_winner, rally_id))


def record_correction(
    conn: sqlite3.Connection,
    game_id: int,
    rally_seq: int,
    old_winner: int,
    new_winner: int,
    accepted: bool,
    reject_reason: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO corrections
            (game_id, rally_seq, old_winner, new_winner, accepted, reject_reason)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (game_id, rally_seq, old_winner, new_winner, 1 if accepted else 0, reject_reason),
    )
