"""续算快照 + 末尾 4 球窗口优化的专项测试。

覆盖：
* 热路径每次报球只读末尾 ≤4 个球，且每次成功报球恰好写一次续算快照；
* 新局/重启后新连接仍从 SQLite 快照续算，回包与整局重放预言一致；
* 升级前的旧 SQLite 卷（无 game_checkpoints）首次成功报球整局重放迁移；
* 提交失败整体回滚，下一次报球从上次成功局面继续；
* 裁判改分后快照重建，下一球按改过的比分/站位/发球权计算；
* 更正被退回时快照与局面保持原样。
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

# 与 test_api.py 一致：导入应用前指定测试库与 Key（若 test_api 先导入则复用其配置）
os.environ.setdefault("SCORE_DB_PATH", os.path.join(tempfile.mkdtemp(prefix="gsb-cp-"), "cp.db"))
os.environ.setdefault("UMPIRE_API_KEY", "umpire-key")
os.environ.setdefault("ASSISTANT_API_KEY", "assistant-key")

from app import db as dbmod  # noqa: E402
from app import services  # noqa: E402
from app.main import app  # noqa: E402
from app.scoring import (  # noqa: E402
    GameConfig,
    replay,
    replay_with_snapshot,
    state_from_dict,
    state_to_dict,
)

UMPIRE = {"X-API-Key": "umpire-key"}
ASSISTANT = {"X-API-Key": "assistant-key"}

TEAMS = {
    "team1": {"left": "甲左", "right": "甲右"},
    "team2": {"left": "乙左", "right": "乙右"},
    "first_server_team": 1,
}


def config() -> GameConfig:
    return GameConfig(
        team1=dict(TEAMS["team1"]),
        team2=dict(TEAMS["team2"]),
        first_server_team=1,
    )


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def new_game(client) -> int:
    resp = client.post("/games", headers=UMPIRE, json=TEAMS)
    assert resp.status_code == 201, resp.text
    return resp.json()["game_id"]


def post_rally(client, gid: int, winner: int, headers=ASSISTANT):
    return client.post(f"/games/{gid}/rallies", headers=headers, json={"winner": winner})


def assert_board_matches_oracle(board: dict, winners: list[int], gid: int) -> None:
    """HTTP 回包（JSON 形态）必须等于从开局配置整局重放的预言局面。"""
    state = replay(config(), [(i + 1, w) for i, w in enumerate(winners)])
    assert board["game_id"] == gid
    assert board["entry_seq"] == state.rallies_played
    assert board["score"] == {str(k): v for k, v in state.score.items()}
    assert board["ended"] is state.ended
    assert board["winner_team"] == state.winner
    assert board["end_reason"] == state.end_reason
    if state.ended:
        assert board["next_server"] is None
        assert board["next_receiver"] is None
    else:
        from app.scoring import next_receiver, next_server

        assert board["next_server"] == next_server(state)
        assert board["next_receiver"] == next_receiver(state)
    assert board["positions"]["1"] == state.positions[1]
    assert board["positions"]["2"] == state.positions[2]


# ---------- 热路径读上限与写入次数（进程内计数间谍） ----------


def test_warm_path_reads_at_most_four_tail_rallies_and_one_checkpoint_write_per_rally(
    client, monkeypatch
):
    gid = new_game(client)
    tail_counts: list[int] = []
    full_counts: list[int] = []
    cp_writes = 0

    orig_tail = dbmod.list_tail_rallies
    orig_full = dbmod.list_rallies
    orig_upsert = dbmod.upsert_checkpoint

    def tail_spy(conn, game_id, limit=4):
        rows = orig_tail(conn, game_id, limit)
        tail_counts.append(len(rows))
        return rows

    def full_spy(conn, game_id):
        rows = orig_full(conn, game_id)
        full_counts.append(len(rows))
        return rows

    def upsert_spy(conn, game_id, anchor_seq, state_json):
        nonlocal cp_writes
        cp_writes += 1
        return orig_upsert(conn, game_id, anchor_seq, state_json)

    monkeypatch.setattr(dbmod, "list_tail_rallies", tail_spy)
    monkeypatch.setattr(dbmod, "list_rallies", full_spy)
    monkeypatch.setattr(dbmod, "upsert_checkpoint", upsert_spy)

    winners = [1, 2, 1, 2, 1, 2, 1, 2, 1, 2, 1, 2]
    last_board = None
    for w in winners:
        resp = post_rally(client, gid, w)
        assert resp.status_code == 200, resp.text
        last_board = resp.json()

    # 每次报球读取的旧球行数：0,1,2,3，之后恒为 4（SQL LIMIT 4 的实际行数）
    assert tail_counts == [0, 1, 2, 3] + [4] * 8
    # 新局开局已有 seq=0 快照：热路径绝不整局读 rallies
    assert full_counts == []
    # 12 次成功报球 -> 12 次续算快照写入（与 rally INSERT 同事务）
    assert cp_writes == 12
    assert_board_matches_oracle(last_board, winners, gid)


def test_incremental_boards_match_full_replay_for_long_sequence(client):
    gid = new_game(client)
    winners: list[int] = []
    # 30 球交替 -> 15:15，局未结束；逐球核对增量回包
    for i in range(30):
        w = 1 if i % 2 == 0 else 2
        winners.append(w)
        resp = post_rally(client, gid, w)
        assert resp.status_code == 200, resp.text
        assert_board_matches_oracle(resp.json(), winners, gid)

    # 记分屏 GET（整局回放）与最后一次报球回包一致
    board = client.get(f"/games/{gid}/scoreboard").json()
    assert_board_matches_oracle(board, winners, gid)


# ---------- 重启 / 新连接后按上限续算 ----------


def test_checkpoint_survives_new_connection_and_restart_like_reinit(tmp_path, monkeypatch):
    db_path = tmp_path / "restart" / "badminton.db"
    db_path.parent.mkdir(parents=True)
    monkeypatch.setattr(
        dbmod,
        "settings",
        SimpleNamespace(db_path=str(db_path), busy_timeout_ms=5000),
    )
    dbmod.init_db()

    conn = dbmod.connect()
    try:
        game = services.create_game(conn, _create_payload())
        gid = game.game_id
        winners = [1, 1, 2, 2, 1, 2, 1, 2, 1]  # 9 球
        for idx, w in enumerate(winners, start=1):
            board = services.add_rally(conn, gid, w)
            assert board.entry_seq == idx
        assert dbmod.get_checkpoint(conn, gid)["anchor_seq"] == 5  # 9-4
    finally:
        conn.close()

    # 模拟进程重启：重新执行建表初始化，并用全新连接继续
    dbmod.init_db()
    conn2 = dbmod.connect()
    tail_counts: list[int] = []
    orig_tail = dbmod.list_tail_rallies

    def tail_spy(c, gid, limit=4):
        rows = orig_tail(c, gid, limit)
        tail_counts.append(len(rows))
        return rows

    monkeypatch.setattr(dbmod, "list_tail_rallies", tail_spy)
    try:
        board = services.add_rally(conn2, gid, 2)  # 第 10 球
        winners.append(2)
        state = replay(config(), [(i + 1, w) for i, w in enumerate(winners)])
        assert board.entry_seq == 10
        assert board.score == state.score
        assert tail_counts == [4]  # 重启后仍然只读末尾 4 球
        cp = dbmod.get_checkpoint(conn2, gid)
        assert cp["anchor_seq"] == 6  # 10-4
    finally:
        conn2.close()


def _create_payload():
    from app.schemas import CreateGameRequest

    return CreateGameRequest(**TEAMS)


# ---------- 旧 SQLite 卷升级迁移 ----------

OLD_SCHEMA = """
CREATE TABLE games (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    team1_positions     TEXT NOT NULL,
    team2_positions     TEXT NOT NULL,
    first_server_team   INTEGER NOT NULL,
    ended               INTEGER NOT NULL DEFAULT 0,
    winner_team         INTEGER,
    created_at          TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE rallies (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id     INTEGER NOT NULL REFERENCES games(id),
    seq         INTEGER NOT NULL,
    winner      INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (game_id, seq)
);
CREATE INDEX idx_rallies_game_seq ON rallies(game_id, seq);
CREATE TABLE corrections (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id         INTEGER NOT NULL REFERENCES games(id),
    rally_seq       INTEGER NOT NULL,
    old_winner      INTEGER NOT NULL,
    new_winner      INTEGER NOT NULL,
    accepted        INTEGER NOT NULL,
    reject_reason   TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def _seed_legacy_volume(db_path: os.PathLike, winners: list[int], ended: bool = False):
    """用升级前的旧 schema 建卷并播种一局，返回 game_id。"""
    raw = sqlite3.connect(str(db_path))
    try:
        raw.executescript(OLD_SCHEMA)
        cur = raw.execute(
            "INSERT INTO games (team1_positions, team2_positions, first_server_team, ended) "
            "VALUES (?, ?, ?, ?)",
            (
                json.dumps(TEAMS["team1"], ensure_ascii=False),
                json.dumps(TEAMS["team2"], ensure_ascii=False),
                1,
                1 if ended else 0,
            ),
        )
        gid = int(cur.lastrowid)
        for seq, w in enumerate(winners, start=1):
            raw.execute(
                "INSERT INTO rallies (game_id, seq, winner) VALUES (?, ?, ?)", (gid, seq, w)
            )
        raw.commit()
        return gid
    finally:
        raw.close()


def test_legacy_volume_full_replay_once_then_bounded_warm_path(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy" / "badminton.db"
    db_path.parent.mkdir(parents=True)
    legacy_winners = [1, 2, 1, 2, 1, 2, 1, 2, 1, 2]  # 10 球，5:5
    gid = _seed_legacy_volume(db_path, legacy_winners)
    assert gid == 1

    monkeypatch.setattr(
        dbmod,
        "settings",
        SimpleNamespace(db_path=str(db_path), busy_timeout_ms=5000),
    )
    dbmod.init_db()  # 新代码启动迁移：CREATE TABLE IF NOT EXISTS game_checkpoints

    conn = dbmod.connect()
    full_counts: list[int] = []
    tail_counts: list[int] = []
    orig_full = dbmod.list_rallies
    orig_tail = dbmod.list_tail_rallies

    def full_spy(c, game_id):
        rows = orig_full(c, game_id)
        full_counts.append(len(rows))
        return rows

    def tail_spy(c, game_id, limit=4):
        rows = orig_tail(c, game_id, limit)
        tail_counts.append(len(rows))
        return rows

    monkeypatch.setattr(dbmod, "list_rallies", full_spy)
    monkeypatch.setattr(dbmod, "list_tail_rallies", tail_spy)

    try:
        # 升级后首次成功报球：允许整局重放（读到全部 10 个旧球）并建快照
        board = services.add_rally(conn, gid, 1)  # 第 11 球
        assert board.entry_seq == 11
        oracle = replay(config(), [(i + 1, w) for i, w in enumerate(legacy_winners + [1])])
        assert board.score == oracle.score
        assert full_counts == [10]  # 迁移只整局读这一次
        assert tail_counts == [4]  # 同一请求的末尾窗口读取也发生了（迁移解析前先读尾窗）

        cp = dbmod.get_checkpoint(conn, gid)
        assert cp is not None
        assert int(cp["anchor_seq"]) == 7  # 11-4
        _, snap7 = replay_with_snapshot(
            config(), [(i + 1, w) for i, w in enumerate(legacy_winners)], 7
        )
        assert json.loads(cp["state_json"]) == state_to_dict(snap7)

        # 第二次报球起：快照命中，不再整局读，尾窗恒为 4
        board2 = services.add_rally(conn, gid, 2)  # 第 12 球
        assert board2.entry_seq == 12
        assert full_counts == [10]  # 没有新增整局读取
        assert tail_counts == [4, 4]
        cp2 = dbmod.get_checkpoint(conn, gid)
        assert int(cp2["anchor_seq"]) == 8  # 12-4
    finally:
        conn.close()


def test_legacy_ended_game_rejected_and_checkpoint_reconciled(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy-ended" / "badminton.db"
    db_path.parent.mkdir(parents=True)
    gid = _seed_legacy_volume(db_path, [1] * 21, ended=True)  # 1 队 21:0 已结束

    monkeypatch.setattr(
        dbmod,
        "settings",
        SimpleNamespace(db_path=str(db_path), busy_timeout_ms=5000),
    )
    dbmod.init_db()
    conn = dbmod.connect()
    try:
        with pytest.raises(services.ServiceError) as exc:
            services.add_rally(conn, gid, 2)
        assert exc.value.status_code == 409
        # 拒收同时补齐了锚点 = 21-4 = 17 的续算快照
        cp = dbmod.get_checkpoint(conn, gid)
        assert cp is not None
        assert int(cp["anchor_seq"]) == 17
        # 再报一次仍 409，且快照已存在 -> 不再整局迁移
        full_counts: list[int] = []
        orig_full = dbmod.list_rallies

        def full_spy(c, game_id):
            rows = orig_full(c, game_id)
            full_counts.append(len(rows))
            return rows

        monkeypatch.setattr(dbmod, "list_rallies", full_spy)
        with pytest.raises(services.ServiceError) as exc2:
            services.add_rally(conn, gid, 2)
        assert exc2.value.status_code == 409
        assert full_counts == []
    finally:
        conn.close()


# ---------- 提交失败回滚 ----------


class _CommitFailureConn:
    """透明代理请求连接：第一次 ``commit()`` 抛错，模拟事务提交失败。"""

    def __init__(self, real: sqlite3.Connection):
        self._real = real
        self._commit_failed = False

    def commit(self):
        if not self._commit_failed:
            self._commit_failed = True
            raise sqlite3.OperationalError("injected commit failure")
        return self._real.commit()

    def rollback(self):
        return self._real.rollback()

    def close(self):
        return self._real.close()

    def __getattr__(self, name: str):
        return getattr(self._real, name)


def test_commit_failure_rolls_back_and_next_report_continues():
    fault_client = TestClient(app, raise_server_exceptions=False)
    with fault_client as fc:
        gid = new_game(fc)
        for w in (1, 2, 1, 2, 1):
            r = post_rally(fc, gid, w)
            assert r.status_code == 200, r.text

        # 把下一个请求的连接换成“提交必失败一次”的代理（真实走到 commit 边界）
        real_factory = app.state.conn_factory

        def flaky_factory():
            return _CommitFailureConn(dbmod.connect())

        app.state.conn_factory = flaky_factory
        try:
            # 第 6 球提交失败 -> 500，事务回滚
            r = post_rally(fc, gid, 2)
            assert r.status_code == 500
        finally:
            app.state.conn_factory = real_factory

        rallies = fc.get(f"/games/{gid}/rallies", headers=UMPIRE).json()
        assert [r["seq"] for r in rallies] == list(range(1, 6))
        assert [r["winner"] for r in rallies] == [1, 2, 1, 2, 1]

        # 下一次报球（重发第 6 球，胜方 2）从上次成功局面继续
        r = post_rally(fc, gid, 2)
        assert r.status_code == 200, r.text
        board = r.json()
        assert board["entry_seq"] == 6
        assert_board_matches_oracle(board, [1, 2, 1, 2, 1, 2], gid)

        conn = dbmod.connect()
        try:
            cp = dbmod.get_checkpoint(conn, gid)
            assert int(cp["anchor_seq"]) == 2  # 6-4
        finally:
            conn.close()


# ---------- 改分 / 退回 与快照的关系 ----------


def test_accepted_correction_rebuilds_checkpoint_and_next_rally_uses_corrected_state(client):
    gid = new_game(client)
    for w in (2, 2, 2):
        assert post_rally(client, gid, w).status_code == 200

    resp = client.patch(
        f"/games/{gid}/rallies/1", headers=UMPIRE, json={"new_winner": 1}
    )
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["accepted"] is True
    assert out["scoreboard"]["score"] == {"1": 1, "2": 2}

    conn = dbmod.connect()
    try:
        cp = dbmod.get_checkpoint(conn, gid)
        assert int(cp["anchor_seq"]) == 0  # 3 球 -> 锚点 0（开局局面）
        st = state_from_dict(json.loads(cp["state_json"]))
        assert st.score == {1: 0, 2: 0}
    finally:
        conn.close()

    # 下一球必须按改过的比分/站位/发球权计算：更正后局面 1:2，2 队右区
    # 乙左发球；球4 由接发的 1 队赢 -> 1 队 2 分偶数右区，右区队员为甲左。
    r = post_rally(client, gid, 1)
    assert r.status_code == 200, r.text
    board = r.json()
    assert board["entry_seq"] == 4
    assert board["score"] == {"1": 2, "2": 2}
    assert board["next_server"] == {"team": 1, "side": "right", "player": "甲左"}
    assert board["positions"]["1"] == {"left": "甲右", "right": "甲左"}
    assert_board_matches_oracle(board, [1, 2, 2, 1], gid)


def test_rejected_correction_keeps_original_checkpoint_and_next_rally_uses_it(client):
    gid = new_game(client)
    # 打到 20:20（40 球交替），球41=1 -> 21:20 未结束
    for _ in range(19):
        assert post_rally(client, gid, 1).status_code == 200
        assert post_rally(client, gid, 2).status_code == 200
    assert post_rally(client, gid, 2).status_code == 200  # 球39
    assert post_rally(client, gid, 1).status_code == 200  # 球40
    assert post_rally(client, gid, 1).status_code == 200  # 球41

    conn = dbmod.connect()
    try:
        cp_before = dbmod.get_checkpoint(conn, gid)
        anchor_before = int(cp_before["anchor_seq"])
        json_before = cp_before["state_json"]
        assert anchor_before == 37  # 41-4
    finally:
        conn.close()

    # 更正第 40 球 1->2：重放至球40 变为 19:21，本局在球40 结束，球41 越界 -> 退回
    resp = client.patch(
        f"/games/{gid}/rallies/40", headers=UMPIRE, json={"new_winner": 2}
    )
    out = resp.json()
    assert resp.status_code == 200
    assert out["accepted"] is False
    assert out["first_extraneous_seq"] == 41

    conn = dbmod.connect()
    try:
        cp_after = dbmod.get_checkpoint(conn, gid)
        assert int(cp_after["anchor_seq"]) == anchor_before
        assert cp_after["state_json"] == json_before  # 快照仍是原局面
    finally:
        conn.close()

    # 退回后下一球仍按原局面（21:20）续算：球42 记 2 赢 -> 21:21
    r = post_rally(client, gid, 2)
    assert r.status_code == 200, r.text
    board = r.json()
    assert board["entry_seq"] == 42
    assert board["score"] == {"1": 21, "2": 21}
    assert_board_matches_oracle(
        board,
        [1, 2] * 19 + [2, 1, 1, 2],  # 前 38 交替 + 球39=2/40=1/41=1/42=2
        gid,
    )


# ---------- /docs 演示面 ----------


def test_docs_and_openapi_expose_rally_endpoint(client):
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    path = "/games/{game_id}/rallies"
    assert path in spec["paths"]
    assert "post" in spec["paths"][path]
