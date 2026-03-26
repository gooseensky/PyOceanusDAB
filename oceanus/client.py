from __future__ import annotations

from dataclasses import replace
import logging
import threading
import time
from typing import Any, Callable, TypeAlias

from oceanus.events import Callback, EventEmitter, OceanusEvent
from oceanus.events import (
    DlsCommandChangedData,
    FrequencyChangedData,
    MotDebugData,
    MotDataGroupChunk,
    MotObjectData,
    ProgramNameChangedData,
    ProgramTextChangedData,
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
    MotCommand,
    ModuleVersion,
    NakError,
    PlayingStatus,
    ProtocolMessage,
    ProgramNameVariant,
    ProgramType,
    SearchDirection,
    StreamCommand,
    SystemCommand,
)
from oceanus.transport import OceanusTransport, SerialSettings

logger = logging.getLogger(__name__)

ExchangeFn: TypeAlias = Callable[..., ProtocolMessage]
FM_METADATA_INDEX = -1

# ETSI DAB Band III channel mapping: (index, channel label, center frequency kHz).
_DAB_BAND_III_CHANNELS: tuple[tuple[int, str, int], ...] = (
    (0, "5A", 174928),
    (1, "5B", 176640),
    (2, "5C", 178352),
    (3, "5D", 180064),
    (4, "6A", 181936),
    (5, "6B", 183648),
    (6, "6C", 185360),
    (7, "6D", 187072),
    (8, "7A", 188928),
    (9, "7B", 190640),
    (10, "7C", 192352),
    (11, "7D", 194064),
    (12, "8A", 195936),
    (13, "8B", 197648),
    (14, "8C", 199360),
    (15, "8D", 201072),
    (16, "9A", 202928),
    (17, "9B", 204640),
    (18, "9C", 206352),
    (19, "9D", 208064),
    (20, "10A", 209936),
    (21, "10N", 210096),
    (22, "10B", 211648),
    (23, "10C", 213360),
    (24, "10D", 215072),
    (25, "11A", 216928),
    (26, "11N", 217088),
    (27, "11B", 218640),
    (28, "11C", 220352),
    (29, "11D", 222064),
    (30, "12A", 223936),
    (31, "12N", 224096),
    (32, "12B", 225648),
    (33, "12C", 227360),
    (34, "12D", 229072),
    (35, "13A", 230784),
    (36, "13B", 232496),
    (37, "13C", 234208),
    (38, "13D", 235776),
    (39, "13E", 237488),
    (40, "13F", 239200),
)

_DAB_BAND_III_FREQUENCY_KHZ_BY_INDEX: dict[int, int] = {
    index: frequency_khz for index, _channel, frequency_khz in _DAB_BAND_III_CHANNELS
}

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


def _is_no_support_fw_error(exc: Exception) -> bool:
    text = str(exc)
    return "NO_SUPPORT_FW" in text or "0xfb" in text.lower()


def _is_fm_play_index(play_index: int) -> bool:
    return 64000 <= play_index <= 108000


def _parse_mot_chunk(payload: bytes) -> MotDataGroupChunk | None:
    # Oceanus MOT packet wrapper, per tuner spec:
    #   type 0: Data Group data only
    #   type 1: additional information + partial Data Group data
    #   type 2: last part of Data Group data only
    #   type 3: additional information + complete Data Group data
    # Additional information is:
    #   [TotalLength(2)][UserAppType(2)][DGFlag+DSCTy(1)]
    # The MSC data group then begins immediately afterwards.
    if len(payload) >= 2 and payload[0] in (0, 1, 2, 3):
        header_type = payload[0]
        total_length: int | None = None
        user_app_type = 0
        data_group_type = 0

        if header_type in (1, 3):
            if len(payload) < 7:
                return None
            total_length = int.from_bytes(payload[1:3], "big")
            user_app_type = int.from_bytes(payload[3:5], "big")
            data_group_data = payload[6:]
            if data_group_data:
                data_group_type = data_group_data[0] & 0x0F
        else:
            data_group_data = payload[1:]
        
        return MotDataGroupChunk(
            data_group_type=data_group_type,
            segment_index=0,
            is_last_segment=False,
            transport_id=user_app_type,
            serial_index=0,
            is_last_serial=header_type in (2, 3),
            data=data_group_data,
            packet_mode=True,
            wrapper_type=header_type,
            wrapper_total_length=total_length,
        )

    # Legacy direct layout:
    # [DataGroupType][SegmentNumber(2)][TransportID(2)][Serial][Data...]
    if len(payload) >= 6 and payload[0] in (3, 4, 5):
        data_group_type = payload[0]
        segment_raw = int.from_bytes(payload[1:3], "big")
        transport_id = int.from_bytes(payload[3:5], "big")
        serial_raw = payload[5]
        return MotDataGroupChunk(
            data_group_type=data_group_type,
            segment_index=segment_raw & 0x7FFF,
            is_last_segment=bool(segment_raw & 0x8000),
            transport_id=transport_id,
            serial_index=serial_raw & 0x7F,
            is_last_serial=bool(serial_raw & 0x80),
            data=payload[6:],
            packet_mode=False,
        )

    return None


def _parse_msc_data_group(data_group: bytes) -> MotDataGroupChunk | None:
    # EN 301 234 MOT MSC data group structure:
    # Data Group Header, Session Header, Segmentation Header, Segment, CRC.
    if len(data_group) < 9:
        return None

    offset = 0

    header0 = data_group[offset]
    extension_flag = bool(header0 & 0x80)
    crc_flag = bool(header0 & 0x40)
    segment_flag = bool(header0 & 0x20)
    user_access_flag = bool(header0 & 0x10)
    data_group_type = header0 & 0x0F
    offset += 2

    if extension_flag:
        if len(data_group) < offset + 2:
            return None
        offset += 2

    if not crc_flag or not segment_flag or not user_access_flag:
        return None
    if data_group_type not in (3, 4, 5):
        return None

    if len(data_group) < offset + 3:
        return None
    session0 = data_group[offset]
    last_segment = bool(session0 & 0x80)
    segment_index = ((session0 & 0x7F) << 8) | data_group[offset + 1]
    transport_id_flag = bool(data_group[offset + 2] & 0x10)
    length_indicator = data_group[offset + 2] & 0x0F
    offset += 3

    if not transport_id_flag or length_indicator < 2:
        return None
    if len(data_group) < offset + length_indicator:
        return None

    transport_id = int.from_bytes(data_group[offset : offset + 2], "big")
    offset += length_indicator

    if len(data_group) < offset + 2:
        return None
    segment_size = ((data_group[offset] & 0x1F) << 8) | data_group[offset + 1]
    offset += 2

    if len(data_group) < offset + segment_size + 2:
        return None
    if segment_size != len(data_group) - offset - 2:
        return None

    return MotDataGroupChunk(
        data_group_type=data_group_type,
        segment_index=segment_index,
        is_last_segment=last_segment,
        transport_id=transport_id,
        serial_index=0,
        is_last_serial=True,
        data=data_group[offset : offset + segment_size],
        packet_mode=False,
    )


def _crc16_ccitt_false(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


# ─────────────────────────────── Sub-APIs ───────────────────────────────── #


class SystemAPI:
    def __init__(self, exchange: ExchangeFn) -> None:
        self._exchange = exchange

    def is_ready(self) -> bool:
        reply = self._exchange(CommandType.SYSTEM, SystemCommand.GET_SYS_READY)
        return reply.command_type == AckType.ACK and reply.command_id == AckCommand.ACK

    def reset(self, mode: int = 0) -> None:
        if mode not in (0, 1, 2):
            raise ValueError("reset mode must be 0 (reboot), 1 (clear database + reboot), or 2 (clear database)")
        _ensure_ack(self._exchange(CommandType.SYSTEM, SystemCommand.RESET, bytes([mode])))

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

    def search(self, direction: SearchDirection | int = SearchDirection.FORWARD) -> None:
        try:
            search_direction = SearchDirection(direction)
        except ValueError as exc:
            raise ValueError("direction must be SearchDirection.BACKWARD or SearchDirection.FORWARD") from exc
        _ensure_ack(
            self._exchange(
                CommandType.STREAM,
                StreamCommand.SEARCH,
                bytes([search_direction]),
            )
        )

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

    def sampling_rate(self) -> int:
        payload = _expect_reply(
            self._exchange(CommandType.STREAM, StreamCommand.GET_SAMPLING_RATE),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_SAMPLING_RATE,
            payload_size=1,
        )
        return StreamSamplingRate(payload[0]).hz

    def set_volume(self, volume: int) -> None:
        if not 0 <= volume <= 16:
            raise ValueError("volume must be in range 0..16")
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

    def service_name(self, station_index: int) -> str:
        request_payload = (
            b"" if station_index is None else station_index.to_bytes(4, "big", signed=True)
        )
        data = _expect_reply(
            self._exchange(CommandType.STREAM, StreamCommand.GET_SERVICE_NAME, request_payload),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_SERVICE_NAME,
        )
        if not data:
            raise UnexpectedResponseError("Service name payload is empty")
        return _decode_utf16be(data)

    def signal_quality(self) -> int:
        payload = _expect_reply(
            self._exchange(CommandType.STREAM, StreamCommand.GET_SIGNAL_QUALITY),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_SIGNAL_QUALITY,
            payload_size=1,
        )
        return payload[0]

    def get_dls(self) -> DlsCommandChangedData:
        data = _expect_reply(
            self._exchange(CommandType.STREAM, StreamCommand.GET_DLS_CMD),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_DLS_CMD,
        )
        if not data:
            raise UnexpectedResponseError("DLS command payload is empty")

        command = data[0]
        payload = data[1:]

        # DLS payloads can be UTF-16 text or MOT binary blocks depending on
        # the command. Keep the raw bytes always and expose decoded text when safe.
        text: str | None = None
        if payload and len(payload) % 2 == 0:
            try:
                text = _decode_utf16be(payload)
            except Exception:
                text = None

        # Support both payload styles:
        # 1) [dls_cmd][mot_group...]
        # 2) [mot_group...] directly
        mot_chunk = _parse_mot_chunk(payload) or _parse_mot_chunk(data)
        is_mot = mot_chunk is not None

        return DlsCommandChangedData(
            command=command,
            payload=payload,
            raw=data,
            text=text,
            is_mot=is_mot,
            mot_chunk=mot_chunk,
        )

    def get_rds_pi(self) -> int:
        payload = _expect_reply(
            self._exchange(CommandType.STREAM, StreamCommand.GET_RDS_PI_CODE),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_RDS_PI_CODE,
            payload_size=2,
        )
        return int.from_bytes(payload, "big")

    def get_dab_program_frequency(self, station_index: int | None = None) -> int:
        request_payload = (
            b"" if station_index is None else station_index.to_bytes(4, "big", signed=True)
        )

        payload = _expect_reply(
            self._exchange(CommandType.STREAM, StreamCommand.GET_DAB_FREQUENCY, request_payload),
            command_type=CommandType.STREAM,
            command_id=StreamCommand.GET_DAB_FREQUENCY,
            payload_size=1,
        )
        dab_channel_index = payload[0]
        frequency_khz = _DAB_BAND_III_FREQUENCY_KHZ_BY_INDEX.get(dab_channel_index)
        if frequency_khz is None:
            raise UnexpectedResponseError(
                f"Unknown DAB frequency index: {dab_channel_index}"
            )
        return frequency_khz


class GpioAPI:
    def __init__(self, exchange: ExchangeFn) -> None:
        self._exchange = exchange

    @staticmethod
    def _validate_pin(pin: int) -> int:
        if not (0 <= pin <= 0xFF):
            raise ValueError("GPIO pin index must be in range 0..255")
        return pin

    def set_function(
        self,
        pin: int,
        function: GpioPinFunction,
        drive_strength: GpioDriveStrength,
    ) -> None:
        self._validate_pin(pin)
        _ensure_ack(
            self._exchange(
                CommandType.GPIO,
                GpioCommand.SET_FUNCTION,
                bytes([pin & 0xFF, function, drive_strength]),
            )
        )

    def set_level(self, pin: int, level: int | GpioLevel) -> None:
        self._validate_pin(pin)
        _ensure_ack(
            self._exchange(
                CommandType.GPIO,
                GpioCommand.SET_LEVEL,
                bytes([pin & 0xFF, level & 0xFF]),
            )
        )

    def get_level(self, pin: int) -> int:
        self._validate_pin(pin)
        payload = _expect_reply(
            self._exchange(CommandType.GPIO, GpioCommand.GET_LEVEL, bytes([pin & 0xFF])),
            command_type=CommandType.GPIO,
            command_id=GpioCommand.GET_LEVEL,
            payload_size=1,
        )
        return payload[0]

    def configure_i2s_master(
        self,
        *,
        data_pin: int,
        lrclk_pin: int,
        bclk_pin: int,
        sclk_pin: int | None = None,
        drive_strength: GpioDriveStrength = GpioDriveStrength.MA_8,
    ) -> None:
        """Configure GPIO mux for the board's I2S output path.

        The DAB board outputs audio data and all clocks (BCLK, LRCLK, optionally
        SCLK). Use this when the receiving device (for example Raspberry Pi with
        ``dtoverlay=i2s-slave``) acts as the I2S slave.
        """
        pins = [data_pin, lrclk_pin, bclk_pin]
        if sclk_pin is not None:
            pins.append(sclk_pin)
        if len(set(pins)) != len(pins):
            raise ValueError("I2S GPIO pin indexes must be unique")

        self.set_function(data_pin, GpioPinFunction.I2S_DATA_OUT, drive_strength)
        self.set_function(lrclk_pin, GpioPinFunction.I2S_LRCLK_OUT, drive_strength)
        self.set_function(bclk_pin, GpioPinFunction.I2S_BCLK_OUT, drive_strength)
        if sclk_pin is not None:
            self.set_function(sclk_pin, GpioPinFunction.I2S_SSCLK_OUT, drive_strength)


class AntennaAPI:
    def __init__(self, gpio: GpioAPI) -> None:
        self._gpio = gpio

    def set_mode(self, mode: Mode) -> None:
        level = GpioLevel.LOW if mode == Mode.DAB else GpioLevel.HIGH
        self._gpio.set_level(ANTENNA_PIN, level)


class MotAPI:
    # MOT Slideshow (SLS) application type ID
    _MOT_SLS_APP_TYPE = 0x0002

    def __init__(self, exchange: ExchangeFn) -> None:
        self._exchange = exchange
        self._unsupported_fw = False
        self._last_service_app_types: tuple[int, ...] = ()
        self._selected_user_app_type: int | None = None
        self._user_app_type_configured = False

    def service_application_types(self) -> tuple[int, ...]:
        if self._unsupported_fw:
            self._last_service_app_types = ()
            return ()

        try:
            payload = _expect_reply(
                self._exchange(CommandType.MOT, MotCommand.GET_SERVICE_APPLICATION_TYPE),
                command_type=CommandType.MOT,
                command_id=MotCommand.GET_SERVICE_APPLICATION_TYPE,
            )
        except CommandRejectedError as exc:
            if _is_no_support_fw_error(exc):
                self._unsupported_fw = True
                self._last_service_app_types = ()
                return ()
            raise

        if not payload:
            self._last_service_app_types = ()
            return ()

        # Service application type values are 16-bit IDs.
        if len(payload) % 2 != 0:
            self._last_service_app_types = (payload[0],)
            return self._last_service_app_types

        self._last_service_app_types = tuple(
            int.from_bytes(payload[i : i + 2], "big") for i in range(0, len(payload), 2)
        )
        return self._last_service_app_types

    @property
    def selected_user_app_type(self) -> int | None:
        return self._selected_user_app_type

    @property
    def last_service_app_types(self) -> tuple[int, ...]:
        return self._last_service_app_types

    def reset_user_app_type(self) -> None:
        self._last_service_app_types = ()
        self._selected_user_app_type = None
        self._user_app_type_configured = False

    def set_user_app_type(self, app_type: int) -> bool:
        if self._unsupported_fw:
            return False
        if not (0 <= app_type <= 0xFFFF):
            raise ValueError("MOT user app type must be in range 0..0xFFFF")

        try:
            _ensure_ack(
                self._exchange(
                    CommandType.MOT,
                    MotCommand.SET_USER_APP_TYPE,
                    app_type.to_bytes(2, "big"),
                )
            )
        except CommandRejectedError as exc:
            if _is_no_support_fw_error(exc):
                self._unsupported_fw = True
                return False
            raise

        self._selected_user_app_type = app_type
        self._user_app_type_configured = True
        return True

    def ensure_user_app_type(self) -> bool:
        if self._unsupported_fw:
            return False
        if self._user_app_type_configured:
            return True

        # Always use SLS (Slideshow) application type
        return self.set_user_app_type(self._MOT_SLS_APP_TYPE)

    def cycle_user_app_type(self) -> int | None:
        # Disabled: always use SLS (Slideshow) only
        return None

    def get_mot_data(self) -> tuple[MotDataGroupChunk, bytes]:
        """Read one MOT data-group fragment from the dedicated MOT command path."""
        if not self.ensure_user_app_type():
            raise CommandRejectedError("MOT user app type is not configured")

        payload = _expect_reply(
            self._exchange(CommandType.MOT, MotCommand.GET_MOT_DATA),
            command_type=CommandType.MOT,
            command_id=MotCommand.GET_MOT_DATA,
        )
        if not payload:
            raise UnexpectedResponseError("MOT data payload is empty")

        chunk = _parse_mot_chunk(payload)
        if chunk is None:
            raise UnexpectedResponseError("Unexpected MOT payload layout")

        return chunk, payload

    def packet_raw_length(self) -> int | None:
        if self._unsupported_fw:
            return None

        try:
            payload = _expect_reply(
                self._exchange(CommandType.MOT, MotCommand.GET_PACKET_RAW_LENGTH),
                command_type=CommandType.MOT,
                command_id=MotCommand.GET_PACKET_RAW_LENGTH,
            )
        except CommandRejectedError as exc:
            if _is_no_support_fw_error(exc) or "NO_DATA" in str(exc):
                return None
            raise

        if not payload:
            return None
        return int.from_bytes(payload, "big")


class _MotObjectBuilder:
    def __init__(self) -> None:
        self.header_segments: dict[int, bytes] = {}
        self.body_segments: dict[int, bytes] = {}
        self.header_last_index: int | None = None
        self.body_last_index: int | None = None
        self.body_data_group_type: int | None = None


class _MotAssembler:
    def __init__(self) -> None:
        self._partial_groups: dict[tuple[int, int, int], dict[int, bytes]] = {}
        self._partial_group_first_serial: dict[tuple[int, int, int], int] = {}
        self._partial_group_last_serial: dict[tuple[int, int, int], int] = {}
        self._objects: dict[int, _MotObjectBuilder] = {}
        self._oceanus_group: bytearray | None = None
        self._oceanus_expected_length: int | None = None
        self._oceanus_user_app_type: int | None = None

    def _active_transport_id(self, fallback: int) -> int:
        if self._oceanus_user_app_type is not None:
            return self._oceanus_user_app_type
        return fallback

    def feed(self, chunk: MotDataGroupChunk) -> tuple[MotObjectData | None, MotDebugData]:
        if chunk.packet_mode:
            assembled_data = self._accept_oceanus_wrapper(chunk)
            if assembled_data is None:
                return None, self._build_debug(
                    transport_id=self._active_transport_id(chunk.transport_id),
                    waiting_for_last_serial=not chunk.is_last_serial,
                )

            parsed_chunk = _parse_msc_data_group(assembled_data)
            if parsed_chunk is None:
                return None, self._build_debug(
                    transport_id=self._active_transport_id(chunk.transport_id),
                    group_complete=True,
                )

            data_wo_crc = assembled_data[:-2]
            received_crc = int.from_bytes(assembled_data[-2:], "big")
            computed_crc = _crc16_ccitt_false(data_wo_crc)
            expected_crc = (~computed_crc) & 0xFFFF
            crc_ok = expected_crc == received_crc

            if not crc_ok:
                logger.debug(
                    "Oceanus MOT CRC mismatch (computed=%#06x received=%#06x)",
                    expected_crc,
                    received_crc,
                )

            mot_object, state = self._accept_segment(
                data_group_type=parsed_chunk.data_group_type,
                segment_index=parsed_chunk.segment_index,
                is_last_segment=parsed_chunk.is_last_segment,
                transport_id=parsed_chunk.transport_id,
                data=parsed_chunk.data,
            )
            if mot_object is not None:
                self._objects.pop(parsed_chunk.transport_id, None)

            return mot_object, self._build_debug(
                transport_id=parsed_chunk.transport_id,
                data_group_type=parsed_chunk.data_group_type,
                group_complete=True,
                crc_ok=crc_ok,
                computed_crc=expected_crc,
                received_crc=received_crc,
                state=state,
                object_ready=mot_object is not None,
            )
        else:
            key = (chunk.data_group_type, chunk.segment_index, chunk.transport_id)
        parts = self._partial_groups.setdefault(key, {})
        parts[chunk.serial_index] = chunk.data
        first_serial = self._partial_group_first_serial.get(key)
        if first_serial is None or chunk.serial_index < first_serial:
            self._partial_group_first_serial[key] = chunk.serial_index

        if chunk.is_last_serial:
            self._partial_group_last_serial[key] = chunk.serial_index

        first_serial = self._partial_group_first_serial.get(key)
        last_serial = self._partial_group_last_serial.get(key)
        if first_serial is None or last_serial is None:
            return None, self._build_debug(
                transport_id=chunk.transport_id,
                waiting_for_last_serial=True,
            )

        missing_serial_indexes = tuple(
            idx for idx in range(first_serial, last_serial + 1) if idx not in parts
        )
        if missing_serial_indexes:
            return None, self._build_debug(
                transport_id=chunk.transport_id,
                last_serial_index=last_serial,
                missing_serial_indexes=missing_serial_indexes,
            )

        assembled_data = b"".join(parts[idx] for idx in range(first_serial, last_serial + 1))
        self._partial_groups.pop(key, None)
        self._partial_group_first_serial.pop(key, None)
        self._partial_group_last_serial.pop(key, None)

        if len(assembled_data) < 2:
            return None, self._build_debug(
                transport_id=chunk.transport_id,
                data_group_type=chunk.data_group_type,
                group_complete=True,
                last_serial_index=last_serial,
                crc_ok=False,
            )
        
        data_wo_crc = assembled_data[:-2]
        received_crc = int.from_bytes(assembled_data[-2:], "big")
        computed_crc = _crc16_ccitt_false(data_wo_crc)
        expected_crc = (~computed_crc) & 0xFFFF
        crc_ok = expected_crc == received_crc
        if not crc_ok:
            logger.debug(
                "Drop MOT data group due to CRC mismatch (computed=%#06x received=%#06x)",
                expected_crc,
                received_crc,
            )
            return None, self._build_debug(
                transport_id=chunk.transport_id,
                data_group_type=chunk.data_group_type,
                group_complete=True,
                last_serial_index=last_serial,
                crc_ok=False,
                computed_crc=expected_crc,
                received_crc=received_crc,
            )

        parsed_chunk = chunk
        segment_data = data_wo_crc
        if chunk.packet_mode:
            parsed_chunk = _parse_msc_data_group(assembled_data)
            if parsed_chunk is None:
                return None, self._build_debug(
                    transport_id=chunk.transport_id,
                    data_group_type=chunk.data_group_type,
                    group_complete=True,
                    last_serial_index=last_serial,
                    crc_ok=True,
                    computed_crc=expected_crc,
                    received_crc=received_crc,
                )
            segment_data = parsed_chunk.data

        mot_object, state = self._accept_segment(
            data_group_type=parsed_chunk.data_group_type,
            segment_index=parsed_chunk.segment_index,
            is_last_segment=parsed_chunk.is_last_segment,
            transport_id=parsed_chunk.transport_id,
            data=segment_data,
        )
        if mot_object is not None:
            self._objects.pop(parsed_chunk.transport_id, None)

        return mot_object, self._build_debug(
            transport_id=parsed_chunk.transport_id,
            data_group_type=parsed_chunk.data_group_type,
            group_complete=True,
            last_serial_index=last_serial,
            crc_ok=crc_ok,
            computed_crc=expected_crc,
            received_crc=received_crc,
            state=state,
            object_ready=mot_object is not None,
        )

    def _accept_oceanus_wrapper(self, chunk: MotDataGroupChunk) -> bytes | None:
        wrapper_type = chunk.wrapper_type
        if wrapper_type is None:
            return None

        if wrapper_type in (1, 3):
            total_length = chunk.wrapper_total_length
            if total_length is None or total_length < 5:
                self._oceanus_group = None
                self._oceanus_expected_length = None
                self._oceanus_user_app_type = None
                return None

            # Total length includes: TotalLength(2) + UserAppType(2) + Flag(1) + DataGroup.
            expected_data_group_length = total_length - 5
            self._oceanus_group = bytearray(chunk.data)
            self._oceanus_expected_length = expected_data_group_length
            self._oceanus_user_app_type = chunk.transport_id

            if wrapper_type == 3 or len(self._oceanus_group) >= expected_data_group_length:
                result = bytes(self._oceanus_group[:expected_data_group_length])
                self._oceanus_group = None
                self._oceanus_expected_length = None
                self._oceanus_user_app_type = None
                return result
            return None

        if wrapper_type in (0, 2):
            if self._oceanus_group is None or self._oceanus_expected_length is None:
                return None
            self._oceanus_group.extend(chunk.data)
            if wrapper_type == 2 or len(self._oceanus_group) >= self._oceanus_expected_length:
                result = bytes(self._oceanus_group[: self._oceanus_expected_length])
                self._oceanus_group = None
                self._oceanus_expected_length = None
                self._oceanus_user_app_type = None
                return result

        return None

    def _accept_segment(
        self,
        *,
        data_group_type: int,
        segment_index: int,
        is_last_segment: bool,
        transport_id: int,
        data: bytes,
    ) -> tuple[MotObjectData | None, _MotObjectBuilder]:
        state = self._objects.setdefault(transport_id, _MotObjectBuilder())

        if data_group_type == 3:
            state.header_segments[segment_index] = data
            if is_last_segment:
                state.header_last_index = segment_index
        elif data_group_type in (4, 5):
            state.body_segments[segment_index] = data
            state.body_data_group_type = data_group_type
            if is_last_segment:
                state.body_last_index = segment_index
        else:
            return None, state

        header = self._join_segments(state.header_segments, state.header_last_index)
        body = self._join_segments(state.body_segments, state.body_last_index)
        if header is None or body is None or state.body_data_group_type is None:
            return None, state

        return (
            MotObjectData(
                transport_id=transport_id,
                header_bytes=header,
                body_bytes=body,
                body_data_group_type=state.body_data_group_type,
            ),
            state,
        )

    def _build_debug(
        self,
        *,
        transport_id: int,
        data_group_type: int | None = None,
        waiting_for_last_serial: bool = False,
        last_serial_index: int | None = None,
        missing_serial_indexes: tuple[int, ...] = (),
        group_complete: bool = False,
        crc_ok: bool | None = None,
        computed_crc: int | None = None,
        received_crc: int | None = None,
        state: _MotObjectBuilder | None = None,
        object_ready: bool = False,
    ) -> MotDebugData:
        current_state = state or self._objects.get(transport_id)
        header_segments_collected = 0
        header_last_index = None
        body_segments_collected = 0
        body_last_index = None
        header_complete = False
        body_complete = False

        if current_state is not None:
            header_segments_collected = len(current_state.header_segments)
            header_last_index = current_state.header_last_index
            body_segments_collected = len(current_state.body_segments)
            body_last_index = current_state.body_last_index
            header_complete = self._join_segments(
                current_state.header_segments,
                current_state.header_last_index,
            ) is not None
            body_complete = self._join_segments(
                current_state.body_segments,
                current_state.body_last_index,
            ) is not None

        if object_ready:
            header_complete = True
            body_complete = True

        return MotDebugData(
            object_transport_id=transport_id,
            data_group_type=data_group_type,
            waiting_for_last_serial=waiting_for_last_serial,
            last_serial_index=last_serial_index,
            missing_serial_indexes=missing_serial_indexes,
            group_complete=group_complete,
            crc_ok=crc_ok,
            computed_crc=computed_crc,
            received_crc=received_crc,
            header_segments_collected=header_segments_collected,
            header_last_index=header_last_index,
            body_segments_collected=body_segments_collected,
            body_last_index=body_last_index,
            header_complete=header_complete,
            body_complete=body_complete,
            object_ready=object_ready,
        )

    @staticmethod
    def _join_segments(segments: dict[int, bytes], last_index: int | None) -> bytes | None:
        if last_index is None:
            return None
        if not all(idx in segments for idx in range(last_index + 1)):
            return None
        return b"".join(segments[idx] for idx in range(last_index + 1))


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
        mot: MotAPI,
        emitter: EventEmitter,
        interval: float,
    ) -> None:
        self._stream = stream
        self._mot = mot
        self._emitter = emitter
        self._interval = interval
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._prev_status: PlayingStatus | None = None
        self._last_event_payload: dict[OceanusEvent, object] = {}
        self._last_service_metadata: dict[str, object] = {}
        self._mot_assembler = _MotAssembler()
        self._probe_lock = threading.Lock()
        self._pending_mot_probe_reads = 0
        self._mot_probe_supported = True
        self._mot_probe_unsupported_logged = False
        self._mot_probe_until = 0.0
        self._mot_continuous_poll_interval = 1.0
        self._next_continuous_mot_poll_at = 0.0
        self._last_mot_raw: bytes | None = None
        self._mot_repeat_count = 0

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

    def reset_state(self) -> None:
        self._prev_status = None
        self._last_event_payload.clear()
        self._last_service_metadata.clear()
        self._mot_assembler = _MotAssembler()
        with self._probe_lock:
            self._pending_mot_probe_reads = 0
        self._mot_probe_until = 0.0
        self._next_continuous_mot_poll_at = 0.0
        self._last_mot_raw = None
        self._mot_repeat_count = 0

    def request_mot_probe(self, reads: int = 20, window_seconds: float = 25.0) -> None:
        """Request proactive DLS/MOT reads on upcoming poll cycles.

        This is used to pull slideshow/logo data shortly after tune, instead of
        waiting for a random future DLS change flag.
        """
        if reads <= 0:
            return
        if not self._mot_probe_supported:
            return
        if window_seconds > 0:
            self._mot_probe_until = max(self._mot_probe_until, time.time() + window_seconds)
        with self._probe_lock:
            self._pending_mot_probe_reads = max(self._pending_mot_probe_reads, reads)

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

            resolved_metadata: dict[str, object] = {}

            for flag, event in _FLAG_EVENTS.items():
                if status.event_flags & flag:
                    self._emit_flag_update(flag, event, status, resolved_metadata)

            # Proactively fetch a few DLS/MOT groups after tune to accelerate
            # station image/slide acquisition.
            if self._mot_probe_supported and status.status in (PlayingStatus.PLAYING, PlayingStatus.TUNNING):
                now = time.time()
                if time.time() < self._mot_probe_until:
                    with self._probe_lock:
                        # Keep gentle polling alive during the probe window.
                        self._pending_mot_probe_reads = max(self._pending_mot_probe_reads, 2)
                self._run_pending_mot_probe_reads()
                if time.time() < self._mot_probe_until:
                    self._drain_mot_queue(max_reads=40)

                # Keep polling MOT forever at a low cadence so late slideshow/logo
                # updates are still captured long after tune-time probing ends.
                if now >= self._next_continuous_mot_poll_at:
                    self._drain_mot_queue(max_reads=12)
                    self._next_continuous_mot_poll_at = now + self._mot_continuous_poll_interval

    def _run_pending_mot_probe_reads(self) -> None:
        with self._probe_lock:
            reads = self._pending_mot_probe_reads
            self._pending_mot_probe_reads = 0

        for _ in range(reads):
            if self._stop.is_set():
                return
            self._poll_mot_once()
            # Leave a tiny gap so firmware can prepare the next group chunk.
            if self._stop.wait(0.06):
                return

    def _drain_mot_queue(self, max_reads: int = 24) -> None:
        # Drain pending MOT groups in bursts so short-lived body packets are
        # less likely to be missed between status polling cycles.
        for _ in range(max_reads):
            if self._stop.is_set():
                return
            if not self._poll_mot_once():
                return
            if self._stop.wait(0.02):
                return

    def _poll_mot_once(self) -> bool:
        packet_raw_length: int | None = None
        try:
            packet_raw_length = self._mot.packet_raw_length()
        except OceanusError:
            logger.debug("MOT packet raw length query failed", exc_info=True)

        try:
            chunk, raw = self._mot.get_mot_data()
        except CommandRejectedError as exc:
            if "NO_DATA" in str(exc):
                return False
            if _is_no_support_fw_error(exc):
                self._mot_probe_supported = False
                with self._probe_lock:
                    self._pending_mot_probe_reads = 0
                if not self._mot_probe_unsupported_logged:
                    logger.info("MOT probing disabled: firmware reports NO_SUPPORT_FW")
                    self._mot_probe_unsupported_logged = True
                return False
            logger.debug("MOT query rejected: %s", exc)
            return False
        except OceanusError:
            logger.debug("MOT query failed with OceanusError", exc_info=True)
            return False

        if raw == self._last_mot_raw:
            self._mot_repeat_count += 1
        else:
            self._last_mot_raw = raw
            self._mot_repeat_count = 1

        dls = DlsCommandChangedData(
            command=int(MotCommand.GET_MOT_DATA),
            payload=raw,
            raw=raw,
            text=None,
            is_mot=True,
            mot_chunk=chunk,
        )

        mot_object: MotObjectData | None = None
        if chunk.packet_mode or chunk.data_group_type in (3, 4, 5):
            mot_object, mot_debug = self._mot_assembler.feed(chunk)
        else:
            mot_debug = MotDebugData()
        dls = replace(
            dls,
            mot_object=mot_object,
            mot_debug=replace(
                mot_debug,
                selected_user_app_type=self._mot.selected_user_app_type,
                advertised_user_app_types=self._mot.last_service_app_types,
                packet_raw_length=packet_raw_length,
                raw_payload_size=len(raw),
                raw_payload_prefix_hex=raw[:16].hex(" "),
                repeated_payload_count=self._mot_repeat_count,
            ),
        )

        # DLS/MOT command updates are a transport stream rather than stable
        # state. Always emit them so CLI/debug consumers can observe each
        # collected chunk and final object-ready transition.
        self._emitter.emit(OceanusEvent.DLS_COMMAND_CHANGED, dls)
        return True

    def _poll_dls_once(self) -> bool:
        try:
            dls = self._stream.get_dls()
        except CommandRejectedError as exc:
            # DLS/MOT command frequently returns NO_DATA while waiting for the
            # next group. Treat it as transient and keep probing on later cycles.
            if "NO_DATA" in str(exc):
                return False
            if _is_no_support_fw_error(exc):
                self._mot_probe_supported = False
                with self._probe_lock:
                    self._pending_mot_probe_reads = 0
                if not self._mot_probe_unsupported_logged:
                    logger.info("MOT/DLS probing disabled: firmware reports NO_SUPPORT_FW")
                    self._mot_probe_unsupported_logged = True
                return False
            logger.debug("DLS query rejected: %s", exc)
            return False
        except OceanusError:
            logger.debug("DLS query failed with OceanusError", exc_info=True)
            return False

        mot_object: MotObjectData | None = None
        mot_debug: MotDebugData | None = None
        if dls.mot_chunk is not None:
            if dls.mot_chunk.packet_mode or dls.mot_chunk.data_group_type in (3, 4, 5):
                mot_object, mot_debug = self._mot_assembler.feed(dls.mot_chunk)
            else:
                mot_debug = MotDebugData()
        if mot_object is not None or mot_debug is not None:
            dls = replace(dls, mot_object=mot_object, mot_debug=mot_debug)

        self._emitter.emit(OceanusEvent.DLS_COMMAND_CHANGED, dls)
        return True

    def _emit_flag_update(
        self,
        flag: ChangeEventFlag,
        event: OceanusEvent,
        status: PlaybackStatus,
        resolved_metadata: dict[str, object],
    ) -> None:
        try:
            if flag == ChangeEventFlag.PROGRAM_NAME_CHANGE:
                play_index = self._stream.play_index()
                program_name_index = FM_METADATA_INDEX if _is_fm_play_index(play_index) else play_index
                program_name = self._stream.program_name(
                    program_name_index,
                    variant=ProgramNameVariant.LONG,
                )
                resolved_metadata["play_index"] = play_index
                resolved_metadata["program_name"] = program_name
                self._emit_if_changed(
                    event,
                    ProgramNameChangedData(
                        play_index=play_index,
                        program_name=program_name,
                    ),
                )
                return
            elif flag == ChangeEventFlag.PROGRAM_TEXT_CHANGE:
                program_text = self._stream.program_text()
                resolved_metadata["program_text"] = program_text
                self._emit_if_changed(
                    event,
                    ProgramTextChangedData(program_text=program_text),
                )
                return
            elif flag == ChangeEventFlag.FREQUENCY_CHANGE:
                play_index = resolved_metadata.get("play_index")
                if not isinstance(play_index, int):
                    play_index = self._stream.play_index()
                    resolved_metadata["play_index"] = play_index

                program_name = resolved_metadata.get("program_name")
                if not isinstance(program_name, str):
                    try:
                        program_name_index = FM_METADATA_INDEX if _is_fm_play_index(play_index) else play_index
                        program_name = self._stream.program_name(
                            program_name_index,
                            variant=ProgramNameVariant.LONG,
                        )
                        resolved_metadata["program_name"] = program_name
                    except OceanusError:
                        program_name = None

                try:
                    self._emit_if_changed(
                        event,
                        FrequencyChangedData(play_index=play_index, program_name=program_name),
                    )
                except OceanusError:
                    return
                return
            elif flag == ChangeEventFlag.SERVICE_UPDATE:
                # SERVICE_UPDATE is auto-cleared by GET_PLAY_STATUS. Avoid reading
                # other cancel-commands here (GET_PROGRAM_NAME / GET_PROGRAM_TEXT),
                # otherwise this handler can consume unrelated pending change events.
                # Per the DAB re-configuration flow, refresh current play index,
                # total programs, and program information for the new index.
                metadata: dict[str, object] = dict(resolved_metadata)

                try:
                    metadata["total_programs"] = self._stream.total_programs()
                except OceanusError:
                    pass

                play_index = metadata.get("play_index")
                if not isinstance(play_index, int):
                    play_index = self._stream.play_index()
                    metadata["play_index"] = play_index

                if "program_name" not in metadata:
                    try:
                        program_name_index = FM_METADATA_INDEX if _is_fm_play_index(play_index) else play_index
                        metadata["program_name"] = self._stream.program_name(
                            program_name_index,
                            variant=ProgramNameVariant.LONG,
                        )
                    except OceanusError:
                        pass

                if not _is_fm_play_index(play_index):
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
                        metadata["program_info"] = self._stream.program_info(play_index)
                    except OceanusError:
                        pass

                    try:
                        metadata["service_application_types"] = self._mot.service_application_types()
                    except OceanusError:
                        pass

                changed_fields = self._compute_changed_service_fields(metadata)
                if not changed_fields:
                    return

                self._last_service_metadata = metadata.copy()
                self._emit_if_changed(
                    event,
                    ServiceUpdatedData(
                        total_programs=metadata.get("total_programs"),
                        play_index=metadata.get("play_index"),
                        program_name=metadata.get("program_name"),
                        ensemble_name=metadata.get("ensemble_name"),
                        program_type=metadata.get("program_type"),
                        program_info=metadata.get("program_info"),
                        service_application_types=metadata.get("service_application_types"),
                        program_text=metadata.get("program_text"),
                        signal_quality=metadata.get("signal_quality"),
                        changed_fields=tuple(sorted(changed_fields)),
                    ),
                )
                return
            elif flag == ChangeEventFlag.DLS_COMMAND_CHANGE:
                # DLS command-change should still read DLS path; MOT data is
                # polled independently through the MOT command path.
                self._poll_dls_once()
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
        self.mot = MotAPI(self._exchange)
        self.gpio = GpioAPI(self._exchange)
        self.antenna = AntennaAPI(self.gpio)

        self._poller = _EventPoller(self.stream, self.mot, self._emitter, interval=poll_interval)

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
        self._poller.reset_state()
        self._transport.apply_startup_line_sequence()
        time.sleep(0.8)

        if self.system.is_ready():
            self.stream.set_stereo_mode(True)
            self._poller.start()
            return

        raise InitializationError("Failed to get system ready")

    def reset_system(self, mode: int = 0, wait_seconds: float = 1.5) -> None:
        """Issue SYSTEM_Reset, wait for the module to reboot, then reinitialize."""
        self._poller.stop()
        self._transport.reset_buffers()
        self.system.reset(mode)
        time.sleep(wait_seconds)
        self.initialize()

    def request_mot_probe(self, reads: int = 20, window_seconds: float = 25.0) -> None:
        """Ask the background poller to proactively fetch MOT data.

        Useful after tuning to get station images/slides faster.
        """
        self._poller.request_mot_probe(reads, window_seconds)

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
