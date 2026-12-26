from __future__ import annotations

import argparse
import datetime
import json
import platform
import queue
import signal
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Iterable, Sequence

from output import (
    KST,
    Checks,
    Collector,
    FallEvent,
    RoomView,
    Sender,
    Tick,
    Uplink,
    falls,
)
from receive import Intake, packets

RETRY_S = 5.0
SILENT_S = 30.0  # 결과는 1초마다 나온다. 이만큼 조용하면 멈춘 것이다
BAD_OPTIONS = 2


class JudgeProcess:
    """판정 실행파일을 띄워 패킷을 넣고 결과를 받는다. 죽거나 멈추면 다시 띄운다."""

    def __init__(self, command: Sequence[str]):
        self.command = tuple(command)
        self.lines: queue.Queue[dict] = queue.Queue()
        self._open()

    def send(self, now: float, rows: Iterable[tuple[int, bytes]]) -> None:
        rows = list(rows)
        parts = [struct.pack("<dI", now, len(rows))]

        for host_ns, packet in rows:
            parts += (struct.pack("<QI", host_ns, len(packet)), packet)

        try:
            self.process.stdin.write(b"".join(parts))
            self.process.stdin.flush()
        except OSError:  # 끝난 프로세스다. 부르는 쪽이 ended 로 안다
            pass

    def results(self) -> list[dict]:
        out = []
        while not self.lines.empty():
            out.append(self.lines.get_nowait())
        return out

    def ended(self) -> int | None:
        if self.process.poll() is None:
            return None

        self.reader.join()

        return self.process.returncode

    def restart(self) -> None:
        self.close()
        time.sleep(RETRY_S)
        self._open()

    def close(self) -> None:
        self.process.kill()
        self.process.wait()
        self.reader.join()

        try:
            self.process.stdin.close()
        except OSError:
            pass

    def _open(self) -> None:
        self.process = subprocess.Popen(
            self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )

        self.heard_at = time.monotonic()

        self.reader = threading.Thread(
            target=self._read, args=(self.process,), daemon=True
        )

        self.reader.start()

        threading.Thread(target=self._watch, args=(self.process,), daemon=True).start()

    def _read(self, process: subprocess.Popen) -> None:
        with process.stdout:
            for line in process.stdout:
                self.heard_at = time.monotonic()
                self.lines.put(json.loads(line))

    def _watch(self, process: subprocess.Popen) -> None:
        while process.poll() is None:
            if time.monotonic() - self.heard_at > SILENT_S:
                process.kill()
            time.sleep(1.0)


def yes_no(x: bool | None) -> str:
    return "?" if x is None else ("예" if x else "아니오")


def line(tick: Tick) -> str:
    clock = datetime.datetime.fromtimestamp(tick.time, KST).strftime("%H:%M:%S")
    rate = "-" if tick.rpm is None else f"{tick.rpm:.1f}/분"

    return f"{clock} 방{tick.room} {tick.label} {rate} 재실={yes_no(tick.presence)} 움직임={yes_no(tick.moving)} 링크 {tick.links}"


def room_names(options: list[str]) -> dict[int, str]:
    names = {}

    for option in options:
        number, _, name = option.partition("=")
        if not number.isdigit() or not name.strip():
            raise ValueError(
                f"--room-name {option!r}: '방번호=이름' 형식이 아님(예: 1=거실)"
            )
        names[int(number)] = name.strip()

    return names


def parse(argv):
    p = argparse.ArgumentParser(description=__doc__)

    p.add_argument("--port", type=int, default=3333, help="센서가 보내는 UDP 포트")

    p.add_argument(
        "--link",
        action="append",
        default=[],
        metavar="N=r1n1",
        help="방과 그 방의 낙상, 재실을 볼 링크(r<방바이트>n<노드바이트>). 여러 번 줄 수 있다. 없으면 1=r1n1",
    )

    p.add_argument(
        "--breath-links",
        action="append",
        default=[],
        metavar="N=r1n2,r2n2",
        help="방의 호흡을 볼 링크들. 없으면 그 방의 링크를 모두 쓴다",
    )

    p.add_argument(
        "--room-name",
        action="append",
        default=[],
        metavar="N=이름",
        help="서버에 보낼 방 이름(예: 1=거실). 없으면 방N",
    )

    p.add_argument("--empty", action="store_true", help="빈방을 재고 끝낸다")

    p.add_argument(
        "--server", help="서버 주소. 없으면 보내지 않고 outbox 에 적기만 한다"
    )

    p.add_argument("--device-id", help="기기 번호(예: C100-01088)")

    p.add_argument("--key-file", help="회사가 준 기기 키 파일")

    p.add_argument(
        "--judge",
        type=Path,
        default=Path(__file__).resolve().parent / "bin" / f"judge-{platform.machine()}",
    )

    p.add_argument(
        "--screen",
        metavar="[주소:]포트",
        help="결과를 브라우저로 보는 화면. 포트만 주면 이 기기에서만 열린다. 없으면 켜지 않는다",
    )

    p.add_argument(
        "--retrain-at",
        metavar="시:분",
        default="02:00",
        help="날마다 낙상 재학습을 돌리는 시각(한국 시각). 빈 값이면 돌리지 않는다",
    )

    p.add_argument("--outbox", type=Path, default=Path("results"))
    p.add_argument("--daily-s", type=float, default=300.0)
    p.add_argument("--health-s", type=float, default=60.0)

    p.add_argument(
        "--retry-s",
        type=float,
        default=10.0,
        help="못 보낸 일과를 다시 보내는 간격(초)",
    )
    return p.parse_args(argv)


def judge_command(a) -> list[str]:
    command = [str(a.judge), "--lines", str(a.outbox / "empty_room.json")]

    for link in a.link:
        command += ["--link", link]

    for links in a.breath_links:
        command += ["--breath-links", links]

    return command + ["--empty"] * a.empty


def room_view(raw: dict) -> RoomView:
    return RoomView(
        raw["online"],
        raw["rssi"],
        raw["running"],
        tuple(FallEvent(**event) for event in raw["events"]),
    )


def main(argv=None) -> int:
    a = parse(argv)

    if a.server and not (a.device_id and a.key_file):
        print("--server 를 쓰려면 --device-id 와 --key-file 이 필요합니다", flush=True)
        return 2

    a.outbox.mkdir(parents=True, exist_ok=True)

    try:
        names = room_names(a.room_name)
        key = Path(a.key_file).read_bytes().strip() if a.key_file else b""
        judge = JudgeProcess(judge_command(a))
    except (OSError, ValueError) as error:
        print(error, flush=True)
        return 2

    stop = threading.Event()
    signal.signal(
        signal.SIGTERM, signal.default_int_handler
    )  # systemd 가 끌 때도 오늘 기록을 남긴다

    try:
        intake = Intake(packets(a.port, stop))
        return measure(intake, judge) if a.empty else run(a, names, key, intake, judge)
    except KeyboardInterrupt:
        return 0
    except PermissionError:
        print("입력을 열 권한이 없음. sudo 로 실행한다", flush=True)
        return 1
    except OSError as error:
        print(f"입력을 열 수 없음: {error}", flush=True)
        return 1
    finally:
        stop.set()
        judge.close()


def feed(intake: Intake, judge: JudgeProcess) -> list[dict]:
    """그사이 받은 패킷을 넣고, 나온 결과를 준다. 사람이 읽을 줄은 바로 찍는다."""
    judge.send(time.time(), [row for batch in intake.drain(0.2) for row in batch])
    results = judge.results()

    for result in results:
        if result["type"] == "log":
            print(result["text"], flush=True)

    return results


def measure(intake: Intake, judge: JudgeProcess) -> int:
    while judge.ended() is None:
        feed(intake, judge)

    feed(intake, judge)

    return judge.ended()


def retrain_daily(judge: Path, store: Path, at: str) -> None:
    try:
        hour, minute = (int(part) for part in at.split(":"))
        datetime.time(hour, minute)
    except ValueError:
        print(f"재학습 시각 {at!r} 을 읽지 못해 자동 재학습을 끔", flush=True)
        return

    def wait() -> float:
        now = datetime.datetime.now(KST)
        then = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if then <= now:
            then += datetime.timedelta(days=1)
        return (then - now).total_seconds()

    def loop() -> None:
        while True:
            time.sleep(wait())
            try:
                done = subprocess.run(
                    [str(judge), "retrain", "--retrain-dir", str(store), "--if-changed"],
                    stdout=subprocess.DEVNULL,
                )
                result = {0: "통과", 3: "불통과", 4: "돌리지 않음"}.get(
                    done.returncode, f"실패({done.returncode})"
                )
                print(f"자동 재학습 {result}", flush=True)
            except OSError as error:
                print(f"자동 재학습을 돌리지 못함: {error}", flush=True)

    threading.Thread(target=loop, daemon=True, name="retrain").start()


def open_screen(address: str | None, names: dict[int, str], judge: Path, store: Path):
    if not address:
        return None
    try:
        from screen import Screen

        screen = Screen(address, names, judge, store)
    except (ImportError, OSError, ValueError, OverflowError) as error:
        print(f"화면을 켜지 못함: {error}", flush=True)
        return None

    print(f"화면 {screen.url}", flush=True)

    return screen


def run(a, names, key, intake, judge) -> int:
    started = time.time()
    collector = Collector(started, a.outbox / "day.json", names, a.daily_s, a.health_s)
    serial = a.device_id or "DRYRUN"
    checks = Checks(a.outbox / "checks.json", serial, collector.name, started)
    sender = Sender(
        Uplink(a.server, serial, key, a.outbox / "dryrun.jsonl"),
        checks,
        a.outbox / "daily",
        a.retry_s,
        set_health_s=lambda seconds: setattr(collector, "health_s", seconds),
    )

    sender.start()

    print(
        f"시작(UDP {a.port}), 서버 {a.server or '없음(보내지 않고 적기만 함)'}",
        flush=True,
    )

    screen = open_screen(a.screen, names, a.judge, a.outbox / "retrain")
    if a.retrain_at:
        retrain_daily(a.judge, a.outbox / "retrain", a.retrain_at)
    views: dict[int, RoomView] = {}
    packet_at: dict[int, float] = {}
    told = None

    try:
        while True:
            for result in feed(intake, judge):
                if result["type"] == "tick":
                    tick = Tick(
                        **{
                            name: value
                            for name, value in result.items()
                            if name != "type"
                        }
                    )

                    print(line(tick), flush=True)

                    collector.add_tick(tick)

                    if screen:
                        screen.add_tick(tick)

                elif result["type"] == "apnea":
                    collector.add_apnea(
                        result["room"], result["start"], result["seconds"]
                    )
                elif result["type"] == "rooms":
                    views = {raw["room"]: room_view(raw) for raw in result["rooms"]}
                    packet_at = {
                        int(room): at for room, at in result["packet_at"].items()
                    }
                    if screen:
                        screen.see(views)

            for out in collector.poll(time.time(), views, packet_at):
                sender.put(out)

            now_falls = falls(views)

            if now_falls != told:
                sender.put(now_falls)
                told = now_falls

            code = judge.ended()

            if code == BAD_OPTIONS:
                feed(intake, judge)
                return code

            if code is not None:
                print(f"판정기가 끝남(코드 {code}), 다시 띄운다", flush=True)
                views = {}
                judge.restart()
    finally:
        collector.save()


if __name__ == "__main__":
    sys.exit(main())
