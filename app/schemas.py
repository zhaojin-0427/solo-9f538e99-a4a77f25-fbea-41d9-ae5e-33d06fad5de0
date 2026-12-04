"""请求/响应 Pydantic 模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

Side = Literal["left", "right"]


class TeamSetup(BaseModel):
    left: str = Field(..., min_length=1, description="左区队员名称")
    right: str = Field(..., min_length=1, description="右区队员名称")


class CreateGameRequest(BaseModel):
    team1: TeamSetup = Field(..., description="1 队初始左右站位")
    team2: TeamSetup = Field(..., description="2 队初始左右站位")
    first_server_team: Literal[1, 2] = Field(..., description="首发队")

    @model_validator(mode="after")
    def unique_players(self) -> CreateGameRequest:
        names = [self.team1.left, self.team1.right, self.team2.left, self.team2.right]
        if len(set(names)) != 4:
            raise ValueError("四名队员名称必须两两不同")
        return self


class RallyRequest(BaseModel):
    winner: Literal[1, 2] = Field(..., description="本球胜方队伍")


class CorrectionRequest(BaseModel):
    new_winner: Literal[1, 2] = Field(..., description="更正后的胜方队伍")


class PlayerInfo(BaseModel):
    team: int
    side: Side
    player: str


class TeamPositions(BaseModel):
    left: str
    right: str


class ScoreboardResponse(BaseModel):
    game_id: int
    # 同一入账状态：已入账并生效的球数；调用方据此判断是否为同一次读取
    entry_seq: int
    score: dict[int, int]
    positions: dict[int, TeamPositions]
    next_server: PlayerInfo | None
    next_receiver: PlayerInfo | None
    ended: bool
    winner_team: int | None
    end_reason: str | None


class RallyOut(BaseModel):
    id: int
    seq: int
    winner: int
    created_at: str


class CorrectionOut(BaseModel):
    game_id: int
    rally_seq: int
    old_winner: int
    new_winner: int
    accepted: bool
    reject_reason: str | None
    first_extraneous_seq: int | None = None
    scoreboard: ScoreboardResponse


class GameCreatedOut(BaseModel):
    game_id: int
    scoreboard: ScoreboardResponse
