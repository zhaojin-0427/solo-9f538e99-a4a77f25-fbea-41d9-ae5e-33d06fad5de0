"""HTTP 路由与应用入口。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import db, services
from .auth import require_role
from .schemas import (
    CorrectionOut,
    CorrectionRequest,
    CreateGameRequest,
    GameCreatedOut,
    RallyOut,
    RallyRequest,
    ScoreboardResponse,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    # 每请求一个连接（SQLite 连接不应在事件循环线程间共享）
    app.state.conn_factory = db.connect
    yield


app = FastAPI(
    title="羽毛球双打单局记分接口",
    version="1.0.0",
    description=(
        "FastAPI + SQLite 实现的羽毛球双打 21 分制单局记分服务。\n\n"
        "鉴权：请求头 `X-API-Key`，默认 `umpire-key`（裁判，可报球/更正）"
        "或 `assistant-key`（助理，仅可报球）。点右上角 **Authorize** 后即可在本页演示。"
    ),
    lifespan=lifespan,
)


@app.exception_handler(services.ServiceError)
async def service_error_handler(request: Request, exc: services.ServiceError):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message, **exc.extra})


def get_conn(request: Request) -> Iterator:
    conn = request.app.state.conn_factory()
    try:
        yield conn
    finally:
        conn.close()


@app.get("/health", tags=["系统"], summary="健康检查")
def health():
    return {"status": "ok"}


@app.post(
    "/games",
    response_model=GameCreatedOut,
    status_code=201,
    tags=["比赛"],
    summary="开局：录入双方初始左右站位与首发队",
    dependencies=[Depends(require_role("umpire", "assistant"))],
)
def create_game(payload: CreateGameRequest, conn=Depends(get_conn)):
    return services.create_game(conn, payload)


@app.get(
    "/games/{game_id}/scoreboard",
    response_model=ScoreboardResponse,
    tags=["比赛"],
    summary="记分屏：一次查到同一入账状态的比分/下一发球/左右区",
)
def scoreboard(game_id: int, conn=Depends(get_conn)):
    return services._scoreboard(conn, game_id)


@app.get(
    "/games/{game_id}/rallies",
    response_model=list[RallyOut],
    tags=["比赛"],
    summary="按入账先后查看逐球胜方",
    dependencies=[Depends(require_role("umpire", "assistant"))],
)
def rallies(game_id: int, conn=Depends(get_conn)):
    return services.list_rallies(conn, game_id)


@app.post(
    "/games/{game_id}/rallies",
    response_model=ScoreboardResponse,
    tags=["比赛"],
    summary="报新球（裁判/助理均可，按入账先后核对）",
    dependencies=[Depends(require_role("umpire", "assistant"))],
)
def add_rally(game_id: int, payload: RallyRequest, conn=Depends(get_conn)):
    return services.add_rally(conn, game_id, payload.winner)


@app.patch(
    "/games/{game_id}/rallies/{seq}",
    response_model=CorrectionOut,
    tags=["比赛"],
    summary="裁判更正旧球胜方（越界则退回并指出首个越界球）",
    dependencies=[Depends(require_role("umpire"))],
)
def correct_rally(game_id: int, seq: int, payload: CorrectionRequest, conn=Depends(get_conn)):
    return services.correct_rally(conn, game_id, seq, payload.new_winner)


@app.get(
    "/games/{game_id}/corrections",
    tags=["比赛"],
    summary="更正审计记录",
    dependencies=[Depends(require_role("umpire"))],
)
def corrections(game_id: int, conn=Depends(get_conn)):
    return services.list_corrections(conn, game_id)
