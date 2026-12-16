from __future__ import annotations

import http.server
import json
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
    def __init__(self, address: str, names: Mapping[int, str]):
        host, _, port = address.rpartition(":")

        self.names, self.rooms, self.lock = names, {}, threading.Lock()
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

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _handler(screen):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/":
                    self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
                elif self.path == "/api/state":
                    body = json.dumps(screen.state(), ensure_ascii=False).encode(
                        "utf-8"
                    )
                    self._send(200, body, "application/json; charset=utf-8")
                else:
                    self._send(404, b"", "text/plain")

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
