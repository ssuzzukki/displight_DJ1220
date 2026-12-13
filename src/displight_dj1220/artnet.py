"""Art-Net (ArtDMX) 受信と DMX 状態管理。"""

from __future__ import annotations

import socket
import sys
import threading
import time
from typing import Any

from .config import DEFAULT_ARTNET_PORT, DMX_CHANNEL_COUNT

ARTNET_HEADER = b"Art-Net\x00"
ARTDMX_OPCODE = 0x5000
ACTIVE_TIMEOUT_SECONDS = 2.5


def parse_artdmx_packet(packet: bytes) -> tuple[int, bytes] | None:
    """
    ArtDMX パケットを解析し、(universe, dmx_data) を返す。
    対象外または不正なパケットは None を返す。
    """
    if len(packet) < 18:
        return None
    if packet[:8] != ARTNET_HEADER:
        return None

    opcode = packet[8] | (packet[9] << 8)
    if opcode != ARTDMX_OPCODE:
        return None

    sub_uni = packet[14]
    net = packet[15] & 0x7F
    universe = (net << 8) | sub_uni

    data_length = (packet[16] << 8) | packet[17]
    if data_length == 0:
        return None

    data_length = min(data_length, DMX_CHANNEL_COUNT)
    if len(packet) < 18 + data_length:
        return None

    return universe, packet[18 : 18 + data_length]


class DmxState:
    """Art-Net から受信した DMX データと受信統計をスレッドセーフに保持する。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._universes: dict[int, bytearray] = {}
        self._packet_count = 0
        self._last_packet_at: float | None = None
        self._last_source_ip: str | None = None
        self._last_universe: int | None = None
        self._universe_last_at: dict[int, float] = {}

    def update_universe(
        self,
        universe: int,
        data: bytes | bytearray,
        source_ip: str | None = None,
    ) -> None:
        """Universe の DMX データを更新する。"""
        normalized = bytearray(DMX_CHANNEL_COUNT)
        copy_length = min(len(data), DMX_CHANNEL_COUNT)
        normalized[:copy_length] = data[:copy_length]
        now = time.monotonic()

        with self._lock:
            self._universes[universe] = normalized
            self._packet_count += 1
            self._last_packet_at = now
            self._last_universe = universe
            self._universe_last_at[universe] = now
            if source_ip is not None:
                self._last_source_ip = source_ip

    def get_universe(self, universe: int) -> bytearray:
        """指定 Universe の 512 チャンネルをコピーして返す。"""
        with self._lock:
            data = self._universes.get(universe)
            if data is None:
                return bytearray(DMX_CHANNEL_COUNT)
            return data.copy()

    def get_channels(
        self,
        universe: int,
        start_address: int,
        channel_count: int,
    ) -> list[int]:
        """指定した開始アドレス（1 始まり）から必要なチャンネルを取得する。"""
        if not 1 <= start_address <= DMX_CHANNEL_COUNT:
            raise ValueError(f"start_address は 1～{DMX_CHANNEL_COUNT} で指定してください。")
        if channel_count < 0:
            raise ValueError("channel_count は 0 以上で指定してください。")

        data = self.get_universe(universe)
        first_index = start_address - 1
        last_index = min(DMX_CHANNEL_COUNT, first_index + channel_count)
        return list(data[first_index:last_index])

    def get_stats(self, target_universe: int | None = None) -> dict[str, Any]:
        """現在の受信統計を返す。未受信の場合 since_last_ms は -1。"""
        now = time.monotonic()
        with self._lock:
            if self._last_packet_at is None:
                since_last_ms = -1
                active = False
            else:
                elapsed = max(0.0, now - self._last_packet_at)
                since_last_ms = int(elapsed * 1000)
                active = elapsed <= ACTIVE_TIMEOUT_SECONDS

            target_since_ms = -1
            target_active = False
            if target_universe is not None and target_universe in self._universe_last_at:
                target_elapsed = max(0.0, now - self._universe_last_at[target_universe])
                target_since_ms = int(target_elapsed * 1000)
                target_active = target_elapsed <= ACTIVE_TIMEOUT_SECONDS

            return {
                "packet_count": self._packet_count,
                "since_last_ms": since_last_ms,
                "active": active,
                "last_source_ip": self._last_source_ip,
                "last_universe": self._last_universe,
                "target_universe_since_ms": target_since_ms,
                "target_universe_active": target_active,
            }


class ArtNetReceiver(threading.Thread):
    """UDP で ArtDMX パケットを受信するバックグラウンドスレッド。"""

    daemon = True

    def __init__(
        self,
        dmx_state: DmxState,
        port: int = DEFAULT_ARTNET_PORT,
        bind_ip: str = "0.0.0.0",
    ) -> None:
        super().__init__(name="ArtNetReceiver")
        self.dmx_state = dmx_state
        self.port = port
        self.bind_ip = bind_ip

        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._socket: socket.socket | None = None
        self._running = False
        self._error: str | None = None

    def status(self) -> dict[str, Any]:
        """受信スレッドの稼働状態を返す。"""
        with self._state_lock:
            return {
                "running": self._running,
                "port": self.port,
                "bind_ip": self.bind_ip,
                "error": self._error,
            }

    def run(self) -> None:
        if self._stop_event.is_set():
            return

        sock: socket.socket | None = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.bind_ip, self.port))
            sock.settimeout(0.5)

            with self._state_lock:
                if self._stop_event.is_set():
                    sock.close()
                    return
                self._socket = sock
                self._running = True
                self._error = None

            while not self._stop_event.is_set():
                try:
                    packet, source = sock.recvfrom(2048)
                except socket.timeout:
                    continue
                except OSError:
                    break

                parsed = parse_artdmx_packet(packet)
                if parsed is not None:
                    universe, dmx_data = parsed
                    self.dmx_state.update_universe(universe, dmx_data, source_ip=source[0])

        except OSError as error:
            if not self._stop_event.is_set():
                with self._state_lock:
                    self._error = str(error)
                print(
                    f"[Displight DJ1220] 警告: Art-Net 受信を開始できませんでした "
                    f"({self.bind_ip}:{self.port}): {error}",
                    file=sys.stderr,
                    flush=True,
                )
        finally:
            with self._state_lock:
                self._running = False
                self._socket = None
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    def stop(self) -> None:
        """受信を停止してソケットを閉じる。"""
        self._stop_event.set()
        with self._state_lock:
            sock = self._socket
            self._socket = None
            self._running = False
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
