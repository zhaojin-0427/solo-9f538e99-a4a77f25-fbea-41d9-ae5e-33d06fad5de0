"""记分规则纯函数单测。"""

import pytest

from app.scoring import (
    GameConfig,
    InvalidConfigError,
    check_end,
    initial_state,
    play_rally,
    replay,
    serving_side,
)


def config() -> GameConfig:
    return GameConfig(
        team1={"left": "甲左", "right": "甲右"},
        team2={"left": "乙左", "right": "乙右"},
        first_server_team=1,
    )


def test_initial_server_is_right_player_at_even_score():
    state = initial_state(config())
    assert state.score == {1: 0, 2: 0}
    assert state.serving_team == 1
    assert serving_side(0) == "right"
    assert state.positions[1]["right"] == "甲右"


def test_serving_team_winner_swaps_positions_and_keeps_serve():
    state = initial_state(config())
    play_rally(state, 1)  # 1 队（发球方）赢
    assert state.score[1] == 1
    assert state.serving_team == 1
    # 左右交换
    assert state.positions[1] == {"left": "甲右", "right": "甲左"}
    # 接发队站位不动
    assert state.positions[2] == {"left": "乙左", "right": "乙右"}
    # 1 分奇数 -> 左区发球，发球员是换过来的“甲右”
    assert serving_side(1) == "left"
    assert state.positions[1]["left"] == "甲右"


def test_receiving_team_winner_takes_serve_without_swap():
    state = initial_state(config())
    play_rally(state, 2)  # 接发队 2 赢
    assert state.score == {1: 0, 2: 1}
    assert state.serving_team == 2
    # 双方都不换位
    assert state.positions[2] == {"left": "乙左", "right": "乙右"}
    assert state.positions[1] == {"left": "甲左", "right": "甲右"}
    # 2 队 1 分（奇数）-> 左区，发球员乙左
    assert state.positions[2]["left"] == "乙左"


def test_end_at_21_with_two_point_lead():
    ended, winner, reason = check_end({1: 21, 2: 19})
    assert ended and winner == 1 and reason is not None


def test_deuce_continues_past_21():
    assert check_end({1: 21, 2: 20})[0] is False
    assert check_end({1: 22, 2: 21})[0] is False
    ended, winner, _ = check_end({1: 23, 2: 21})
    assert ended and winner == 1


def test_cap_at_30():
    ended, winner, _ = check_end({1: 29, 2: 30})
    assert ended and winner == 2
    ended, winner, _ = check_end({1: 30, 2: 29})
    assert ended and winner == 1


def test_rally_after_end_is_extraneous():
    state = initial_state(config())
    # 1 队连赢 21 球结束
    for _ in range(21):
        play_rally(state, 1)
    assert state.ended and state.winner == 1
    # 第 22 球落在局末之后：比分不再变化，标记越界
    play_rally(state, 2, rally_no=22)
    assert state.score == {1: 21, 2: 0}
    assert state.first_extraneous == 22


def test_replay_after_correction_changes_serving_side():
    """记错一球并更正后，发球位置必须随重放改变。"""
    # 入账：球1 误记为 2 队赢；球2、球3 均为 2 队赢
    state_wrong = replay(config(), [(1, 2), (2, 2), (3, 2)])
    assert state_wrong.score == {1: 0, 2: 3}
    # 3 分奇数 -> 左区
    assert state_wrong.serving_team == 2
    assert state_wrong.positions[2]["left"] == "乙左"

    # 更正球1 为 1 队赢，整局重放
    state_fixed = replay(config(), [(1, 1), (2, 2), (3, 2)])
    assert state_fixed.score == {1: 1, 2: 2}
    assert state_fixed.serving_team == 2
    # 2 分偶数 -> 右区；2 队在球3 以发球方身份赢球并换位一次
    assert state_fixed.positions[2] == {"left": "乙右", "right": "乙左"}
    assert state_fixed.positions[2]["right"] == "乙左"
    # 1 队在球1 以发球方身份赢球并换位一次
    assert state_fixed.positions[1] == {"left": "甲右", "right": "甲左"}


def test_replay_stop_on_extraneous_flags_first_one():
    # 1 队连赢到 21 结束，之后还有两球
    winners = [(i, 1) for i in range(1, 22)] + [(22, 2), (23, 1)]
    state = replay(config(), winners, stop_on_extraneous=True)
    assert state.ended
    assert state.first_extraneous == 22


def test_invalid_config_rejected():
    bad = GameConfig(
        team1={"left": "甲", "right": "甲"},  # 同名
        team2={"left": "乙左", "right": "乙右"},
        first_server_team=1,
    )
    with pytest.raises(InvalidConfigError):
        bad.validate()
