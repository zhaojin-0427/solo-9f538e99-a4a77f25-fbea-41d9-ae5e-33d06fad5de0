#!/usr/bin/env bash
# 端到端实测：对运行中的服务用 curl 走完整裁判流程。
set -euo pipefail
BASE="${BASE:-http://127.0.0.1:8000}"
UMPIRE=(-H 'Content-Type: application/json' -H 'X-API-Key: umpire-key')
ASSIST=(-H 'Content-Type: application/json' -H 'X-API-Key: assistant-key')

say() { printf '\n=== %s ===\n' "$1"; }
post() { curl -s -X POST "$@"; }
patch() { curl -s -X PATCH "$@"; }

say "1. 权限：无 Key 开局应 401，助理不能更正应 403"
curl -s -o /dev/null -w 'no-key create -> %{http_code}\n' -X POST "$BASE/games" \
  -H 'Content-Type: application/json' \
  -d '{"team1":{"left":"甲左","right":"甲右"},"team2":{"left":"乙左","right":"乙右"},"first_server_team":1}'

say "2. 裁判开局"
GID=$(post "$BASE/games" "${UMPIRE[@]}" \
  -d '{"team1":{"left":"甲左","right":"甲右"},"team2":{"left":"乙左","right":"乙右"},"first_server_team":1}' \
  | jq '.game_id')
echo "game_id=$GID"
curl -s "$BASE/games/$GID/scoreboard" | jq '{entry_seq, score, next_server, ended}'

say "3. 球1 助理报 1 队（发球方）赢：应换位，1 分奇数左区，发球员甲右"
post "$BASE/games/$GID/rallies" "${ASSIST[@]}" -d '{"winner":1}' \
  | jq '{score, next_server, positions}'

say "4. 球2 助理报 2 队（接发方）赢：不换位，2 队 1 分左区乙左发球"
post "$BASE/games/$GID/rallies" "${ASSIST[@]}" -d '{"winner":2}' \
  | jq '{score, next_server, positions}'

say "5. 新开一局：球1 误记 2 赢，球2/3 均 2 赢 -> 2 队 3 分左区乙左"
GID_C=$(post "$BASE/games" "${UMPIRE[@]}" \
  -d '{"team1":{"left":"甲左","right":"甲右"},"team2":{"left":"乙左","right":"乙右"},"first_server_team":1}' \
  | jq '.game_id')
for w in 2 2 2; do post "$BASE/games/$GID_C/rallies" "${ASSIST[@]}" -d "{\"winner\":$w}" >/dev/null; done
echo '--- 更正前记分屏（0:3，左区乙左发球）---'
curl -s "$BASE/games/$GID_C/scoreboard" | jq '{score, next_server, positions}'

say "6. 裁判更正球1 2->1：重放后应 1:2，2 队偶数分右区、乙左发球，1 队已换位"
patch "$BASE/games/$GID_C/rallies/1" "${UMPIRE[@]}" -d '{"new_winner":1}' \
  | jq '{accepted, reject_reason, scoreboard: {score: .scoreboard.score, next_server: .scoreboard.next_server, positions: .scoreboard.positions}}'
echo '--- 逐球记录应为 [1,2,2] ---'
curl -s "$BASE/games/$GID_C/rallies" -H 'X-API-Key: umpire-key' | jq '[.[].winner]'
echo '--- 助理尝试更正应 403 ---'
curl -s -o /dev/null -w 'assistant patch -> %{http_code}\n' \
  -X PATCH "$BASE/games/$GID_C/rallies/2" "${ASSIST[@]}" -d '{"new_winner":1}'

say "7. 越界退回：新开一局打到 19:19 + (2赢,1赢,1赢)=21:20，再更正第39球"
GID2=$(post "$BASE/games" "${UMPIRE[@]}" \
  -d '{"team1":{"left":"甲左","right":"甲右"},"team2":{"left":"乙左","right":"乙右"},"first_server_team":1}' \
  | jq '.game_id')
for i in $(seq 1 19); do
  post "$BASE/games/$GID2/rallies" "${ASSIST[@]}" -d '{"winner":1}' >/dev/null
  post "$BASE/games/$GID2/rallies" "${ASSIST[@]}" -d '{"winner":2}' >/dev/null
done
for w in 2 1 1; do post "$BASE/games/$GID2/rallies" "${ASSIST[@]}" -d "{\"winner\":$w}" >/dev/null; done
echo '--- 更正前比分（应 21:20 未结束）---'
curl -s "$BASE/games/$GID2/scoreboard" | jq '{score, ended, entry_seq}'
echo '--- 更正第39球 2->1：应退回，首个越界球=41 ---'
patch "$BASE/games/$GID2/rallies/39" "${UMPIRE[@]}" -d '{"new_winner":1}' \
  | jq '{accepted, first_extraneous_seq, reject_reason, score: .scoreboard.score}'
echo '--- 退回后数据应未变 ---'
curl -s "$BASE/games/$GID2/scoreboard" | jq '{score, entry_seq}'
curl -s "$BASE/games/$GID2/corrections" -H 'X-API-Key: umpire-key' | jq '.[-1]'

say "8. 局末：新开一局 1 队连赢 21 球，显示胜方且新球 409"
GID3=$(post "$BASE/games" "${UMPIRE[@]}" \
  -d '{"team1":{"left":"甲左","right":"甲右"},"team2":{"left":"乙左","right":"乙右"},"first_server_team":1}' \
  | jq '.game_id')
for i in $(seq 1 21); do
  LAST=$(post "$BASE/games/$GID3/rallies" "${ASSIST[@]}" -d '{"winner":1}')
done
echo "$LAST" | jq '{score, ended, winner_team, end_reason, next_server}'
curl -s -o /dev/null -w 'rally after end -> %{http_code}\n' \
  -X POST "$BASE/games/$GID3/rallies" "${ASSIST[@]}" -d '{"winner":2}'

say "9. 30 分封顶：新开一局打到 29:29 后 2 队先到 30"
GID4=$(post "$BASE/games" "${UMPIRE[@]}" \
  -d '{"team1":{"left":"甲左","right":"甲右"},"team2":{"left":"乙左","right":"乙右"},"first_server_team":1}' \
  | jq '.game_id')
for i in $(seq 1 29); do
  post "$BASE/games/$GID4/rallies" "${ASSIST[@]}" -d '{"winner":1}' >/dev/null
  post "$BASE/games/$GID4/rallies" "${ASSIST[@]}" -d '{"winner":2}' >/dev/null
done
post "$BASE/games/$GID4/rallies" "${ASSIST[@]}" -d '{"winner":2}' \
  | jq '{score, ended, winner_team, end_reason}'
echo
echo 'ALL E2E STEPS DONE'
