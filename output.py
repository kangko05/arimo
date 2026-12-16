from __future__ import annotations

import collections
import dataclasses
import datetime
import hashlib
import hmac
import http.client
import json
import os
import queue
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping

KST = datetime.timezone(datetime.timedelta(hours=9))
CHECKS, DAILY, HEALTH = "/device/checks", "/device/daily-routine", "/device/health"


@dataclass(frozen=True)
class FallEvent:
    id: int  # 시작 시각(ms)
    start: float  # unix s
    open: bool
    answer: str | None = (
        None  # checking / ok / not_ok / no_response, 아직 답이 없으면 None
    )
    escalation: str | None = None


@dataclass(frozen=True)
class RoomView:
    """한 방의 연결 상태와 낙상 사건. None 은 모른다는 뜻이다."""

    online: bool | None
    rssi: int | None
    running: bool  # 낙상 판정이 돌고 있음
    events: tuple[FallEvent, ...] = ()


@dataclass(frozen=True)
class Tick:
    """한 방의 5초마다의 판정."""

    room: int
    time: float
    label: str
    rpm: float | None
    presence: bool | None
    moving: bool | None
    links: int = 0  # 호흡 판정에 쓴 링크 수


def iso(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, KST).isoformat(timespec="seconds")


def sign(key: bytes, stamp: str, method: str, path: str, body: bytes) -> str:
    text = "\n".join((stamp, method, path, hashlib.sha256(body).hexdigest()))

    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).hexdigest()


def write_json(path: Path, value) -> None:
    tmp = path.with_name(path.name + ".tmp")

    with open(tmp, "w", encoding="utf-8") as out:
        json.dump(value, out, ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())

    os.replace(tmp, path)


@dataclass(frozen=True)
class Reply:
    status: int | None
    data: dict = field(default_factory=dict)
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300

    @property
    def refused(self) -> bool:
        """같은 본문을 다시 보내도 소용없다. 401 은 시계나 키가 맞으면 풀리므로 여기 두지 않는다."""
        return self.status in (400, 403, 404)

    def __str__(self) -> str:
        return " ".join(str(x) for x in (self.status, self.detail) if x)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


class Uplink:
    """base_url 이 없으면(dry) 보내지 않고 dry_path 에 한 줄씩 적는다."""

    def __init__(
        self,
        base_url: str | None,
        serial: str,
        key: bytes,
        dry_path: Path,
        clock=time.time,
        timeout: float = 5.0,
    ):
        self.base_url = base_url.rstrip("/") if base_url else None
        self.serial, self.key, self.dry_path = serial, key, Path(dry_path)
        self.clock, self.timeout = clock, timeout
        self.used: collections.deque[str] = collections.deque(maxlen=64)

    @property
    def dry(self) -> bool:
        return self.base_url is None

    def send(self, method: str, path: str, body: dict | None = None) -> Reply:
        raw = (
            b""
            if body is None
            else json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
        )

        if self.dry:
            with open(self.dry_path, "a", encoding="utf-8") as out:
                out.write(
                    json.dumps(
                        {
                            "at": iso(self.clock()),
                            "method": method,
                            "path": path,
                            "body": body,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            return Reply(200)

        stamp, signature = self._sign(method, path, raw)

        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "X-Device-Serial": self.serial,
            "X-Device-Time": stamp,
            "X-Device-Signature": signature,
        }

        request = urllib.request.Request(
            self.base_url + path,
            data=raw if body is not None else None,
            headers=headers,
            method=method,
        )

        try:
            with OPENER.open(request, timeout=self.timeout) as answer:
                return Reply(answer.status, _parse(answer.read()))
        except urllib.error.HTTPError as error:
            with error:
                data = _parse(error.read())

            return Reply(error.code, data, str(data.get("code") or ""))

        except (OSError, ValueError, http.client.HTTPException) as error:
            return Reply(None, detail=f"{type(error).__name__}: {error}")

    def _sign(self, method: str, path: str, raw: bytes) -> tuple[str, str]:
        """서버는 같은 서명을 한 번만 받는다. 같은 초에 같은 요청이 또 나가면 시각을 1초씩 민다(5분까지 허용된다)."""
        second = int(self.clock())

        while (
            signature := sign(self.key, str(second), method, path, raw)
        ) in self.used:
            second += 1

        self.used.append(signature)

        return str(second), signature


def _parse(raw: bytes) -> dict:
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


#  하루 기록 ------------------------------

MOVING, REST, ABSENT = range(3)
RATE_SLOT_MIN = 10  # 호흡수는 10분 평균 하나씩
FRESH_MIN = 2  # 마지막 기록이 이 안이면 지금도 그 상태로 본다


def local(t: float) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(t, KST)


def date_of(t: float) -> str:
    return local(t).date().isoformat()


def minute_of(t: float) -> int:
    at = local(t)
    return at.hour * 60 + at.minute


def hhmm(minute: int) -> str:
    minute = min(minute, 1439)
    return f"{minute // 60:02d}:{minute % 60:02d}"


@dataclass
class Day:
    date: str

    minutes: dict[str, dict[str, list[int]]] = field(
        default_factory=dict
    )  # 분 -> 방 -> [움직임, 정지, 부재] 판정 수

    rates: dict[str, list[float]] = field(
        default_factory=dict
    )  # 10분 칸 -> [호흡수 합, 개수]

    apneas: dict[str, dict] = field(
        default_factory=dict
    )  # 방-시작시각 -> {at, seconds, room}

    last_motion: float | None = None

    def add(self, tick: Tick) -> None:
        minute = minute_of(tick.time)

        if tick.moving and tick.presence is not False:
            kind, self.last_motion = MOVING, tick.time
        elif tick.presence is not None:
            kind = REST if tick.presence else ABSENT
        else:
            kind = None

        if kind is not None:
            self.minutes.setdefault(str(minute), {}).setdefault(
                str(tick.room), [0, 0, 0]
            )[kind] += 1

        if tick.rpm is not None:
            slot = self.rates.setdefault(
                str(minute // RATE_SLOT_MIN * RATE_SLOT_MIN), [0.0, 0]
            )
            slot[0] += tick.rpm
            slot[1] += 1

    def add_apnea(self, room: int, first: float, seconds: int) -> None:
        self.apneas[f"{room}-{int(first)}"] = {
            "minute": minute_of(first),
            "seconds": seconds,
            "room": room,
        }

    def spans(self) -> list[tuple[int, int, int | None, str]]:
        """(시작 분, 끝 분, 방, 상태)를 시간순으로. 아무것도 모르던 분은 빈다."""
        out = []

        for minute in sorted(map(int, self.minutes)):
            where = _where(self.minutes[str(minute)])

            if out and out[-1][1] == minute and out[-1][2:] == where:
                out[-1] = (out[-1][0], minute + 1, *where)
            else:
                out.append((minute, minute + 1, *where))

        return out

    def body(self, now: float, name: Callable[[int], str], devices: list[dict]) -> dict:
        spans = self.spans()
        today = date_of(now) == self.date
        ongoing = bool(spans) and today and minute_of(now) - spans[-1][1] < FRESH_MIN
        timeline = [
            {
                "from": hhmm(a),
                "to": hhmm(b),
                "room": name(room) if room else None,
                "state": state,
            }
            for a, b, room, state in spans
        ]

        if ongoing:
            timeline[-1]["to"] = None

        here = (
            timeline[-1]
            if timeline and (ongoing or not today)
            else {"room": None, "state": "away"}
        )

        return {
            "date": self.date,
            "updatedAt": iso(now),
            "now": {
                "room": here["room"],
                "state": here["state"],
                "lastMotionAt": iso(self.last_motion) if self.last_motion else None,
            },
            "timeline": timeline,
            "devices": devices,
            "breathing": {
                "apnea": [
                    {
                        "at": hhmm(a["minute"]),
                        "seconds": a["seconds"],
                        "room": name(a["room"]),
                    }
                    for a in sorted(self.apneas.values(), key=lambda a: a["minute"])
                ],
                "rate": [
                    {"at": hhmm(int(slot)), "perMinute": round(total / count, 1)}
                    for slot, (total, count) in sorted(
                        self.rates.items(), key=lambda x: int(x[0])
                    )
                ],
            },
        }

    def as_json(self) -> dict:
        return asdict(self)


def _where(rooms: dict[str, list[int]]) -> tuple[int | None, str]:
    inside = [
        (moving, moving + rest, int(room))
        for room, (moving, rest, absent) in rooms.items()
        if moving + rest >= absent
    ]

    if not inside:
        return None, "away"

    moving, present, room = max(inside, key=lambda x: (x[0], x[1], -x[2]))

    return room, "moving" if moving * 2 >= present else "rest"


# 낙상 확인 ------------------------------


KEEP_S = 7 * 86400.0


@dataclass(frozen=True)
class Fall:
    """낙상 사건 하나와, 끝났다면 그 확인 결과."""

    event_id: int
    room: int
    start: float
    result: str | None = None  # ok / help / no_response
    by: str | None = None  # voice / motion


@dataclass(frozen=True)
class Check:
    fall: Fall
    check_id: str | None = None
    closed: str | None = None  # 끝난 상태(서버의 status) 또는 refused


class Checks:
    def __init__(
        self,
        path: Path,
        serial: str,
        room_name: Callable[[int], str],
        now: float,
        log=lambda text: print(text, flush=True),
    ):
        self.path, self.serial, self.room_name, self.log = (
            Path(path),
            serial,
            room_name,
            log,
        )
        self.since, self.items = now, {}
        self.trouble, self.unreachable = "", False
        self._load()

    def external_id(self, fall: Fall) -> str:
        return f"{self.serial}-r{fall.room}-{fall.event_id}"

    def note(self, falls: Iterable[Fall], now: float) -> None:
        before = dict(self.items)
        floor = max(self.since, now - KEEP_S)

        for fall in falls:
            key = self.external_id(fall)
            known = self.items.get(key)

            if known is None and fall.start >= floor:
                self.items[key] = Check(fall)
            elif (
                known is not None
                and known.fall.result is None
                and fall.result is not None
            ):
                self.items[key] = dataclasses.replace(known, fall=fall)

        self.items = {
            key: c
            for key, c in self.items.items()
            if not c.closed or c.fall.start >= floor
        }

        if self.items != before:
            self._save()

    def step(self, up: Uplink) -> None:
        self.unreachable = False

        for key, check in list(self.items.items()):
            if check.closed:
                continue
            if check.check_id is None:
                check = self._start(up, key, check)
            if check.check_id is not None and not check.closed:
                check = (
                    self._finish(up, key, check)
                    if check.fall.result
                    else self._look(up, key, check)
                )
            if self.unreachable:
                return

    def _start(self, up, key, check):
        fall = check.fall
        reply = self._send(
            up,
            key,
            "POST",
            CHECKS,
            {
                "kind": "fall",
                "room": self.room_name(fall.room),
                "detectedAt": iso(fall.start),
                "externalId": key,
            },
        )

        if reply is None:
            return self.items[key]

        check_id = "dry-run" if up.dry else reply.data.get("checkId")

        if not isinstance(check_id, str) or not check_id:
            self._say("확인 시작 응답에 checkId 가 없음")
            return check

        self.log(f"전송 방{fall.room} 낙상 확인 시작")

        return self._put(key, check, check_id=check_id)

    def _look(self, up, key, check):
        if up.dry:
            return check

        reply = self._send(up, key, "GET", f"{CHECKS}/{check.check_id}")
        status = reply.data.get("status") if reply else None

        if not isinstance(status, str) or status == "open":
            return self.items[key]

        self.log(
            f"방{check.fall.room} 낙상 확인이 서버에서 끝남: {status}({reply.data.get('answeredBy')})"
        )

        return self._put(key, check, closed=status)

    def _finish(self, up, key, check):
        fall = check.fall
        reply = self._send(
            up,
            key,
            "POST",
            f"{CHECKS}/{check.check_id}/result",
            {"result": fall.result, "by": fall.by},
        )

        if reply is None:
            return self.items[key]

        self.log(f"전송 방{fall.room} 낙상 확인 결과 {fall.result}")

        return self._put(
            key, check, closed=str(reply.data.get("status") or fall.result)
        )

    def _send(self, up, key, method, path, body=None):
        reply = up.send(method, path, body)

        if reply.ok:
            self.trouble = ""
            return reply

        if reply.refused:
            self.trouble = ""
            self.log(f"전송 거절 {path} ({reply}), 다시 보내지 않음")
            self._put(key, self.items[key], closed="refused")
        else:
            self.unreachable = reply.status is None
            self._say(f"전송 실패 {path} ({reply}), 다시 보냄")

        return None

    def _say(self, trouble):
        if trouble != self.trouble:
            self.log(trouble)

        self.trouble = trouble

    def _put(self, key, check, **changes):
        self.items[key] = dataclasses.replace(check, **changes)
        self._save()

        return self.items[key]

    def _save(self):
        write_json(
            self.path,
            {
                "since": self.since,
                "checks": {k: dataclasses.asdict(c) for k, c in self.items.items()},
            },
        )

    def _load(self):
        try:
            raw = json.loads(self.path.read_text("utf-8"))
            self.items = {
                k: Check(**{**c, "fall": Fall(**c["fall"])})
                for k, c in raw["checks"].items()
            }
            self.since = float(raw["since"])
        except FileNotFoundError:
            self._save()
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            self.items = {}
            self.path.replace(self.path.with_name(self.path.name + ".bad"))
            self.log(
                f"{self.path} 을 읽을 수 없어({type(error).__name__}) .bad 로 옮기고 지금부터 새로 센다"
            )
            self._save()


# 집계 ------------------------------

OFFLINE_AFTER_S = 10.0
CLOSE_DAY_AFTER_S = 30.0  # 자정 전 판정이 늦게 나올 수 있어 잠깐 기다렸다 전날을 닫는다

# 음성 확인용
MOVED_ESCALATION = "괜찮음"
NOT_MOVED_ESCALATIONS = ("보호자 연락(시연)", "보호자 확인(움직임 없음)")


def result_of(event: FallEvent) -> tuple[str, str] | None:
    if event.answer == "not_ok":
        return "help", "voice"

    if event.answer == "no_response":
        return "no_response", "voice"

    if event.answer == "ok" and event.escalation == MOVED_ESCALATION:
        return "ok", "voice"

    if event.answer == "ok" and event.escalation in NOT_MOVED_ESCALATIONS:
        return "no_response", "motion"

    return None


def falls(views: Mapping[int, RoomView]) -> list[Fall]:
    return [
        Fall(event.id, room, event.start, *(result_of(event) or (None, None)))
        for room, view in sorted(views.items())
        for event in view.events
    ]


@dataclass(frozen=True)
class Daily:
    date: str
    body: dict


@dataclass(frozen=True)
class Health:
    body: dict


class Collector:
    def __init__(
        self,
        started_at: float,
        state_path: Path,
        names: Mapping[int, str] | None = None,
        daily_s: float = 300.0,
        health_s: float = 60.0,
    ):
        self.started_at, self.state_path, self.names = (
            started_at,
            Path(state_path),
            dict(names or {}),
        )
        self.daily_s, self.health_s = daily_s, health_s
        self.next_daily, self.next_health = started_at + daily_s, started_at + health_s
        self.rooms: set[int] = set()
        self.links: dict[int, tuple[bool, float]] = {}  # 방 -> (연결됨, 그렇게 된 시각)
        self.closed = ""  # 이 날짜까지는 이미 마감했다
        self.days: dict[str, Day] = self._load()

    def name(self, room: int) -> str:
        return self.names.get(room, f"방{room}")

    def add_tick(self, tick: Tick) -> None:
        self.rooms.add(tick.room)
        day = self._day(date_of(tick.time))
        if day is not None:
            day.add(tick)

    def add_apnea(self, room: int, start: float, seconds: float) -> None:
        day = self._day(date_of(start))

        if day is not None:
            day.add_apnea(room, start, int(seconds))

    def poll(
        self, now: float, views: Mapping[int, RoomView], packets: Mapping[int, float]
    ) -> list[Daily | Health]:
        self.rooms.update(views, packets)
        self._update_links(now, views, packets)
        out = self._close_days(now)

        if now >= self.next_daily:
            day = self._day(date_of(now))
            if day is not None:
                out.append(
                    Daily(day.date, day.body(now, self.name, self._devices(day.date)))
                )
            self.save()
            self.next_daily = now + self.daily_s

        if now >= self.next_health:
            out.append(Health(self.health(now, views, packets)))
            self.next_health = now + self.health_s

        return out

    def save(self) -> None:
        try:
            write_json(self.state_path, [day.as_json() for day in self.days.values()])
        except OSError as error:  # 디스크가 차도 판정과 전송은 계속한다
            print(f"{self.state_path} 을 적지 못함: {error}", flush=True)

    def health(
        self, now: float, views: Mapping[int, RoomView], packets: Mapping[int, float]
    ) -> dict:
        answered = [v.running for v in views.values()]
        detector = {"running": bool(answered) and all(answered)}

        if packets:
            detector["lastFrameAt"] = iso(max(packets.values()))

        return {
            "at": iso(now),
            "uptimeSec": int(now - self.started_at),
            "detector": detector,
            "transmitters": [
                self._transmitter(room, views.get(room)) for room in sorted(self.rooms)
            ],
        }

    def _transmitter(self, room: int, view: RoomView | None) -> dict:
        ok = self.links[room][0]
        rssi = (
            {"rssi": view.rssi}
            if ok and view is not None and view.rssi is not None
            else {}
        )
        return {"unit": f"T{room}", "ok": ok, **rssi}

    def _day(self, date: str) -> Day | None:
        if date <= self.closed:
            return None

        if date not in self.days:
            last = max(
                (d.last_motion for d in self.days.values() if d.last_motion),
                default=None,
            )
            self.days[date] = Day(date, last_motion=last)

        return self.days[date]

    def _close_days(self, now: float) -> list[Daily]:
        done = [
            date
            for date in sorted(self.days)
            if date < date_of(now - CLOSE_DAY_AFTER_S)
        ]

        if not done:
            return []

        self._day(date_of(now))

        out = [
            Daily(date, self.days.pop(date).body(now, self.name, self._devices(date)))
            for date in done
        ]

        self.closed = done[-1]

        return out

    def _load(self) -> dict[str, Day]:
        try:
            return {
                raw["date"]: Day(**raw)
                for raw in json.loads(self.state_path.read_text("utf-8"))
            }
        except FileNotFoundError:
            return {}
        except (ValueError, KeyError, TypeError) as error:
            self.state_path.replace(
                self.state_path.with_name(self.state_path.name + ".bad")
            )
            print(
                f"{self.state_path} 을 읽을 수 없어({type(error).__name__}) .bad 로 옮기고 오늘 기록을 새로 시작한다",
                flush=True,
            )
            return {}

    # 연결 ------------------------------

    def _update_links(
        self, now: float, views: Mapping[int, RoomView], packets: Mapping[int, float]
    ) -> None:
        for room in self.rooms:
            view = views.get(room)
            ok = now - packets.get(room, -float("inf")) <= OFFLINE_AFTER_S and not (
                view is not None and view.online is False
            )

            if room not in self.links or self.links[room][0] != ok:
                self.links[room] = (ok, now)

    def _devices(self, date: str) -> list[dict]:
        out = [{"unit": "main", "room": None, "ok": True}]

        for room in sorted(self.links):
            ok, since = self.links[room]
            out.append(
                {"unit": "transmitter", "room": self.name(room), "ok": ok}
                if ok
                else {
                    "unit": "transmitter",
                    "room": self.name(room),
                    "ok": False,
                    "since": (
                        hhmm(minute_of(since)) if date_of(since) == date else "00:00"
                    ),
                    "reason": "연결 끊김",
                }
            )
        return out


# 전송 스레드 ------------------------------

STEP_S = 2.0  # 확인이 열려 있는 동안 서버 상태를 보는 간격
NEXT_HEALTH_S = (10.0, 600.0)


class Sender:
    def __init__(
        self,
        up: Uplink,
        checks: Checks,
        pending: Path,
        retry_s: float = 10.0,
        set_health_s: Callable[[float], None] = lambda seconds: None,
    ):
        self.up, self.checks, self.pending, self.retry_s, self.set_health_s = (
            up,
            checks,
            Path(pending),
            retry_s,
            set_health_s,
        )
        self.inbox: queue.Queue = queue.Queue()
        self.daily_after = 0.0
        self.pending.mkdir(parents=True, exist_ok=True)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True, name="uplink").start()

    def put(self, item: Daily | Health | list[Fall]) -> None:
        self.inbox.put(item)

    def _run(self) -> None:
        while True:
            try:
                self.round()
            except Exception as exc:
                print(f"전송 스레드 오류 {type(exc).__name__}: {exc}", flush=True)
                time.sleep(STEP_S)

    def round(self, wait: float = STEP_S) -> None:
        items = []

        try:
            items.append(self.inbox.get(timeout=wait))
            while True:
                items.append(self.inbox.get_nowait())
        except queue.Empty:
            pass

        health = None

        for item in items:
            if isinstance(item, Daily):
                write_json(self.pending / f"{item.date}.json", item.body)
            elif isinstance(item, Health):
                health = item
            else:
                self.checks.note(item, time.time())

        self.checks.step(self.up)

        if health is not None:
            self._send_health(health)
        if (
            any(isinstance(item, Daily) for item in items)
            or time.monotonic() >= self.daily_after
        ):
            self._send_daily()

    def _send_health(self, health: Health) -> None:
        reply = self.up.send("POST", HEALTH, health.body)
        print(
            f"전송 {HEALTH} {'완료' if reply.ok else f'실패({reply}), 버림'}",
            flush=True,
        )

        seconds = reply.data.get("nextInSec")

        if (
            reply.ok
            and isinstance(seconds, (int, float))
            and NEXT_HEALTH_S[0] <= seconds <= NEXT_HEALTH_S[1]
        ):
            self.set_health_s(float(seconds))

    def _send_daily(self) -> None:
        self.daily_after = time.monotonic() + self.retry_s

        for file in sorted(self.pending.glob("*.json")):
            try:
                body = json.loads(file.read_text("utf-8"))
            except ValueError:
                file.unlink()
                continue
            reply = self.up.send("POST", DAILY, body)

            if not reply.ok and not reply.refused:
                print(
                    f"전송 {DAILY} {file.stem} 실패({reply}), {self.retry_s:g}초 뒤 다시",
                    flush=True,
                )
                if reply.status is None:
                    return
                continue

            file.unlink()

            print(
                f"전송 {DAILY} {file.stem} {'완료' if reply.ok else f'거절({reply}), 버림'}",
                flush=True,
            )
