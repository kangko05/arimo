#!/bin/bash
# 메인 모듈에 한 번에 설치한다. 센서용 와이파이와 판정 프로그램을 띄우고, 재부팅해도 다시 켜지게 한다.
# 이 폴더를 계속 둘 자리(예: ~/arimo)에 놓고 실행한다. 다시 실행해도 된다.
#
# 설치        sudo ./install.sh
# 설정        arimo.conf 를 고치고 다시 실행한다
# 상태        systemctl status arimo-ap arimo-judge
# 로그        sudo journalctl -fu arimo-judge
# 지우기      sudo systemctl disable --now arimo-judge arimo-ap-dhcp arimo-ap
set -euo pipefail
PATH=$PATH:/usr/sbin:/sbin

SSID=arimo-hub      # RX 펌웨어에 들어 있는 이름
IP=192.168.4.1      # RX 가 UDP 를 보내는 주소
CONF=/etc/arimo/hostapd.conf
UNITS=/etc/systemd/system
HERE=$(dirname "$(readlink -f "$0")")
. "$HERE/arimo.conf"
CH=$WIFI_CHANNEL
IFACE=$WIFI_IFACE

die() { echo "설치 멈춤: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "sudo 로 실행한다"
[[ $CH =~ ^[0-9]+$ ]] || die "arimo.conf 의 WIFI_CHANNEL 은 숫자로 적는다"
case $HERE/ in /tmp/*|/run/*) die "$HERE 는 재부팅하면 지워진다. 폴더를 다른 곳(예: ~/arimo)으로 옮긴다";; esac
[[ $HERE != *[[:space:]%]* ]] || die "폴더 경로에 빈칸이나 % 가 있으면 안 된다: $HERE"
[ -e "/sys/class/net/$IFACE" ] || die "와이파이 $IFACE 가 없다. arimo.conf 의 WIFI_IFACE 를 고친다"
[ -f "$HERE/bin/judge-$(uname -m)" ] || die "이 기기($(uname -m))용 판정 실행파일이 없다"
for f in main.py main_path.py receive.py output.py run.sh; do [ -f "$HERE/$f" ] || die "$f 가 없다"; done

echo "[1/4] 필요한 패키지"
need=()
command -v hostapd >/dev/null || need+=(hostapd)
command -v dnsmasq >/dev/null || need+=(dnsmasq-base)
command -v iw >/dev/null || need+=(iw)
command -v python3 >/dev/null || need+=(python3)
if [ ${#need[@]} -gt 0 ]; then
    { apt-get update -q || true; } && apt-get install -y -q "${need[@]}" || die "패키지를 못 받음(인터넷 필요): ${need[*]}"
fi
# 보드 이미지에는 이 패키지가 깔려 있어도 파일이 빠져 있다. 그래서 다시 깐다
REGDB=/lib/firmware/regulatory.db
if [ -e /etc/debian_version ] && { [ ! -e $REGDB-upstream ] || [ ! -L $REGDB ]; }; then
    { apt-get update -q || true; } && apt-get install -y -q --reinstall wireless-regdb || die "wireless-regdb 를 못 받음(인터넷 필요)"
fi
# 데비안 서명본은 이 커널이 거절해서 한국 채널이 안 열린다
if [ -e $REGDB-upstream ]; then
    update-alternatives --force --set regulatory.db $REGDB-upstream >/dev/null
fi

echo "[2/4] 와이파이 $SSID, 채널 $CH"
PASS=$WIFI_PASSWORD
[ -n "$PASS" ] || PASS=$(sed -n 's/^wpa_passphrase=//p' "$CONF" 2>/dev/null || true)
if [ -z "$PASS" ]; then
    [ ! -t 0 ] || printf '%s 비밀번호(RX 펌웨어에 넣은 것): ' "$SSID"
    IFS= read -rs PASS || true
    echo
fi
[ ${#PASS} -ge 8 ] && [ ${#PASS} -le 63 ] || die "비밀번호는 8~63자여야 한다"

install -d -m 700 /etc/arimo
( umask 077; cat > "$CONF" <<E
interface=$IFACE
driver=nl80211
ssid=$SSID
country_code=KR
ieee80211d=1
hw_mode=a
channel=$CH
ieee80211n=1
wmm_enabled=1
auth_algs=1
wpa=2
wpa_key_mgmt=WPA-PSK
rsn_pairwise=CCMP
wpa_passphrase=$PASS
E
)

if [ -d /etc/NetworkManager ]; then
    install -d /etc/NetworkManager/conf.d
    printf '[keyfile]\nunmanaged-devices+=interface-name:%s\n' "$IFACE" > /etc/NetworkManager/conf.d/arimo-ap.conf
    nmcli general reload conf >/dev/null 2>&1 || true
    nmcli dev set "$IFACE" managed no >/dev/null 2>&1 || true
fi

cat > $UNITS/arimo-ap.service <<E
[Unit]
Description=Arimo sensor Wi-Fi
After=NetworkManager.service
StartLimitIntervalSec=0

[Service]
ExecStartPre=-$(command -v iw) reg reload
ExecStartPre=-$(command -v iw) reg set KR
ExecStartPre=$(command -v sleep) 2
ExecStart=$(command -v hostapd) $CONF
ExecStartPost=$(command -v sleep) 3
ExecStartPost=$(command -v ip) addr replace $IP/24 dev $IFACE
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
E

cat > $UNITS/arimo-ap-dhcp.service <<E
[Unit]
Description=Arimo sensor Wi-Fi addresses
After=arimo-ap.service
PartOf=arimo-ap.service
StartLimitIntervalSec=0

[Service]
ExecStart=$(command -v dnsmasq) -k --conf-file=/dev/null --port=0 --interface=$IFACE --bind-interfaces --dhcp-range=192.168.4.10,192.168.4.100,12h --dhcp-leasefile=/run/arimo-ap.leases
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
E

echo "[3/4] 판정 프로그램 $HERE"
chmod +x "$HERE/run.sh" "$HERE"/bin/judge-*
cat > $UNITS/arimo-judge.service <<E
[Unit]
Description=Arimo fall, presence and breathing
After=arimo-ap.service
StartLimitIntervalSec=0

[Service]
WorkingDirectory=$HERE
ExecStart=$HERE/run.sh
Restart=always
RestartSec=5
RestartPreventExitStatus=2

[Install]
WantedBy=multi-user.target
E

systemctl stop arimo-judge arimo-ap-dhcp arimo-ap 2>/dev/null || true
systemctl reset-failed arimo-judge arimo-ap-dhcp arimo-ap 2>/dev/null || true
systemctl daemon-reload
systemctl enable -q arimo-ap arimo-ap-dhcp arimo-judge
systemctl start arimo-ap arimo-ap-dhcp arimo-judge || true

echo "[4/4] 확인(최대 60초)"
now=
for _ in $(seq 20); do
    sleep 3
    now=$(iw dev "$IFACE" info 2>/dev/null | sed -nE 's/.*channel ([0-9]+) .*/\1/p')
    rx=$(iw dev "$IFACE" station dump 2>/dev/null | grep -c '^Station' || true)
    [ "$now" = "$CH" ] && [ "$rx" -gt 0 ] && break
done

bad=0
for unit in arimo-ap arimo-ap-dhcp arimo-judge; do
    if systemctl is-active -q $unit; then echo "  $unit 켜짐"; else echo "  $unit 꺼짐: sudo journalctl -u $unit -n 30"; bad=1; fi
done
if [ "$now" = "$CH" ]; then echo "  와이파이 채널 $CH"; else echo "  와이파이가 채널 $CH 로 안 떴다(지금: ${now:-없음})"; bad=1; fi
if [ "${rx:-0}" -gt 0 ]; then echo "  붙은 센서 $rx 대"; else echo "  붙은 센서 없음. RX 전원과 비밀번호를 본다"; fi

[ $bad = 0 ] || exit 1
cat <<E

설치 끝. 남은 일은 빈방 재기다(약 5분, 방을 비운다. 센서를 옮기면 다시 한다).
  sudo systemctl stop arimo-judge; sudo $HERE/run.sh empty; sudo systemctl start arimo-judge
설정을 바꾸려면 $HERE/arimo.conf 를 고치고 install.sh 를 다시 실행한다.
E
