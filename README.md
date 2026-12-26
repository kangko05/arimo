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
| `arimo.conf`  | 설정 전부                                            |
| `install.sh`  | 설치. 센서용 와이파이를 띄우고 재부팅해도 켜지게 하기 |
| `run.sh`      | 켜기                                                 |

## 브라우저 화면

켜고 그 기기에서 `http://127.0.0.1:8088` 을 연다. 재실, 움직임, 호흡, 낙상 시각이 나온다.

- 다른 기기에서 보려면 `arimo.conf` 의 `SCREEN` 을 `0.0.0.0:8088` 로 바꾸고 `http://<기기 IP>:8088` 을 연다. 로그인이 없어서 같은 네트워크의 누구나 볼 수 있다.
- 빼려면 `SCREEN` 을 비우고 `screen.py`, `screen.html` 을 지운다.

## 낙상 재학습

헛경보를 모아 낙상 판정을 다시 맞춘다.

1. Releases 의 `retrain-20261227` 에서 `retrain.pack` 을 받아 `results/retrain/` 에 둔다. 한 번만 하면 된다.
2. 헛경보가 나면 화면의 낙상 목록에서 `헛경보였음` 을 누르고 실제로 한 행동을 적는다.
3. 화면 위의 `재학습` 을 누른다. 1분쯤 걸리고, 끝나면 켜 둔 채로 새 판정으로 바뀐다.

날마다 `arimo.conf` 의 `RETRAIN_AT`(기본 02:00)에도 한 번 돈다. 헛경보 기록이 그대로면 돌지 않는다.

화면 없이 요청으로도 된다.

| 요청 | 하는 일 |
| --- | --- |
| `POST /api/answer` `{"room": 1, "event_id": 번호, "desc": "의자에 앉음"}` | 헛경보로 기록. 번호는 `GET /api/state` 의 `falls[].id`. 취소하려면 `"answer": "not_ok"` 를 더한다 |
| `POST /api/retrain` | 지금 재학습. 끝나면 `code` 가 0 통과, 3 불통과, 4 돌리지 못함 |
| `GET /api/retrain` | 헛경보로 기록한 수(`answered`), 답을 기다리는 경보 수(`waiting`), 마지막 재학습 시각과 `code`, `retrain.pack` 이 있는지(`has_pack`) |

## 결과

서버를 비워 두면 같은 내용이 `results/dryrun.jsonl` 에 한 줄씩 `{"at", "method", "path", "body"}` 로 남는다. 아래는 녹화를 넣어 실제로 나온 값이다.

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

- 센서가 똑같은 값만 보내면 멈춘 것으로 보고 그 신호를 호흡과 재실에 쓰지 않는다.
