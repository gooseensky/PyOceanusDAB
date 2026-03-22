from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, Callable, TypeAlias

from oceanus.models import DabProgramInfo
from oceanus.protocol import PlayingStatus

logger = logging.getLogger(__name__)

Callback: TypeAlias = Callable[[Any], None]


class OceanusEvent(Enum):
    """Events that the Oceanus client can emit to registered callbacks."""

    STATUS_CHANGED = auto()
    """Playback status changed (Playing / Searching / Tunning / Stop)."""

    PROGRAM_NAME_CHANGED = auto()
    """The current program name was updated."""

    PROGRAM_TEXT_CHANGED = auto()
    """DLS / dynamic label segment text was updated."""

    DLS_COMMAND_CHANGED = auto()
    """A DLS command was received."""

    STEREO_MODE_CHANGED = auto()
    """Stereo / mono mode changed."""

    SERVICE_UPDATED = auto()
    """Service list was updated."""

    SORT_CHANGED = auto()
    """Sort order of the program list changed."""

    FREQUENCY_CHANGED = auto()
    """Tuned frequency changed."""

    TIME_CHANGED = auto()
    """DAB time information was updated."""

    SIGNAL_QUALITY_CHANGED = auto()
    """Signal quality value changed."""


@dataclass(frozen=True)
class StatusChangedData:
    status: PlayingStatus


@dataclass(frozen=True)
class ProgramTextChangedData:
    program_text: str


@dataclass(frozen=True)
class MotDataGroupChunk:
    """A MOT MSC data-group fragment returned by STREAM_GET_DLS_CMD.

    Fields map to the MOT command section of the slave-mode spec:
    - data_group_type: 3 for header, 4/5 for body
    - segment_number bit15: last segment flag
    - serial bit7: last serial fragment flag within one data group
    """

    data_group_type: int
    segment_index: int
    is_last_segment: bool
    transport_id: int
    serial_index: int
    is_last_serial: bool
    data: bytes
    packet_mode: bool = False
    wrapper_type: int | None = None
    wrapper_total_length: int | None = None


@dataclass(frozen=True)
class MotObjectData:
    """Assembled MOT object built from header/body segments."""

    transport_id: int
    header_bytes: bytes
    body_bytes: bytes
    body_data_group_type: int


@dataclass(frozen=True)
class MotDebugData:
    selected_user_app_type: int | None = None
    advertised_user_app_types: tuple[int, ...] = ()
    object_transport_id: int | None = None
    data_group_type: int | None = None
    packet_raw_length: int | None = None
    raw_payload_size: int = 0
    raw_payload_prefix_hex: str = ""
    repeated_payload_count: int = 1
    waiting_for_last_serial: bool = False
    last_serial_index: int | None = None
    missing_serial_indexes: tuple[int, ...] = ()
    group_complete: bool = False
    crc_ok: bool | None = None
    computed_crc: int | None = None
    received_crc: int | None = None
    header_segments_collected: int = 0
    header_last_index: int | None = None
    body_segments_collected: int = 0
    body_last_index: int | None = None
    header_complete: bool = False
    body_complete: bool = False
    object_ready: bool = False


@dataclass(frozen=True)
class DlsCommandChangedData:
    """Raw payload returned by STREAM_GET_DLS_CMD (0x43).

    The first byte identifies the DLS sub-command and the remaining bytes carry
    the command payload (text or MOT-related binary data depending on command).
    """

    command: int
    payload: bytes
    raw: bytes
    text: str | None = None
    is_mot: bool = False
    mot_chunk: MotDataGroupChunk | None = None
    mot_object: MotObjectData | None = None
    mot_debug: MotDebugData | None = None


@dataclass(frozen=True)
class ProgramNameChangedData:
    play_index: int | None = None
    program_name: str | None = None


@dataclass(frozen=True)
class FrequencyChangedData:
    play_index: int | None = None
    program_name: str | None = None


@dataclass(frozen=True)
class ServiceUpdatedData:
    total_programs: int | None = None
    play_index: int | None = None
    program_name: str | None = None
    ensemble_name: str | None = None
    program_type: int | None = None
    program_info: DabProgramInfo | None = None
    service_application_types: tuple[int, ...] | None = None
    program_text: str | None = None
    signal_quality: int | None = None
    changed_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class SignalQualityChangedData:
    signal_quality: int


class EventEmitter:
    """Minimal publish/subscribe emitter.

    Callbacks are always invoked synchronously in the caller's thread.
    Exceptions raised inside a callback are logged but never re-raised so
    that a misbehaving handler cannot break the event loop.
    """

    def __init__(self) -> None:
        self._handlers: dict[OceanusEvent, list[Callback]] = {}

    def on(self, event: OceanusEvent, callback: Callback) -> None:
        """Register *callback* to be called whenever *event* is emitted."""
        self._handlers.setdefault(event, []).append(callback)

    def off(self, event: OceanusEvent, callback: Callback) -> None:
        """Remove a previously registered callback (silently ignores unknown handlers)."""
        try:
            self._handlers.get(event, []).remove(callback)
        except ValueError:
            pass

    def emit(self, event: OceanusEvent, data: Any = None) -> None:
        """Dispatch *event* to all registered callbacks, passing *data* as the argument."""
        for cb in list(self._handlers.get(event, [])):
            try:
                cb(data)
            except Exception:
                logger.exception("Unhandled exception in callback for %s", event)
