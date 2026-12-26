#!/bin/sh
# 켜기       sudo ./run.sh
# 빈방 재기  sudo ./run.sh empty    (설치할 때 한 번, 약 5분. 켜져 있으면 먼저 끈다)
# 설정은 arimo.conf 에 있다.

cd "$(dirname "$0")" || exit 1
. ./arimo.conf || exit 2

[ "$1" = empty ] && { shift; set -- --empty "$@"; }
while read -r number link name; do
    [ -n "$number" ] && set -- "$@" --link "$number=$link" --room-name "$number=$name"
done <<ROOMS_END
$ROOMS
ROOMS_END
[ -n "$SERVER" ] && set -- "$@" --server "$SERVER" --device-id "$DEVICE_ID" --key-file "$KEY_FILE"
[ -n "$SCREEN" ] && set -- "$@" --screen "$SCREEN"
[ -n "${RETRAIN_AT+x}" ] && set -- "$@" --retrain-at "$RETRAIN_AT"
exec python3 -u main.py "$@"
