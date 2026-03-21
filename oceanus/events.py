from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, Callable, TypeAlias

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
    program_text: str | None = None
    signal_quality: int | None = None
    changed_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class ServiceMetadataSnapshot:
    total_programs: int | None = None
    play_index: int | None = None
    program_name: str | None = None
    ensemble_name: str | None = None
    program_type: int | None = None
    program_text: str | None = None
    signal_quality: int | None = None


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
