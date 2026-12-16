from __future__ import annotations

import ctypes
import fcntl
import os
import socket
import struct
import time
from pathlib import Path

PRIV_CMD = 0x89F0 + 14
EVENT = b"EVENT=MLAN_CSI"
RECORD = struct.Struct("<HHIHHQ6s6sBBBBBBHII")
SIGNATURE = 0xABCD
ARI2 = struct.Struct("<4sBBBBIIIIIIbBbbHH")
FRAME_TYPE, DATA = 0x0C, 0x08  # UDP 를 실은 전파만 쓴다. 응답 같은 제어 신호는 뺀다
TONES = [*range(-28, -1, 2), -1, *range(1, 28, 2), 28]  # 칩이 주는 30칸
BINS = 57
FIRST_NODE = 100
MOST_RX = 16
CHECK_S = 5.0


def set_csi(iface: str, macs: list[bytes]) -> None:
    filters = b"".join(mac + b"\xff\xff\x00" for mac in macs)
    body = struct.pack("<HIIBBBBBB", bool(macs), 0, 0, len(macs), 0, 0, 0, 0, 0)
    command = b"MRVL_CMD" + b"csi" + body + filters.ljust(MOST_RX * 9, b"\0")
    data = ctypes.create_string_buffer(command, 512)
    priv = ctypes.create_string_buffer(
        struct.pack("<Qii", ctypes.addressof(data), 0, 512)
    )
    request = struct.pack("16sQ16x", iface.encode(), ctypes.addressof(priv))

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        fcntl.ioctl(sock, PRIV_CMD, request)


def neighbours() -> dict[str, tuple[str, bytes]]:
    found = {}

    for line in Path("/proc/net/arp").read_text().splitlines()[1:]:
        ip, _, _, mac, _, iface = line.split()
        driver = Path(f"/sys/class/net/{iface}/device/driver/module")
        if mac != "00:00:00:00:00:00" and driver.resolve().name == "moal":
            found[ip] = iface, bytes.fromhex(mac.replace(":", ""))

    return found


def fill(pairs: list[tuple[int, int]]) -> bytes:
    bins = [(0.0, 0.0)] * BINS

    for tone, pair in zip(TONES, pairs):
        bins[tone + 28] = pair
    for left, right in zip(TONES, TONES[1:]):
        if right - left == 2 and left != -1:
            a, b = bins[left + 28], bins[right + 28]
            bins[left + 29] = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)

    return struct.pack(f"{2 * BINS}b", *(round(v) for i, q in bins for v in (q, i)))


class Source:
    def __init__(self, room: int, node: int):
        self.room, self.node = room, node
        self.boot = int.from_bytes(os.urandom(4), "little")
        self.seq = 0
        self.tsf = -1

    def convert(self, record: bytes) -> list[bytes]:
        head = RECORD.unpack_from(record)
        values = struct.unpack_from(f"{4 * len(TONES)}b", record, RECORD.size)
        tsf, channel = head[5], head[13]

        if tsf <= self.tsf:
            self.boot = (self.boot + 1) & 0xFFFFFFFF
        self.tsf = tsf
        self.seq += 1

        packets = []
        for antenna in (0, 1):
            pairs = [
                (values[at], values[at + 1])
                for at in range(2 * antenna, len(values), 4)
            ]
            rssi = head[8 + antenna]
            header = ARI2.pack(
                b"ARI2",
                self.room,
                FIRST_NODE + 2 * self.node + antenna,
                channel,
                0,
                self.boot,
                self.seq,
                self.seq,
                tsf & 0xFFFFFFFF,
                0,
                0,
                rssi - 256 if rssi > 127 else rssi,
                0,
                0,
                0,
                2 * BINS,
                BINS,
            )
            packets.append(header + fill(pairs))

        return packets


class MainPath:
    def __init__(self):
        self.heard: dict[str, tuple[int, int, float]] = {}  # IP: 방, 노드, 시각
        self.sources: dict[bytes, Source] = {}
        self.on: set[str] = set()
        self.checked = self.came = 0.0
        self.told = None

        try:
            self.events = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 31)
            self.events.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
            self.events.bind((0, 1))
            self.events.setblocking(False)
        except OSError:
            self.events = None  # 이 드라이버가 없거나 root 가 아님

    def hear(self, ip: str, packet: bytes) -> None:
        """RX 가 보낸 UDP 를 알린다."""
        if packet[5] < FIRST_NODE // 2:
            self.heard[ip] = packet[4], packet[5], time.monotonic()

    def take(self) -> list[bytes]:
        """그사이 잰 것."""
        if self.events is None:
            return []
        try:
            return self._read()
        except Exception as error:  # 여기서 멈추면 낙상까지 멈춘다
            self._tell(f"메인 경로 오류, 다시 켠다: {error!r}")
            self.sources = {}
            return []

    def _read(self) -> list[bytes]:
        if self.heard and time.monotonic() - self.checked >= CHECK_S:
            self._check()

        packets = []
        while True:
            try:
                message = self.events.recv(8192)
            except BlockingIOError:
                return packets
            except OSError:
                continue  # 밀려서 버려졌다. 남은 것부터 읽는다

            at = message.find(EVENT)
            record = message[at + len(EVENT) + 2 :]
            if at < 0 or len(record) < RECORD.size + 4 * len(TONES):
                continue

            head = RECORD.unpack_from(record)
            source = self.sources.get(head[7])
            if head[1] == SIGNATURE and head[4] & FRAME_TYPE == DATA and source:
                self.came = time.monotonic()
                packets += source.convert(record)

    def close(self) -> None:
        for iface in self.on:
            try:
                set_csi(iface, [])
            except OSError:
                pass
        self.on.clear()

    def _check(self) -> None:
        now = self.checked = time.monotonic()
        self.heard = {ip: h for ip, h in self.heard.items() if now - h[2] < 60}
        known = neighbours()
        found = {
            known[ip]: (room, node)
            for ip, (room, node, _) in self.heard.items()
            if ip in known
        }
        found = dict(sorted(found.items())[:MOST_RX])
        wanted = {mac: link for (_, mac), link in found.items()}
        current = {mac: (s.room, s.node) for mac, s in self.sources.items()}

        if wanted == current and (not wanted or now - self.came < CHECK_S):
            return

        self.on |= {iface for iface, _ in found}
        self.close()
        self.sources = {
            mac: self.sources[mac] if current.get(mac) == link else Source(*link)
            for mac, link in wanted.items()
        }
        try:
            for iface in {iface for iface, _ in found}:
                set_csi(iface, [mac for i, mac in found if i == iface])
                self.on.add(iface)
            names = ", ".join(f"r{room}n{node}" for room, node in wanted.values())
            text = f"메인 경로 측정: {names or '없음'}"
        except OSError as error:
            text = f"메인 경로를 켜지 못함: {error}"
        self._tell(text)

    def _tell(self, text: str) -> None:
        if text != self.told:
            print(text, flush=True)
            self.told = text
