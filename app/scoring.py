"""羽毛球双打单局记分核心规则（纯函数实现，无框架/数据库依赖）。

规则来源：BWF 21 分每球得分制双打规则，结合本题要求：

* 每一球胜方 +1 分，且胜方下一球握有发球权。
* 发球队赢球：加分并交换本队左右站位，继续由本队发球。
* 接发队赢球：加分，接过发球权（不交换站位），按自己当前分数的
  奇偶决定从左区还是右区发球。
* 发球方偶数分在右区发球、奇数分在左区发球。
* 一方达到 21 分且至少领先 2 分，该局结束；双方僵持至 29:29 后，
  先到 30 分者胜（即 30 分封顶）。
"""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Iterable

WINNING_SCORE = 21
CAP_SCORE = 30
MIN_LEAD = 2
TEAMS = (1, 2)
SIDES = ("left", "right")


class ScoringError(Exception):
    """记分规则层面的错误（如对已结束的局继续入账）。"""


class InvalidConfigError(Exception):
    """开局配置不合法。"""


@dataclass(frozen=True)
class GameConfig:
    """开局配置：双方初始左右站位与首发队。"""

    team1: dict[str, str]  # {"left": 队员, "right": 队员}
    team2: dict[str, str]
    first_server_team: int  # 1 或 2

    def validate(self) -> None:
        if self.first_server_team not in TEAMS:
            raise InvalidConfigError("first_server_team 必须是 1 或 2")
        names: list[str] = []
        for idx, team in ((1, self.team1), (2, self.team2)):
            if set(team.keys()) != set(SIDES):
                raise InvalidConfigError(f"team{idx} 必须且只能包含 left/right 两个站位")
            if not all(isinstance(p, str) and p.strip() for p in team.values()):
                raise InvalidConfigError(f"team{idx} 的队员名称不能为空")
            names.extend(team.values())
        if len(set(names)) != 4:
            raise InvalidConfigError("四名队员名称必须两两不同")


@dataclass
class GameState:
    """某一时刻（逐球回放后）的完整局面。"""

    score: dict[int, int]
    # 每队当前左右区上的队员（左/右始终指持拍该队自己的场区方位）
    positions: dict[int, dict[str, str]]
    serving_team: int
    ended: bool = False
    winner: int | None = None
    end_reason: str | None = None
    # 已经入账并生效的球数（入账状态）
    rallies_played: int = 0
    # 回放中发现的首个“落在局末之后”的越界球序号；无则为 None
    first_extraneous: int | None = None


def check_end(score: dict[int, int]) -> tuple[bool, int | None, str | None]:
    """判断当前比分是否已结束本局，返回 (是否结束, 胜方, 结束原因)。"""
    s1, s2 = score[1], score[2]
    if s1 == CAP_SCORE or s2 == CAP_SCORE:
        winner = 1 if s1 == CAP_SCORE else 2
        return True, winner, f"先到 {CAP_SCORE} 分封顶"
    if s1 >= WINNING_SCORE and s1 - s2 >= MIN_LEAD:
        return True, 1, f"达到 {WINNING_SCORE} 分且领先至少 {MIN_LEAD} 分"
    if s2 >= WINNING_SCORE and s2 - s1 >= MIN_LEAD:
        return True, 2, f"达到 {WINNING_SCORE} 分且领先至少 {MIN_LEAD} 分"
    return False, None, None


def initial_state(config: GameConfig) -> GameState:
    """构造开局状态：首发队右区队员为首位发球员（0 分为偶数，右区发球）。"""
    return GameState(
        score={1: 0, 2: 0},
        positions={
            1: dict(config.team1),
            2: dict(config.team2),
        },
        serving_team=config.first_server_team,
    )


def serving_side(score_of_serving_team: int) -> str:
    """发球方当前分数为偶数在右区，奇数在左区。"""
    return "right" if score_of_serving_team % 2 == 0 else "left"


def play_rally(state: GameState, winner: int, rally_no: int | None = None) -> GameState:
    """在 ``state`` 上打一球，返回新状态。

    ``rally_no`` 仅用于在越界时给出可读的球号。
    """
    if winner not in TEAMS:
        raise ScoringError("胜方必须是 1 或 2")
    if state.ended:
        # 回放更正场景：后续球落在已结束的局之后
        if state.first_extraneous is None:
            state.first_extraneous = rally_no
        return state

    state.score[winner] += 1

    if winner == state.serving_team:
        # 发球队赢球：交换本队左右站位，继续由本队发球
        pos = state.positions[winner]
        pos["left"], pos["right"] = pos["right"], pos["left"]
    else:
        # 接发队赢球：只接过发球权，不交换任何一队的站位
        state.serving_team = winner

    ended, winner_team, reason = check_end(state.score)
    if ended:
        state.ended = True
        state.winner = winner_team
        state.end_reason = reason
    state.rallies_played += 1
    return state


def replay(
    config: GameConfig,
    rally_winners: Iterable[tuple[int, int]],
    stop_on_extraneous: bool = False,
) -> GameState:
    """从开局配置出发按入账先后回放整局。

    ``rally_winners`` 为 (seq, winner) 的有序序列。
    ``stop_on_extraneous`` 为 True 时（用于裁判更正的预演），一旦发现
    某球落在局末之后即停止回放，并在 ``first_extraneous`` 中给出首个
    越界球的序号；为 False 时（正常查询）会跳过越界球继续回放出
    最终稳定局面（正常流程不会写入越界球，因为新球接口会拒绝）。
    """
    state = initial_state(config)
    for seq, winner in rally_winners:
        if stop_on_extraneous and state.ended:
            state.first_extraneous = seq
            break
        play_rally(state, winner, rally_no=seq)
    return state


def next_server(state: GameState) -> dict[str, str] | None:
    """记分屏所需的下一发球信息；已结束则为 None。"""
    if state.ended:
        return None
    team = state.serving_team
    side = serving_side(state.score[team])
    return {
        "team": team,
        "side": side,
        "player": state.positions[team][side],
    }


def next_receiver(state: GameState) -> dict[str, str] | None:
    """接发球员信息（对方同区队员），方便记分屏展示。"""
    if state.ended:
        return None
    receiving_team = 2 if state.serving_team == 1 else 1
    side = serving_side(state.score[state.serving_team])
    return {
        "team": receiving_team,
        "side": side,
        "player": state.positions[receiving_team][side],
    }
