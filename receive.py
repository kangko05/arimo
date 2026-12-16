"""센서에서 udp 전송한 거 받는 입력부. 그 전파로 잰 메인 경로 CSI 도 같이 넘긴다"""

from __future__ import annotations

import errno
import queue
import socket
import struct
import threading
import time
from typing import Callable

from main_path import MainPath

MAGIC = b"ARI2"
HEADER_BYTES = 40
BATCH_S = 0.03


def is_packet(p: bytes) -> bool:
    if len(p) < HEADER_BYTES or not p.startswith(MAGIC):
        return False
    size, bins = struct.unpack_from("<HH", p, 36)
    return bins != 0 and size == 2 * bins and len(p) == HEADER_BYTES + size


def _batches(
    receive: Callable[[], tuple[bytes, str] | None], stop: threading.Event
):
    batch, deadline = [], time.monotonic() + BATCH_S
    main_path = MainPath()

    try:
        while not stop.is_set():
            got = receive()

            if got is not None and is_packet(got[0]):
                packet, sender = got
                batch.append(packet)
                main_path.hear(sender, packet)

            if time.monotonic() >= deadline:
                batch += main_path.take()

                if batch:
                    stamp = time.time_ns()
                    yield [(stamp, p) for p in batch]
                    batch = []

                deadline = time.monotonic() + BATCH_S
    finally:
        main_path.close()


def packets(port: int, stop: threading.Event):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
        sock.settimeout(BATCH_S)

        try:
            sock.bind(("0.0.0.0", port))
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise

            print(f"포트 {port} 을 다른 프로그램이 받고 있어 옆에서 읽는다", flush=True)

            yield from _overheard(port, stop)
            return

        def receive():
            try:
                packet, (sender, _) = sock.recvfrom(65535)
                return packet, sender
            except socket.timeout:
                return None

        yield from _batches(receive, stop)


def _overheard(port: int, stop: threading.Event):
    eth_p_ip, outgoing = 0x0800, 4

    with socket.socket(
        socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(eth_p_ip)
    ) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
        sock.settimeout(BATCH_S)
        source = None

        def receive():
            nonlocal source

            try:
                p, where = sock.recvfrom(65535)
            except socket.timeout:
                return None

            head = (p[0] & 0x0F) * 4 if len(p) >= 20 else 0

            if (
                where[2] != outgoing
                and head >= 20
                and len(p) >= head + 8
                and p[0] >> 4 == 4
                and p[9] == 17
                and not (int.from_bytes(p[6:8], "big") & 0x1FFF)
                and int.from_bytes(p[head + 2 : head + 4], "big") == port
                and is_packet(p[head + 8 :])
            ):
                source = source or where[0]
                sender = socket.inet_ntoa(p[12:16])
                return (p[head + 8 :], sender) if where[0] == source else None

            return None

        yield from _batches(receive, stop)


class Intake:
    def __init__(self, batches, limit: int = 4000):
        self.queue: queue.Queue = queue.Queue(maxsize=limit)
        self.failure: list[BaseException] = []
        self.thread = threading.Thread(
            target=self._run, args=(batches,), daemon=True, name="intake"
        )
        self.thread.start()

    def _run(self, batches) -> None:
        try:
            for batch in batches:
                self.queue.put(batch)
        except BaseException as exc:
            self.failure.append(exc)

    def drain(self, timeout: float) -> list:
        items = []

        try:
            items.append(self.queue.get(timeout=timeout))
            while True:
                items.append(self.queue.get_nowait())
        except queue.Empty:
            pass

        if self.failure:
            raise self.failure[0]

        return items
