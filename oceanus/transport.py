from __future__ import annotations

import struct
import threading
import time
from dataclasses import dataclass

import serial
from serial.tools import list_ports

from oceanus.exceptions import OceanusTimeoutError, ProtocolFrameError, SerialNotOpenError
from oceanus.protocol import END_BYTE, START_BYTE, ProtocolMessage


@dataclass(frozen=True)
class SerialPortInfo:
    device: str
    description: str
    hardware_id: str


@dataclass(frozen=True)
class SerialSettings:
    baudrate: int = 115200
    timeout: float = 1.0
    write_timeout: float = 1.0


class OceanusTransport:
    """Thread-safe serial transport for the Oceanus protocol.

    Serialises all request/response exchanges via an internal lock so that
    commands issued from multiple threads (e.g. the user's code and the
    background event-poller) never interleave on the wire.
    """

    def __init__(self, port: str, settings: SerialSettings | None = None) -> None:
        self._port = port
        self._settings = settings or SerialSettings()
        self._serial: serial.Serial | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    @staticmethod
    def list_ports() -> list[SerialPortInfo]:
        """Return all available serial ports sorted by device name."""
        return [
            SerialPortInfo(
                device=p.device,
                description=p.description,
                hardware_id=p.hwid,
            )
            for p in sorted(list_ports.comports(), key=lambda p: p.device)
        ]

    def connect(self) -> None:
        if self._serial and self._serial.is_open:
            return
        self._serial = serial.Serial(
            port=self._port,
            baudrate=self._settings.baudrate,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=self._settings.timeout,
            write_timeout=self._settings.write_timeout,
        )

    def disconnect(self) -> None:
        if self._serial and self._serial.is_open:
            self._serial.close()

    def __enter__(self) -> OceanusTransport:
        self.connect()
        return self

    def __exit__(self, *_) -> None:
        self.disconnect()

    @property
    def is_connected(self) -> bool:
        return bool(self._serial and self._serial.is_open)

    # ------------------------------------------------------------------ #
    # Request / response
    # ------------------------------------------------------------------ #

    def exchange(
        self,
        command_type: int,
        command_id: int,
        payload: bytes = b"",
    ) -> ProtocolMessage:
        """Send a command and return the device reply. Thread-safe."""
        with self._lock:
            ser = self._require_open()
            ser.write(ProtocolMessage(command_type, command_id, payload).encode())
            ser.flush()
            return self._read_frame()

    # ------------------------------------------------------------------ #
    # Device line control (init / reset sequences)
    # ------------------------------------------------------------------ #

    def reset_buffers(self) -> None:
        ser = self._require_open()
        ser.reset_input_buffer()
        ser.reset_output_buffer()

    def apply_startup_line_sequence(self) -> None:
        """Mirror serial_reset_dtr + serial_set_mute from the C reference."""
        ser = self._require_open()
        ser.dtr = False
        time.sleep(0.9)
        ser.rts = True
        time.sleep(0.35)

    def hard_reset(self) -> None:
        """Mirror serial_hard_reset: briefly pull DTR high then release."""
        ser = self._require_open()
        ser.dtr = True
        time.sleep(0.1)
        ser.dtr = False
        time.sleep(1.0)

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #

    def _read_frame(self) -> ProtocolMessage:
        while True:
            b = self._read_exact(1)
            if b[0] == START_BYTE:
                break

        header = self._read_exact(5)
        command_type, command_id, session_id, payload_size = struct.unpack(">BBBH", header)
        payload = self._read_exact(payload_size) if payload_size else b""

        end = self._read_exact(1)[0]
        if end != END_BYTE:
            raise ProtocolFrameError(f"Invalid end byte: {end:#04x}")

        return ProtocolMessage(
            command_type=command_type,
            command_id=command_id,
            payload=payload,
            session_id=session_id,
        )

    def _read_exact(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self._require_open().read(n - len(data))
            if not chunk:
                raise OceanusTimeoutError(f"Timed out reading {n} bytes from serial port")
            data += chunk
        return data

    def _require_open(self) -> serial.Serial:
        if not self._serial or not self._serial.is_open:
            raise SerialNotOpenError("Serial port is not open")
        return self._serial
