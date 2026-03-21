from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, TypeAlias

from oceanus.events import Callback, EventEmitter, OceanusEvent
from oceanus.events import (
    FrequencyChangedData,
    ProgramNameChangedData,
    ProgramTextChangedData,
    ServiceMetadataSnapshot,
    SignalQualityChangedData,
    ServiceUpdatedData,
    StatusChangedData,
)
from oceanus.exceptions import (
    CommandRejectedError,
    InitializationError,
    OceanusError,
    UnexpectedResponseError,
)
from oceanus.models import DabProgramInfo, PlaybackStatus
from oceanus.protocol import ANTENNA_PIN
from oceanus.protocol import (
    AckCommand,
    AckType,
    ChangeEventFlag,
    CommandType,
    GpioCommand,
    GpioDriveStrength,
    GpioLevel,
    GpioPinFunction,
    Mode,
    ModuleVersion,
    NakError,
    PlayingStatus,
    ProtocolMessage,
    ProgramNameVariant,
    ProgramType,
    StreamCommand,
    SystemCommand,
)
from oceanus.transport import OceanusTransport, SerialSettings

logger = logging.getLogger(__name__)

ExchangeFn: TypeAlias = Callable[..., ProtocolMessage]

# Maps ChangeEventFlag bits → OceanusEvent.
_FLAG_EVENTS: dict[ChangeEventFlag, OceanusEvent] = {
    ChangeEventFlag.PROGRAM_NAME_CHANGE: OceanusEvent.PROGRAM_NAME_CHANGED,
    ChangeEventFlag.PROGRAM_TEXT_CHANGE: OceanusEvent.PROGRAM_TEXT_CHANGED,
    ChangeEventFlag.DLS_COMMAND_CHANGE: OceanusEvent.DLS_COMMAND_CHANGED,
    ChangeEventFlag.STEREO_MODE_CHANGE: OceanusEvent.STEREO_MODE_CHANGED,
    ChangeEventFlag.SERVICE_UPDATE: OceanusEvent.SERVICE_UPDATED,
    ChangeEventFlag.SORT_CHANGE: OceanusEvent.SORT_CHANGED,
    ChangeEventFlag.FREQUENCY_CHANGE: OceanusEvent.FREQUENCY_CHANGED,
    ChangeEventFlag.TIME_CHANGE: OceanusEvent.TIME_CHANGED,
}


# ─────────────────────────── Response helpers ────────────────────────────── #


def _ensure_ack(reply: ProtocolMessage) -> None:
    if reply.command_type == AckType.ACK and reply.command_id == AckCommand.ACK:
        return
    if reply.command_type == AckType.ACK and reply.command_id == AckCommand.NAK:
        error_code = reply.payload[0] if reply.payload else None
        if error_code is None:
            raise CommandRejectedError("Command rejected (NAK)")
        try:
            reason = NakError(error_code).name
        except ValueError:
            reason = "UNKNOWN"
        raise CommandRejectedError(
            f"Command rejected (NAK), error code: {error_code:#04x} ({reason})"
        )
    raise UnexpectedResponseError(
        f"Expected ACK, got type/id {reply.command_type:#x}/{reply.command_id:#x}"
    )


def _expect_reply(
    reply: ProtocolMessage,
    *,
    command_type: CommandType,
    command_id: int,
    payload_size: int | None = None,
) -> bytes:
    # Treat a NAK reply as a rejection rather than an unexpected response.
    if reply.command_type == AckType.ACK and reply.command_id == AckCommand.NAK:
        _ensure_ack(reply)

    if reply.command_type != command_type or reply.command_id != command_id:
        raise UnexpectedResponseError(
            f"Unexpected type/id: {reply.command_type:#x}/{reply.command_id:#x}"
        )
    if payload_size is not None and len(reply.payload) != payload_size:
        raise UnexpectedResponseError(
            f"Unexpected payload size: {len(reply.payload)} (expected {payload_size})"
        )
    return reply.payload


def _decode_utf16be(payload: bytes) -> str:
    if len(payload) % 2 != 0:
        raise UnexpectedResponseError("Unicode payload length must be even")
    return payload.decode("utf-16-be").rstrip("\x00")


# ─────────────────────────────── Sub-APIs ───────────────────────────────── #


class SystemAPI:
    def __init__(self, exchange: ExchangeFn) -> None:
        self._exchange = exchange

    def is_ready(self) -> bool:
        reply = self._exchange(CommandType.SYSTEM, SystemCommand.GET_SYS_READY)
        return reply.command_type == AckType.ACK and reply.command_id == AckCommand.ACK

    def module_version(self) -> ModuleVersion:
        payload = _expect_reply(
            self._exchange(CommandType.SYSTEM, SystemCommand.GET_MODULE_VERSION),
            command_type=CommandType.SYSTEM,
            command_id=SystemCommand.GET_MODULE_VERSION,
            payload_size=1,
        )
        return ModuleVersion(payload[0])


class StreamAPI:
    def __init__(self, exchange: ExchangeFn) -> None:
        self._exchange = exchange

    def play(self, mode: Mode, stream_index: int) -> None:
        payload = bytes([mode]) + stream_index.to_bytes(4, "big", signed=True)
        _ensure_ack(self._exchange(CommandType.STREAM, StreamCommand.PLAY, payload))

    def stop(self) -> None:
        _ensure_ack(self._exchange(CommandType.STREAM, StreamCommand.STOP))

    def auto_search(self, start_index: int = 0, end_index: int = 40) -> None:
        if not (0 <= start_index <= 255 and 0 <= end_index <= 255):
            raise ValueError("start_index and end_index must be in range 0..255")
        _ensure_ack(
            self._exchange(
                CommandType.STREAM,
                StreamCommand.AUTO_SEARCH,
                bytes([start_index, end_index]),
            )
        )

    def play_status(self) -> PlaybackStatus:
        payload = _expect_reply(
            self._exchange(CommandType.STREAM, StreamCommand.GET_PLAY_STATUS),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_PLAY_STATUS,
            payload_size=3,
        )
        return PlaybackStatus(
            status=PlayingStatus(payload[0]),
            event_flags=ChangeEventFlag(int.from_bytes(payload[1:3], "big")),
        )

    def play_index(self) -> int:
        payload = _expect_reply(
            self._exchange(CommandType.STREAM, StreamCommand.GET_PLAY_INDEX),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_PLAY_INDEX,
            payload_size=4,
        )
        return int.from_bytes(payload, "big", signed=True)

    def total_programs(self) -> int:
        payload = _expect_reply(
            self._exchange(CommandType.STREAM, StreamCommand.GET_TOTAL_PROGRAMS),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_TOTAL_PROGRAMS,
            payload_size=4,
        )
        return int.from_bytes(payload, "big", signed=False)

    def set_volume(self, volume: int) -> None:
        if not 0 <= volume <= 255:
            raise ValueError("volume must be in range 0..255")
        _ensure_ack(
            self._exchange(CommandType.STREAM, StreamCommand.SET_VOLUME, bytes([volume]))
        )

    def set_stereo_mode(self, enabled: bool) -> None:
        _ensure_ack(
            self._exchange(
                CommandType.STREAM, StreamCommand.SET_STEREO_MODE, bytes([int(enabled)])
            )
        )

    def program_name(
        self,
        program_index: int,
        variant: ProgramNameVariant = ProgramNameVariant.LONG,
    ) -> str:
        data = _expect_reply(
            self._exchange(
                CommandType.STREAM,
                StreamCommand.GET_PROGRAM_NAME,
                program_index.to_bytes(4, "big", signed=True) + bytes([variant]),
            ),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_PROGRAM_NAME,
        )
        if not data:
            raise UnexpectedResponseError("Program name payload is empty")
        return _decode_utf16be(data)

    def program_info(self, program_index: int) -> DabProgramInfo:
        data = _expect_reply(
            self._exchange(
                CommandType.STREAM,
                StreamCommand.GET_PROGRAM_INFO,
                program_index.to_bytes(4, "big", signed=True),
            ),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_PROGRAM_INFO,
        )
        if len(data) < 8:
            raise UnexpectedResponseError("Program info payload too short")
        return DabProgramInfo(
            service_component_number=data[0],
            service_component_id=data[1],
            service_id=int.from_bytes(data[2:6], "big"),
            ensemble_id=int.from_bytes(data[6:8], "big"),
        )

    def ensemble_name(
        self,
        program_index: int,
        variant: ProgramNameVariant = ProgramNameVariant.LONG,
    ) -> str:
        data = _expect_reply(
            self._exchange(
                CommandType.STREAM,
                StreamCommand.GET_ENSEMBLE_NAME,
                program_index.to_bytes(4, "big", signed=True) + bytes([variant]),
            ),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_ENSEMBLE_NAME,
        )
        if not data:
            raise UnexpectedResponseError("Ensemble name payload is empty")
        return _decode_utf16be(data)

    def program_type(self, stream_index: int | None = None) -> ProgramType:
        request_payload = (
            b"" if stream_index is None else stream_index.to_bytes(4, "big", signed=True)
        )
        payload = _expect_reply(
            self._exchange(CommandType.STREAM, StreamCommand.GET_PROGRAM_TYPE, request_payload),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_PROGRAM_TYPE,
            payload_size=1,
        )
        return ProgramType(payload[0])

    def program_text(self) -> str:
        data = _expect_reply(
            self._exchange(CommandType.STREAM, StreamCommand.GET_PROGRAM_TEXT),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_PROGRAM_TEXT,
        )
        if not data:
            raise UnexpectedResponseError("Program text payload is empty")
        return _decode_utf16be(data)

    def signal_quality(self) -> int:
        payload = _expect_reply(
            self._exchange(CommandType.STREAM, StreamCommand.GET_SIGNAL_QUALITY),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_SIGNAL_QUALITY,
            payload_size=1,
        )
        return payload[0]


class GpioAPI:
    def __init__(self, exchange: ExchangeFn) -> None:
        self._exchange = exchange

    def set_function(
        self,
        pin: int,
        function: GpioPinFunction,
        drive_strength: GpioDriveStrength,
    ) -> None:
        _ensure_ack(
            self._exchange(
                CommandType.GPIO,
                GpioCommand.SET_FUNCTION,
                bytes([pin & 0xFF, function, drive_strength]),
            )
        )

    def set_level(self, pin: int, level: int | GpioLevel) -> None:
        _ensure_ack(
            self._exchange(
                CommandType.GPIO,
                GpioCommand.SET_LEVEL,
                bytes([pin & 0xFF, level & 0xFF]),
            )
        )

    def get_level(self, pin: int) -> int:
        payload = _expect_reply(
            self._exchange(CommandType.GPIO, GpioCommand.GET_LEVEL, bytes([pin & 0xFF])),
            command_type=CommandType.GPIO,
            command_id=GpioCommand.GET_LEVEL,
            payload_size=1,
        )
        return payload[0]


class AntennaAPI:
    def __init__(self, gpio: GpioAPI) -> None:
        self._gpio = gpio

    def set_mode(self, mode: Mode) -> None:
        level = GpioLevel.LOW if mode == Mode.DAB else GpioLevel.HIGH
        self._gpio.set_level(ANTENNA_PIN, level)


# ─────────────────────────── Background event poller ────────────────────── #


class _EventPoller:
    """Polls play_status() at a fixed interval and emits change events.

    Runs in a daemon thread so it never prevents interpreter shutdown.
    The lock inside OceanusTransport ensures that poll exchanges and
    user-initiated commands never interleave on the wire.
    """

    def __init__(
        self,
        stream: StreamAPI,
        emitter: EventEmitter,
        interval: float,
    ) -> None:
        self._stream = stream
        self._emitter = emitter
        self._interval = interval
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._prev_status: PlayingStatus | None = None
        self._last_event_payload: dict[OceanusEvent, object] = {}
        self._last_service_metadata: dict[str, object] = {}

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="oceanus-poller", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                status = self._stream.play_status()
            except OceanusError:
                # Device not ready / mid-reset — skip this cycle.
                continue

            if status.status != self._prev_status:
                self._prev_status = status.status
                self._emitter.emit(
                    OceanusEvent.STATUS_CHANGED,
                    StatusChangedData(status=status.status),
                )

            if status.status == PlayingStatus.PLAYING:
                try:
                    self._emit_if_changed(
                        OceanusEvent.SIGNAL_QUALITY_CHANGED,
                        SignalQualityChangedData(signal_quality=self._stream.signal_quality()),
                    )
                except OceanusError:
                    pass

            for flag, event in _FLAG_EVENTS.items():
                if status.event_flags & flag:
                    self._emit_flag_update(flag, event, status)

    def _emit_flag_update(
        self,
        flag: ChangeEventFlag,
        event: OceanusEvent,
        status: PlaybackStatus,
    ) -> None:
        try:
            if flag == ChangeEventFlag.PROGRAM_NAME_CHANGE:
                play_index = self._stream.play_index()
                self._emit_if_changed(
                    event,
                    ProgramNameChangedData(
                        play_index=play_index,
                        program_name=self._stream.program_name(
                            play_index,
                            variant=ProgramNameVariant.LONG,
                        ),
                    ),
                )
                return
            elif flag == ChangeEventFlag.PROGRAM_TEXT_CHANGE:
                self._emit_if_changed(
                    event,
                    ProgramTextChangedData(program_text=self._stream.program_text()),
                )
                return
            elif flag == ChangeEventFlag.FREQUENCY_CHANGE:
                play_index = self._stream.play_index()
                try:
                    program_name = self._stream.program_name(
                        play_index,
                        variant=ProgramNameVariant.LONG,
                    )
                except OceanusError:
                    program_name = None
                self._emit_if_changed(
                    event,
                    FrequencyChangedData(play_index=play_index, program_name=program_name),
                )
                return
            elif flag == ChangeEventFlag.SERVICE_UPDATE:
                metadata = self._collect_service_metadata()
                changed_fields = self._compute_changed_service_fields(metadata)
                if not changed_fields:
                    return

                self._last_service_metadata = metadata.copy()
                snapshot = ServiceMetadataSnapshot(
                    total_programs=metadata.get("total_programs"),
                    play_index=metadata.get("play_index"),
                    program_name=metadata.get("program_name"),
                    ensemble_name=metadata.get("ensemble_name"),
                    program_type=metadata.get("program_type"),
                    program_text=metadata.get("program_text"),
                    signal_quality=metadata.get("signal_quality"),
                )

                self._emit_if_changed(
                    event,
                    ServiceUpdatedData(
                        total_programs=snapshot.total_programs,
                        play_index=snapshot.play_index,
                        program_name=snapshot.program_name,
                        ensemble_name=snapshot.ensemble_name,
                        program_type=snapshot.program_type,
                        program_text=snapshot.program_text,
                        signal_quality=snapshot.signal_quality,
                        changed_fields=tuple(sorted(changed_fields)),
                    ),
                )
                return
        except OceanusError:
            # Best-effort enrichment; still emit the base status payload.
            return

        # For flags without resolvable data, do not emit.

    def _emit_if_changed(self, event: OceanusEvent, payload: object) -> None:
        if self._last_event_payload.get(event) == payload:
            return
        self._last_event_payload[event] = payload
        self._emitter.emit(event, payload)

    def _collect_service_metadata(self) -> dict[str, object]:
        metadata: dict[str, object] = {}

        try:
            metadata["total_programs"] = self._stream.total_programs()
        except OceanusError:
            pass

        play_index: int | None = None
        try:
            play_index = self._stream.play_index()
            metadata["play_index"] = play_index
        except OceanusError:
            pass

        if play_index is not None:
            try:
                metadata["program_name"] = self._stream.program_name(
                    play_index,
                    variant=ProgramNameVariant.LONG,
                )
            except OceanusError:
                pass

            try:
                metadata["ensemble_name"] = self._stream.ensemble_name(
                    play_index,
                    variant=ProgramNameVariant.LONG,
                )
            except OceanusError:
                pass

            try:
                metadata["program_type"] = self._stream.program_type(play_index)
            except OceanusError:
                pass

        try:
            metadata["program_text"] = self._stream.program_text()
        except OceanusError:
            pass

        try:
            metadata["signal_quality"] = self._stream.signal_quality()
        except OceanusError:
            pass

        return metadata

    def _compute_changed_service_fields(self, metadata: dict[str, object]) -> list[str]:
        changed = [
            key
            for key, value in metadata.items()
            if self._last_service_metadata.get(key) != value
        ]
        removed = [
            key for key in self._last_service_metadata.keys() if key not in metadata
        ]
        return changed + removed


# ───────────────────────────── Public client ────────────────────────────── #


class OceanusClient:
    """High-level client for the Oceanus DAB module.

    Provides grouped sub-APIs (``system``, ``stream``, ``gpio``, ``antenna``),
    a background event-polling loop, and a pub/sub interface for device events.

    Usage::

        client = OceanusClient("COM5")

        @client.on(OceanusEvent.STATUS_CHANGED)
        def on_status(status):
            print(f"Status → {status.status.name}")

        with client:
            client.initialize()
            version = client.system.module_version()
            client.stream.play(Mode.DAB, 0)
            time.sleep(30)

    Commands can safely be issued from any thread at any time; the transport
    layer serialises them internally.
    """

    def __init__(
        self,
        port: str,
        *,
        settings: SerialSettings | None = None,
        poll_interval: float = 0.5,
    ) -> None:
        self._transport = OceanusTransport(port, settings)
        self._emitter = EventEmitter()

        self.system = SystemAPI(self._exchange)
        self.stream = StreamAPI(self._exchange)
        self.gpio = GpioAPI(self._exchange)
        self.antenna = AntennaAPI(self.gpio)

        self._poller = _EventPoller(self.stream, self._emitter, interval=poll_interval)

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    def connect(self) -> None:
        """Open the serial port."""
        self._transport.connect()

    def disconnect(self) -> None:
        """Stop the event poller and close the serial port."""
        self._poller.stop()
        self._transport.disconnect()

    def __enter__(self) -> OceanusClient:
        self.connect()
        return self

    def __exit__(self, *_) -> None:
        self.disconnect()

    # ------------------------------------------------------------------ #
    # Events
    # ------------------------------------------------------------------ #

    def on(
        self, event: OceanusEvent, callback: Callback | None = None
    ) -> Any:
        """Register *callback* for *event*.

        Can be used as a direct call or as a decorator::

            # direct
            client.on(OceanusEvent.STATUS_CHANGED, my_fn)

            # decorator
            @client.on(OceanusEvent.STATUS_CHANGED)
            def my_fn(data): ...
        """
        if callback is not None:
            self._emitter.on(event, callback)
            return callback

        def decorator(fn: Callback) -> Callback:
            self._emitter.on(event, fn)
            return fn

        return decorator

    def off(self, event: OceanusEvent, callback: Callback) -> None:
        """Deregister a previously registered callback."""
        self._emitter.off(event, callback)

    # ------------------------------------------------------------------ #
    # Initialisation
    # ------------------------------------------------------------------ #

    def initialize(self) -> None:
        """Perform device startup sequence then start the event-polling loop."""
        self._transport.reset_buffers()
        self._transport.apply_startup_line_sequence()
        time.sleep(0.8)

        if self.system.is_ready():
            self._poller.start()
            return

        raise InitializationError("Failed to get system ready")

    # ------------------------------------------------------------------ #
    # Internal
    # ------------------------------------------------------------------ #

    def _exchange(
        self,
        command_type: CommandType,
        command_id: int,
        payload: bytes = b"",
    ) -> ProtocolMessage:
        return self._transport.exchange(command_type, command_id, payload)
