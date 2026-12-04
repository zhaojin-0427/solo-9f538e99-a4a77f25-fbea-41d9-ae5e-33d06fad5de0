#!/usr/bin/env python3
"""端到端实测脚本：以 Dockerfile 的同一启动命令拉起单进程 uvicorn，
对一个“升级前旧 SQLite 卷”完成题目要求的全部实测：

  1. 旧卷（旧 schema、无 game_checkpoints）首次成功报球 -> 整局重放迁移一次；
  2. 稳态每次报球走末尾 ≤4 球窗口 + 续算快照（读球数由 pytest 间谍测试精确计量）；
  3. 裁判改分后，下一球按改过的比分/站位/发球权续算；
  4. 越界更正被退回时，逐球数据与续算快照保持原局面，下一球仍按原局面；
  5. 杀掉进程并用同一个 SQLite 文件重启 -> 续算不丢、仍走窗口；
  6. 用 SQLite 触发器制造续算写入失败（提交/写入失败）-> HTTP 500 且事务回滚，
     撤销故障后下一次报球从上次成功局面继续，seq 连续无重复；
  7. 已结束的局拒收新球（409）；
  8. /docs 与 /openapi.json 可访问。

用法（在仓库根目录）：
    .venv/bin/python scripts/verify_live.py            # 默认端口 8011
    .venv/bin/python scripts/verify_live.py --port 8011 --workdir /tmp/gsb

脚本只依赖标准库 + 仓库内 app 规则模块（用于独立预言核对）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.scoring import (  # noqa: E402
    GameConfig,
    next_receiver,
    next_server,
    replay,
    replay_with_snapshot,
    state_to_dict,
)

UMPIRE_KEY = "umpire-key"
ASSISTANT_KEY = "assistant-key"

TEAMS = {
    "team1": {"left": "甲左", "right": "甲右"},
    "team2": {"left": "乙左", "right": "乙右"},
    "first_server_team": 1,
}
CONFIG = GameConfig(
    team1=dict(TEAMS["team1"]),
    team2=dict(TEAMS["team2"]),
    first_server_team=1,
)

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

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))


def _parse(raw: str, content_type: str):
    if "application/json" in content_type or raw[:1] in ("{", "["):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"raw": raw}
    return raw


def http_request(base: str, method: str, path: str, body=None, key: str | None = UMPIRE_KEY):
    url = base + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("X-API-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, _parse(raw, resp.headers.get("content-type", ""))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, _parse(raw, exc.headers.get("content-type", "") if exc.headers else "")


def wait_health(base: str, proc: subprocess.Popen, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(base + "/health", timeout=3) as resp:
                if resp.status == 200:
                    return True
        except OSError:
            time.sleep(0.3)
    return False


def start_server(workdir: Path, db_path: Path, port: int, log_name: str):
    # 日志句柄随脚本生命周期保留，进程结束后由 OS 回收
    log_f = open(workdir / log_name, "wb")
    env = os.environ.copy()
    env["SCORE_DB_PATH"] = str(db_path)
    env["UMPIRE_API_KEY"] = UMPIRE_KEY
    env["ASSISTANT_API_KEY"] = ASSISTANT_KEY
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(ROOT),
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
    )
    return proc, log_f


def stop_server(proc: subprocess.Popen, log_f) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)
    log_f.close()


def expected_board(winners: list[int], gid: int) -> dict:
    state = replay(CONFIG, [(i + 1, w) for i, w in enumerate(winners)])
    return {
        "game_id": gid,
        "entry_seq": state.rallies_played,
        "score": {str(k): v for k, v in state.score.items()},
        "positions": {str(t): dict(state.positions[t]) for t in (1, 2)},
        "next_server": next_server(state),
        "next_receiver": next_receiver(state),
        "ended": state.ended,
        "winner_team": state.winner,
        "end_reason": state.end_reason,
    }


def db_connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def field_of(value, key: str):
    """HTTP 响应可能是 dict 或错误体；统一取字段用于日志。"""
    return value.get(key) if isinstance(value, dict) else value


def seed_legacy_volume(db_path: Path) -> tuple[int, int]:
    """用旧版 schema 播种：G1 十球进行中（[1,2]*5），G2 二十一球已结束。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(str(db_path))
    try:
        raw.executescript(OLD_SCHEMA)
        raw.execute(
            "INSERT INTO games (team1_positions, team2_positions, first_server_team, ended) "
            "VALUES (?, ?, 1, 0)",
            (json.dumps(TEAMS["team1"], ensure_ascii=False),
             json.dumps(TEAMS["team2"], ensure_ascii=False)),
        )
        g1 = int(raw.execute("SELECT last_insert_rowid()").fetchone()[0])
        for seq, w in enumerate([1, 2] * 5, start=1):
            raw.execute(
                "INSERT INTO rallies (game_id, seq, winner) VALUES (?, ?, ?)",
                (g1, seq, w),
            )
        raw.execute(
            "INSERT INTO games "
            "(team1_positions, team2_positions, first_server_team, ended, winner_team) "
            "VALUES (?, ?, 1, 1, 1)",
            (json.dumps(TEAMS["team1"], ensure_ascii=False),
             json.dumps(TEAMS["team2"], ensure_ascii=False)),
        )
        g2 = int(raw.execute("SELECT last_insert_rowid()").fetchone()[0])
        for seq in range(1, 22):
            raw.execute("INSERT INTO rallies (game_id, seq, winner) VALUES (?, ?, ?)", (g2, seq, 1))
        raw.commit()
        return g1, g2
    finally:
        raw.close()


def post_rally(base: str, gid: int, winner: int, key: str = ASSISTANT_KEY):
    return http_request(base, "POST", f"/games/{gid}/rallies", {"winner": winner}, key)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8011)
    parser.add_argument("--workdir", type=str, default="")
    args = parser.parse_args()

    workdir = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix="gsb-live-"))
    if args.workdir and workdir.exists():
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "data" / "badminton.db"
    base = f"http://127.0.0.1:{args.port}"

    print(f"工作目录（模拟 Docker 命名卷挂载点）: {workdir}")
    print(f"SQLite 卷文件: {db_path}")
    g1, g2 = seed_legacy_volume(db_path)
    print(f"旧卷播种完成: 进行中局 G{g1}（10 球），已结束局 G{g2}（21 球）\n")

    proc, log_f = start_server(workdir, db_path, args.port, "server-1.log")
    try:
        if not wait_health(base, proc):
            print("服务启动失败，见", workdir / "server-1.log")
            print((workdir / "server-1.log").read_text(errors="replace")[-4000:])
            return 2
        print(f"服务已启动（uvicorn 单进程，命令与 Dockerfile CMD 一致）: {base}\n")

        # ---- 0. /docs 与鉴权 ----
        code, docs = http_request(base, "GET", "/docs", key=None)
        check("/docs 返回 200 且为 Swagger 页面", code == 200 and isinstance(docs, str)
              and "swagger" in docs.lower(), f"HTTP {code}")
        code, spec = http_request(base, "GET", "/openapi.json", key=None)
        paths = spec.get("paths", {}) if isinstance(spec, dict) else {}
        check("/openapi.json 含 POST /games/{game_id}/rallies",
              code == 200 and "/games/{game_id}/rallies" in paths
              and "post" in paths.get("/games/{game_id}/rallies", {}), f"HTTP {code}")
        code, _ = http_request(base, "POST", "/games", TEAMS, key=None)
        check("无 Key 开局 -> 401", code == 401, f"HTTP {code}")

        # ---- 1. 旧卷迁移：G1 首次成功报球 ----
        g1_winners = [1, 2] * 5
        code, sb = http_request(base, "GET", f"/games/{g1}/scoreboard", key=None)
        check("旧局记分屏（整局回放）entry_seq=10 / 5:5",
              code == 200 and sb["entry_seq"] == 10 and sb["score"] == {"1": 5, "2": 5},
              f"HTTP {code} score={field_of(sb, 'score')}")

        code, board = post_rally(base, g1, 1)  # 第 11 球（升级后首次成功报球）
        g1_winners.append(1)
        check("旧局首次报球成功（迁移整局重放），回包=整局预言",
              code == 200 and board == expected_board(g1_winners, g1),
              f"HTTP {code} entry_seq={field_of(board, 'entry_seq')}")

        conn = db_connect(db_path)
        try:
            cp = conn.execute("SELECT anchor_seq, state_json FROM game_checkpoints WHERE game_id=?",
                              (g1,)).fetchone()
            _, snap7 = replay_with_snapshot(
                CONFIG, [(i + 1, w) for i, w in enumerate([1, 2] * 5)], 7)
            check("迁移后写入续算快照 anchor_seq=7 且内容=第7球局面",
                  cp is not None and int(cp["anchor_seq"]) == 7
                  and json.loads(cp["state_json"]) == state_to_dict(snap7),
                  f"anchor={cp['anchor_seq'] if cp else None}")
        finally:
            conn.close()

        # ---- 2. 稳态连续报球，逐球核对 ----
        for w in (2, 1, 2, 1):  # 球 12..15
            code, board = post_rally(base, g1, w)
            g1_winners.append(w)
            ok = code == 200 and board == expected_board(g1_winners, g1)
            check(f"稳态报球球{len(g1_winners)} winner={w} 回包=增量+窗口预言", ok,
                  f"HTTP {code} seq={field_of(board, 'entry_seq')}")

        conn = db_connect(db_path)
        try:
            row = conn.execute(
                "SELECT anchor_seq FROM game_checkpoints WHERE game_id=?", (g1,)
            ).fetchone()
            anchor = int(row["anchor_seq"])
            check("15 球后续算锚点=11（每球一次 UPSERT，锚点随头推进）",
                  anchor == 11, f"anchor={anchor}")
        finally:
            conn.close()

        # ---- 3. 裁判改分：球1 由 1 改为 2 ----
        corrected_g1 = [2 if i == 0 else w for i, w in enumerate(g1_winners)]
        code, corr = http_request(base, "PATCH", f"/games/{g1}/rallies/1",
                                  {"new_winner": 2}, UMPIRE_KEY)
        cb = corr.get("scoreboard") if isinstance(corr, dict) else None
        check("裁判更正球1 被接受", code == 200 and corr.get("accepted") is True,
              f"HTTP {code} accepted={field_of(corr, 'accepted')}")
        check("更正回包局面=更正后整局预言（比分/站位/发球权）",
              cb == expected_board(corrected_g1, g1),
              f"score={cb.get('score') if cb else None} "
              f"server={cb.get('next_server') if cb else None}")

        conn = db_connect(db_path)
        try:
            cp = conn.execute("SELECT anchor_seq, state_json FROM game_checkpoints WHERE game_id=?",
                              (g1,)).fetchone()
            _, snap11 = replay_with_snapshot(
                CONFIG, [(i + 1, w) for i, w in enumerate(corrected_g1)], 11)
            check("改分事务内重建续算快照（anchor=11，内容为更正后局面）",
                  cp is not None and int(cp["anchor_seq"]) == 11
                  and json.loads(cp["state_json"]) == state_to_dict(snap11), "")
        finally:
            conn.close()

        # 改分后下一球（球16，2 队赢）必须按改过的局面续算
        code, board = post_rally(base, g1, 2)
        corrected_g1.append(2)
        check("改分后下一球按改过的比分/站位/发球权计（球16）",
              code == 200 and board == expected_board(corrected_g1, g1),
              f"HTTP {code} score={board.get('score')} server={board.get('next_server')}")

        # ---- 4. 越界更正退回：新局 G3 打到 21:20，更正球40 触发球41 越界 ----
        code, g3 = http_request(base, "POST", "/games", TEAMS, UMPIRE_KEY)
        g3id = g3["game_id"]
        for _ in range(19):
            post_rally(base, g3id, 1)
            post_rally(base, g3id, 2)
        for w in (2, 1, 1):
            post_rally(base, g3id, w)

        conn = db_connect(db_path)
        cp_before = conn.execute(
            "SELECT anchor_seq, state_json FROM game_checkpoints WHERE game_id=?",
            (g3id,),
        ).fetchone()
        before_anchor, before_json = int(cp_before["anchor_seq"]), cp_before["state_json"]
        conn.close()

        code, rej = http_request(base, "PATCH", f"/games/{g3id}/rallies/40",
                                 {"new_winner": 2}, UMPIRE_KEY)
        check("越界更正被退回且指出首个越界球=41",
              code == 200 and rej.get("accepted") is False
              and rej.get("first_extraneous_seq") == 41,
              f"HTTP {code} first={field_of(rej, 'first_extraneous_seq')}")

        conn = db_connect(db_path)
        cp_after = conn.execute(
            "SELECT anchor_seq, state_json FROM game_checkpoints WHERE game_id=?",
            (g3id,),
        ).fetchone()
        conn.close()
        after_anchor = int(cp_after["anchor_seq"]) if cp_after else None
        check("更正退回：续算快照锚点与 JSON 均保持原局面（0 次快照写入）",
              cp_after is not None and after_anchor == before_anchor
              and cp_after["state_json"] == before_json,
              f"anchor {before_anchor} -> {after_anchor}")

        code, board = post_rally(base, g3id, 2)  # 球42
        g3_oracle = [1, 2] * 19 + [2, 1, 1, 2]
        check("退回后下一球仍按原局面续算（21:20 + 2 -> 21:21，球42）",
              code == 200 and board == expected_board(g3_oracle, g3id),
              f"HTTP {code} score={field_of(board, 'score')}")

        # ---- 5. 旧的已结束局 G2：409，且补快照 ----
        code, body = post_rally(base, g2, 2)
        check("升级前已结束旧局拒收新球 -> 409", code == 409,
              f"HTTP {code} detail={field_of(body, 'detail')}")
        conn = db_connect(db_path)
        cp_g2 = conn.execute(
            "SELECT anchor_seq FROM game_checkpoints WHERE game_id=?", (g2,)
        ).fetchone()
        conn.close()
        check("已结束旧局首次 409 时补齐续算快照 anchor=17",
              cp_g2 is not None and int(cp_g2["anchor_seq"]) == 17,
              f"anchor={cp_g2['anchor_seq'] if cp_g2 else None}")
        code, _ = post_rally(base, g2, 2)
        check("已结束旧局再次报球仍 409（快照路径）", code == 409, f"HTTP {code}")

        # ---- 6. 提交失败：触发器让快照 UPDATE 报错 ----
        code, g4 = http_request(base, "POST", "/games", TEAMS, UMPIRE_KEY)
        g4id = g4["game_id"]
        for w in (1, 2, 1, 2, 1):  # 5 球
            c, _ = post_rally(base, g4id, w)
            assert c == 200
        conn = db_connect(db_path)
        conn.execute("DROP TRIGGER IF EXISTS gsb_inject_cp_fail")
        conn.execute(
            "CREATE TRIGGER gsb_inject_cp_fail BEFORE UPDATE ON game_checkpoints "
            "BEGIN SELECT RAISE(ABORT, 'injected checkpoint write failure'); END"
        )
        conn.commit()
        conn.close()

        code, body = post_rally(base, g4id, 2)  # 球6，预期失败
        check("续算写入失败时该次报球返回 500", code == 500, f"HTTP {code}")

        conn = db_connect(db_path)
        n_rallies = conn.execute(
            "SELECT COUNT(*) c FROM rallies WHERE game_id=?", (g4id,)
        ).fetchone()["c"]
        cp4 = conn.execute(
            "SELECT anchor_seq FROM game_checkpoints WHERE game_id=?", (g4id,)
        ).fetchone()
        conn.execute("DROP TRIGGER gsb_inject_cp_fail")
        conn.commit()
        conn.close()
        check("失败后事务回滚：rallies 仍为 5 条、快照锚点仍为 1（上次成功局面）",
              n_rallies == 5 and cp4 is not None and int(cp4["anchor_seq"]) == 1,
              f"rallies={n_rallies} anchor={cp4['anchor_seq'] if cp4 else None}")

        code, board = post_rally(base, g4id, 2)  # 重发球6
        check("故障撤销后下一次报球成功，从上次成功局面继续（球6）",
              code == 200 and board == expected_board([1, 2, 1, 2, 1, 2], g4id),
              f"HTTP {code} seq={field_of(board, 'entry_seq')}")
        conn = db_connect(db_path)
        seqs = [r["seq"] for r in conn.execute(
            "SELECT seq FROM rallies WHERE game_id=? ORDER BY seq", (g4id,)).fetchall()]
        cp4b = conn.execute(
            "SELECT anchor_seq FROM game_checkpoints WHERE game_id=?", (g4id,)
        ).fetchone()
        conn.close()
        check("重试后 seq 连续 1..6 无重复、快照锚点=2",
              seqs == [1, 2, 3, 4, 5, 6] and int(cp4b["anchor_seq"]) == 2,
              f"seqs={seqs} anchor={cp4b['anchor_seq']}")

        # ---- 7. 重启进程（同一 SQLite 卷文件）----
        print("\n--- 重启 uvicorn 进程（SIGTERM 后用同一 DB 文件再起）---")
        stop_server(proc, log_f)
        proc, log_f = start_server(workdir, db_path, args.port, "server-2.log")
        if not wait_health(base, proc):
            print("重启后服务启动失败，见", workdir / "server-2.log")
            print((workdir / "server-2.log").read_text(errors="replace")[-4000:])
            return 2
        print("重启完成\n")

        code, board = post_rally(base, g1, 1)  # 球17
        restart_winners = corrected_g1 + [1]
        check("重启后首次报球成功且局面连续（球17，按更正后记录）",
              code == 200 and board == expected_board(restart_winners, g1),
              f"HTTP {code} seq={field_of(board, 'entry_seq')}")
        conn = db_connect(db_path)
        anchor17 = int(conn.execute(
            "SELECT anchor_seq FROM game_checkpoints WHERE game_id=?", (g1,)
        ).fetchone()["anchor_seq"])
        conn.close()
        check("重启后快照锚点推进到 13（17-4），读上限仍为末尾 4 球窗口", anchor17 == 13,
              f"anchor={anchor17}")
        code, sb = http_request(base, "GET", f"/games/{g1}/scoreboard", key=None)
        check("重启后记分屏与报球局面一致（entry_seq=17）",
              code == 200 and sb == expected_board(restart_winners, g1), f"HTTP {code}")

        # 故障证据：服务日志中应能看到注入错误
        log1 = (workdir / "server-1.log").read_text(errors="replace")
        check("服务日志留有注入失败的异常痕迹", "injected checkpoint write failure" in log1,
              "见 server-1.log")

    finally:
        stop_server(proc, log_f)

    passed = sum(1 for _, ok, _ in results if ok)
    failed = [r for r in results if not r[1]]
    print("\n" + "=" * 68)
    print(f"实测汇总: {passed}/{len(results)} 项通过；工作目录 {workdir}")
    if failed:
        print("失败项:")
        for name, _, detail in failed:
            print(f"  - {name} ({detail})")
        return 1
    print("全部实测通过。")
    print(f"服务日志: {workdir}/server-1.log, {workdir}/server-2.log")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
