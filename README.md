# arimo-integration

센서 신호를 받아 낙상, 재실, 호흡을 판정하고 회사 서버로 보낸다. 이것 하나만 켜면 된다.

## 실행

1. `arimo.conf` 의 방 이름과 서버 칸을 고친다. 서버를 비워 두면 보내지 않고 `results/dryrun.jsonl` 에 적기만 한다.
2. 설치한다. 센서용 와이파이와 프로그램이 켜지고, 재부팅해도 다시 켜진다. 설정을 고친 뒤에도 이것을 다시 실행한다.

   ```
   sudo ./install.sh
   ```

3. 빈방을 잰다. 설치할 때 한 번만 하고, 센서를 옮기면 다시 한다. 약 5분 걸리고 그동안 방을 비운다.

   ```
   sudo systemctl stop arimo-judge
   sudo ./run.sh empty
   sudo systemctl start arimo-judge
   ```

빈방을 재지 않으면 재실이 `모름` 이고, 사람이 없을 때도 호흡이 잘못 나올 수 있다. 낙상은 재지 않아도 나온다.

## 파일

| 파일          | 맡은 일                                              |
| ------------- | ---------------------------------------------------- |
| `receive.py`  | 입력. 센서 패킷 받기                                 |
| `bin/judge-*` | 판정 전부. `aarch64` 는 Pi 와 RK3588, `x86_64` 는 PC |
| `output.py`   | 출력. 결과를 모아 회사 서버로 보내기                 |
| `main.py`     | 셋을 잇기                                            |
| `screen.*`    | 결과를 보는 화면. 없어도 나머지는 그대로 돈다        |
| `main_path.py` | 입력. RX 가 보낸 전파의 CSI 를 이 기기에서 재기(메인 경로) |
| `arimo.conf`  | 설정 전부                                            |
| `install.sh`  | 설치. 센서용 와이파이를 띄우고 재부팅해도 켜지게 하기 |
| `run.sh`      | 켜기                                                 |

파이썬은 기본 설치만 있으면 된다.

## 브라우저 화면

켜고 그 기기에서 `http://127.0.0.1:8088` 을 연다. 재실, 움직임, 호흡, 낙상 시각이 나온다.

- 다른 기기에서 보려면 `arimo.conf` 의 `SCREEN` 을 `0.0.0.0:8088` 로 바꾸고 `http://<기기 IP>:8088` 을 연다. 로그인이 없어서 같은 네트워크의 누구나 볼 수 있다.
- 빼려면 `SCREEN` 을 비우고 `screen.py`, `screen.html` 을 지운다.

## 터미널

- `방1 낙상 판정 시작`, `방1 재실 판정 시작`: 판정이 돌기 시작했다.
- `22:02:50 방1 호흡 17.7/분 재실=예 움직임=아니오 링크 2`: 5초마다 나온다. 재실은 켜고 약 2분 뒤부터 나온다.
- `들어오는 링크: r1n1 98/s`: 1분마다 나온다. `arimo.conf` 의 `ROOMS` 에 적은 링크가 여기 있어야 한다. `없음` 이면 센서 신호가 안 들어온다.

## 결과 모양

회사 문서 "기기 인터페이스 - 긴급 · 무호흡 · 수집"(2026-12-02)의 모양 그대로 보낸다. 서버를 비워 두면 같은 내용이 `results/dryrun.jsonl` 에 한 줄씩 `{"at", "method", "path", "body"}` 로 남는다. 아래는 녹화를 넣어 실제로 나온 값이다.

**낙상** `POST /device/checks`: 경보가 나면 바로 보낸다. 그 뒤 앱이 답할 때까지 2초마다 `GET /device/checks/{checkId}` 로 본다.

```json
{
  "kind": "fall",
  "room": "거실",
  "detectedAt": "2026-12-16T01:44:12+09:00",
  "externalId": "DRYRUN-r1-1797353052359"
}
```

**하루 기록** `POST /device/daily-routine`: 5분마다 그날 0시부터 전체를 보낸다.

```json
{
  "date": "2026-12-16",
  "updatedAt": "2026-12-16T01:45:05+09:00",
  "now": {
    "room": "거실",
    "state": "rest",
    "lastMotionAt": "2026-12-16T01:44:20+09:00"
  },
  "timeline": [
    { "from": "01:40", "to": "01:41", "room": "거실", "state": "moving" },
    { "from": "01:41", "to": null, "room": "거실", "state": "rest" }
  ],
  "devices": [
    { "unit": "main", "room": null, "ok": true },
    { "unit": "transmitter", "room": "거실", "ok": true }
  ],
  "breathing": { "apnea": [], "rate": [{ "at": "01:40", "perMinute": 12.7 }] }
}
```

- `state`: `moving` 움직임, `rest` 가만히 있음, `away` 없음. 아직 모를 때도 `now` 는 `away` 다.
- `to` 가 `null` 이면 지금도 이어지는 중이다.
- `rate` 는 10분 평균 호흡수다.
- `apnea` 는 무호흡 판정이 20초 이상 이어진 구간이고 `{"at": "12:02", "seconds": 35, "room": "거실"}` 모양이다.

**헬스체크** `POST /device/health`: 1분마다 보낸다.

```json
{
  "at": "2026-12-16T01:45:05+09:00",
  "uptimeSec": 300,
  "detector": { "running": true, "lastFrameAt": "2026-12-16T01:45:04+09:00" },
  "transmitters": [{ "unit": "T1", "ok": true, "rssi": -29 }]
}
```

## 알아 둘 것

- 음성으로 묻고 답을 받는 기능은 여기 없다. 앱에서 답하지 않으면 3분 뒤 서버가 긴급으로 처리한다.
- 센서가 똑같은 값만 보내면 멈춘 것으로 보고 그 신호를 호흡과 재실에 쓰지 않는다.
