"""API 集成测试（TestClient + 临时 SQLite）。"""

import os
import tempfile

import pytest

# 在导入应用前指定临时数据库
_tmp = tempfile.TemporaryDirectory()
os.environ["SCORE_DB_PATH"] = os.path.join(_tmp.name, "test.db")
os.environ["UMPIRE_API_KEY"] = "umpire-key"
os.environ["ASSISTANT_API_KEY"] = "assistant-key"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

UMPIRE = {"X-API-Key": "umpire-key"}
ASSISTANT = {"X-API-Key": "assistant-key"}
NO_AUTH = {}


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def new_game(client) -> int:
    resp = client.post(
        "/games",
        headers=UMPIRE,
        json={
            "team1": {"left": "甲左", "right": "甲右"},
            "team2": {"left": "乙左", "right": "乙右"},
            "first_server_team": 1,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["game_id"]


def test_auth_required_and_role_boundary(client):
    resp = client.post(
        "/games",
        headers=NO_AUTH,
        json={
            "team1": {"left": "a", "right": "b"},
            "team2": {"left": "c", "right": "d"},
            "first_server_team": 1,
        },
    )
    assert resp.status_code == 401

    resp = client.post(
        "/games",
        headers={"X-API-Key": "wrong"},
        json={
            "team1": {"left": "a", "right": "b"},
            "team2": {"left": "c", "right": "d"},
            "first_server_team": 1,
        },
    )
    assert resp.status_code == 401

    gid = new_game(client)
    # 助理不能更正
    resp = client.patch(f"/games/{gid}/rallies/1", headers=ASSISTANT, json={"new_winner": 2})
    assert resp.status_code == 403


def test_full_flow_serving_positions_and_scoreboard(client):
    gid = new_game(client)
    board = client.get(f"/games/{gid}/scoreboard").json()
    assert board["score"] == {"1": 0, "2": 0}
    assert board["next_server"] == {"team": 1, "side": "right", "player": "甲右"}
    assert board["entry_seq"] == 0

    # 球1：发球方 1 赢 -> 换位，1 分奇数左区
    board = client.post(f"/games/{gid}/rallies", headers=ASSISTANT, json={"winner": 1}).json()
    assert board["score"] == {"1": 1, "2": 0}
    assert board["next_server"]["side"] == "left"
    assert board["next_server"]["player"] == "甲右"  # 换位后甲右到左区

    # 球2：接发方 2 赢 -> 不换位，接过发球权，2 队 1 分左区
    board = client.post(f"/games/{gid}/rallies", headers=ASSISTANT, json={"winner": 2}).json()
    assert board["score"] == {"1": 1, "2": 1}
    assert board["next_server"] == {"team": 2, "side": "left", "player": "乙左"}

    # 球3：2 队再赢 -> 2 队换位，2 分偶数右区，发球员换到右区的乙左
    board = client.post(f"/games/{gid}/rallies", headers=UMPIRE, json={"winner": 2}).json()
    assert board["next_server"] == {"team": 2, "side": "right", "player": "乙左"}
    assert board["positions"]["2"] == {"left": "乙右", "right": "乙左"}


def test_correction_changes_serving_side(client):
    """题目要求实测：更正旧球后的发球位置。"""
    gid = new_game(client)
    # 球1 误记 2 赢；球2、球3 均 2 赢 -> 2 队 3 分，左区，发球员乙左
    for w in (2, 2, 2):
        board = client.post(f"/games/{gid}/rallies", headers=ASSISTANT, json={"winner": w}).json()
    assert board["score"] == {"1": 0, "2": 3}
    assert board["next_server"]["side"] == "left"
    assert board["next_server"]["player"] == "乙左"

    # 裁判把球1 更正为 1 赢
    resp = client.patch(f"/games/{gid}/rallies/1", headers=UMPIRE, json={"new_winner": 1})
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["accepted"] is True
    sb = out["scoreboard"]
    # 重放：球1 1赢(1队换位)，球2/3 2赢 -> 比分 1:2，2 队 2 分偶数右区
    assert sb["score"] == {"1": 1, "2": 2}
    assert sb["next_server"]["team"] == 2
    assert sb["next_server"]["side"] == "right"
    # 2 队在球3 以发球方赢球换位，乙左换到右区
    assert sb["next_server"]["player"] == "乙左"
    # 1 队在球1 换位过一次
    assert sb["positions"]["1"] == {"left": "甲右", "right": "甲左"}
    # 逐球记录已被修正
    rallies = client.get(f"/games/{gid}/rallies", headers=UMPIRE).json()
    assert [r["winner"] for r in rallies] == [1, 2, 2]


def test_correction_rejected_when_rallies_become_extraneous(client):
    """题目要求实测：更正使后续球越过局末 -> 退回并指出首个越界球。"""
    gid = new_game(client)
    # 先交替打到 19:19（共 38 球，均未到 21 分，局未结束）
    for _ in range(19):
        client.post(f"/games/{gid}/rallies", headers=ASSISTANT, json={"winner": 1})
        client.post(f"/games/{gid}/rallies", headers=ASSISTANT, json={"winner": 2})
    # 球39 误记 2 赢 -> 19:20；球40 记 1 赢 -> 20:20；球41 记 1 赢 -> 21:20
    # 21:20 未领先两分，局仍在进行，全部入账合法
    for winner in (2, 1, 1):
        client.post(f"/games/{gid}/rallies", headers=ASSISTANT, json={"winner": winner})
    before = client.get(f"/games/{gid}/scoreboard").json()
    assert before["score"] == {"1": 21, "2": 20}
    assert before["ended"] is False

    # 把球39 更正为 1 赢：重放至球40 即 21:19，本局在第40球结束，
    # 第41球成为首个落在局末之后的越界球 -> 更正必须退回
    resp = client.patch(f"/games/{gid}/rallies/39", headers=UMPIRE, json={"new_winner": 1})
    assert resp.status_code == 200
    out = resp.json()
    assert out["accepted"] is False
    assert out["first_extraneous_seq"] == 41
    assert "41" in out["reject_reason"]

    # 数据完全未变（仍是更正前的入账状态）
    after = client.get(f"/games/{gid}/scoreboard").json()
    assert after["score"] == before["score"]
    assert after["entry_seq"] == before["entry_seq"]
    rallies = client.get(f"/games/{gid}/rallies", headers=UMPIRE).json()
    assert [r["winner"] for r in rallies[38:]] == [2, 1, 1]

    # 审计记录可查
    audits = client.get(f"/games/{gid}/corrections", headers=UMPIRE).json()
    assert audits[-1]["accepted"] == 0 and audits[-1]["rally_seq"] == 39


def test_game_end_and_winner_displayed(client):
    gid = new_game(client)
    board = None
    for _ in range(21):
        board = client.post(f"/games/{gid}/rallies", headers=ASSISTANT, json={"winner": 1}).json()
    assert board["ended"] is True
    assert board["winner_team"] == 1
    assert board["next_server"] is None
    assert board["end_reason"]
    # 结束后拒绝新球
    resp = client.post(f"/games/{gid}/rallies", headers=ASSISTANT, json={"winner": 2})
    assert resp.status_code == 409


def test_cap_30(client):
    gid = new_game(client)
    # 打到 29:29：交替到 20:20，再交替九轮 -> 29:29
    for _ in range(20):
        client.post(f"/games/{gid}/rallies", headers=ASSISTANT, json={"winner": 1})
        client.post(f"/games/{gid}/rallies", headers=ASSISTANT, json={"winner": 2})
    for _ in range(9):
        client.post(f"/games/{gid}/rallies", headers=ASSISTANT, json={"winner": 1})
        client.post(f"/games/{gid}/rallies", headers=ASSISTANT, json={"winner": 2})
    board = client.get(f"/games/{gid}/scoreboard").json()
    assert board["score"] == {"1": 29, "2": 29}
    assert board["ended"] is False
    board = client.post(f"/games/{gid}/rallies", headers=ASSISTANT, json={"winner": 2}).json()
    assert board["ended"] is True and board["winner_team"] == 2
    assert "30" in board["end_reason"]


def test_correct_missing_rally_404(client):
    gid = new_game(client)
    resp = client.patch(f"/games/{gid}/rallies/99", headers=UMPIRE, json={"new_winner": 1})
    assert resp.status_code == 404


def test_concurrent_rallies_are_serialized_by_entry_order(client):
    """助理并发报球：入账先后严格连续，最终球数与请求数一致。"""
    import concurrent.futures

    gid = new_game(client)

    def post_one(i: int):
        return client.post(
            f"/games/{gid}/rallies",
            headers=ASSISTANT,
            json={"winner": 1 if i % 2 == 0 else 2},
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(post_one, i) for i in range(16)]
        results = [f.result() for f in futures]
    assert all(r.status_code == 200 for r in results)
    rallies = client.get(f"/games/{gid}/rallies", headers=UMPIRE).json()
    assert [r["seq"] for r in rallies] == list(range(1, 17))
    board = client.get(f"/games/{gid}/scoreboard").json()
    assert board["entry_seq"] == 16
    assert sum(board["score"].values()) == 16


def test_duplicate_player_names_rejected(client):
    resp = client.post(
        "/games",
        headers=UMPIRE,
        json={
            "team1": {"left": "甲", "right": "乙"},
            "team2": {"left": "丙", "right": "甲"},
            "first_server_team": 1,
        },
    )
    assert resp.status_code == 422
