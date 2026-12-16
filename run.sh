#!/bin/sh
# 켜기       sudo ./run.sh
# 빈방 재기  sudo ./run.sh empty    (설치할 때 한 번, 약 5분. 켜져 있으면 먼저 끈다)
cd "$(dirname "$0")" || exit 1

# ── 설치할 때 여기만 고친다. 방이 더 있으면 set 줄을 더한다 ──
set -- "$@" --link 1=r1n1 --room-name 1=거실
SERVER=        # 예: https://example.com  비우면 보내지 않고 results/dryrun.jsonl 에 적는다
DEVICE_ID=
KEY_FILE=
SCREEN=8088    # 결과 화면 http://127.0.0.1:8088  다른 기기에서도 보려면 0.0.0.0:8088(로그인 없음), 비우면 끔
# ────────────────────────────────────────────────

[ "$1" = empty ] && { shift; set -- --empty "$@"; }
[ -n "$SERVER" ] && set -- "$@" --server "$SERVER" --device-id "$DEVICE_ID" --key-file "$KEY_FILE"
[ -n "$SCREEN" ] && set -- "$@" --screen "$SCREEN"
exec python3 -u main.py "$@"
