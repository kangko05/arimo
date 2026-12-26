from __future__ import annotations

import http.server
import json
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Mapping

from output import RoomView, Tick

PAGE = Path(__file__).resolve().with_name("screen.html")
KEEP_EVENTS = 20
KEEP_TICKS = 120  # 10분


class Room:
    def __init__(self):
        self.view: RoomView | None = None
        self.ticks: deque[Tick] = deque(maxlen=KEEP_TICKS)
        self.events: dict[int, dict] = {}

    def see(self, view: RoomView) -> None:
        self.view = view
        past = {key: {**event, "open": False} for key, event in self.events.items()}
        now = {
            e.id: {"id": e.id, "start": e.start, "open": e.open} for e in view.events
        }
        self.events = dict(sorted({**past, **now}.items())[-KEEP_EVENTS:])

    def state(self, number: int, name: str) -> dict:
        tick = self.ticks[-1] if self.ticks else None

        return {
            "room": number,
            "name": name,
            "online": self.view.online if self.view else None,
            "rssi": self.view.rssi if self.view else None,
            "running": self.view.running if self.view else False,
            "at": tick.time if tick else None,
            "presence": tick.presence if tick else None,
            "moving": tick.moving if tick else None,
            "breathing": tick.label if tick else None,
            "rpm": tick.rpm if tick else None,
            "rates": [[t.time, t.rpm] for t in self.ticks],
            "moves": [[t.time, t.moving] for t in self.ticks],
            "falls": list(reversed(self.events.values())),
        }


class Screen:
    def __init__(
        self, address: str, names: Mapping[int, str], judge: Path, store: Path
    ):
        host, _, port = address.rpartition(":")

        self.names, self.rooms, self.lock = names, {}, threading.Lock()
        self.judge, self.store = judge, store
        self.server = http.server.ThreadingHTTPServer(
            (host or "127.0.0.1", int(port)), self._handler()
        )
        self.server.daemon_threads = True
        self.url = "http://{}:{}/".format(*self.server.server_address)

        threading.Thread(
            target=self.server.serve_forever, daemon=True, name="screen"
        ).start()

    def add_tick(self, tick: Tick) -> None:
        with self.lock:
            self.rooms.setdefault(tick.room, Room()).ticks.append(tick)

    def see(self, views: Mapping[int, RoomView]) -> None:
        with self.lock:
            for number, view in views.items():
                self.rooms.setdefault(number, Room()).see(view)

    def state(self) -> dict:
        with self.lock:
            rooms = [
                room.state(number, self.names.get(number, f"방{number}"))
                for number, room in sorted(self.rooms.items())
            ]
        return {"now": time.time(), "rooms": rooms}

    def answer(self, body: dict) -> dict:
        return self._judge(
            "feedback",
            "--event",
            str(int(body["event_id"])),
            "--room",
            str(int(body["room"])),
            "--answer",
            str(body.get("answer", "ok")),
            "--desc",
            str(body["desc"]),
        )

    def retrain(self) -> dict:
        return self._judge("retrain")

    def status(self) -> dict:
        done = subprocess.run(
            [str(self.judge), "retrain-status", "--retrain-dir", str(self.store)],
            stdout=subprocess.PIPE,
        )
        full = json.loads(done.stdout)
        last = full.get("last_run") or {}
        return {
            "answered": full.get("samples"),
            "waiting": full.get("candidates"),
            "retrained": full.get("heads") == "retrained",
            "running": full.get("running"),
            "has_pack": full.get("has_pack"),
            "last": {"at": last.get("kst"), "code": last.get("code")},
        }

    def _judge(self, name: str, *options: str) -> dict:
        done = subprocess.run(
            [str(self.judge), name, "--retrain-dir", str(self.store), *options],
            stdout=subprocess.PIPE,
        )
        result = json.loads(done.stdout or b"{}")
        return {
            "code": done.returncode,
            "error": result.get("error"),
            "sample": result.get("sample"),
        }

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _handler(screen):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/":
                    self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
                elif self.path == "/api/state":
                    self._json(200, screen.state())
                elif self.path == "/api/retrain":
                    try:
                        self._json(200, screen.status())
                    except (ValueError, OSError) as error:
                        self._json(400, {"code": -1, "error": str(error)})
                else:
                    self._send(404, b"", "text/plain")

            def do_POST(self):
                try:
                    if self.path == "/api/answer":
                        length = int(self.headers.get("Content-Length") or 0)
                        self._json(200, screen.answer(json.loads(self.rfile.read(length))))
                    elif self.path == "/api/retrain":
                        self._json(200, screen.retrain())
                    else:
                        self._send(404, b"", "text/plain")
                except (ValueError, KeyError, TypeError, OSError) as error:
                    self._json(400, {"code": -1, "error": str(error)})

            def _json(self, code, value):
                body = json.dumps(value, ensure_ascii=False).encode("utf-8")
                self._send(code, body, "application/json; charset=utf-8")

            def _send(self, code, body, kind):
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        return Handler
