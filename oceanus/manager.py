"""High-level RadioManager built on top of OceanusClient.

Use this module when you want a simple, user-friendly API and do not need
direct access to the underlying protocol sub-APIs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from oceanus.client import OceanusClient
from oceanus.events import (
    DlsCommandChangedData,
    OceanusEvent,
    ProgramNameChangedData,
    ProgramTextChangedData,
    ServiceUpdatedData,
    SignalQualityChangedData,
    StatusChangedData,
)
from oceanus.exceptions import OceanusError
from oceanus.protocol import Mode, PlayingStatus, ProgramNameVariant
from oceanus.transport import SerialSettings

logger = logging.getLogger(__name__)


# ──────────────────────────────── Public types ───────────────────────────── #


class RadioEvent(str, Enum):
    """Manager-level events emitted by :class:`RadioManager`.

    Because :class:`RadioEvent` extends ``str``, plain string literals work
    as well::

        manager.on("status_changed", my_fn)
        manager.on(RadioEvent.STATUS_CHANGED, my_fn)   # equivalent
    """

    STATUS_CHANGED = "status_changed"
    """Playback status changed.  Payload: :class:`~oceanus.protocol.PlayingStatus`."""

    STATION_CHANGED = "station_changed"
    """Currently tuned station updated (name, ensemble, index).
    Payload: :class:`StationInfo`."""

    PROGRAM_TEXT = "program_text"
    """DLS / dynamic label text updated.  Payload: ``str``."""

    MOT_UPDATED = "mot_updated"
    """MOT payload updated through DLS command channel.
    Payload: :class:`~oceanus.events.DlsCommandChangedData`."""

    SIGNAL_QUALITY = "signal_quality"
    """Signal quality updated.  Payload: ``int`` (0–100)."""

    SCAN_COMPLETE = "scan_complete"
    """Auto-scan finished.  Payload: ``int`` (total stations found).

    This event has no direct protocol equivalent — it is inferred from the
    ``SEARCHING → STOP`` status transition.
    """


@dataclass
class StationInfo:
    """User-friendly station metadata."""

    index: int
    """Program index on the device."""
    name: str
    """Station name (long variant)."""
    ensemble: str
    """DAB ensemble name."""
    program_type: int | None = None
    """Programme type code (matches :class:`~oceanus.protocol.ProgramType`)."""
    signal_quality: int | None = None
    """Signal quality (0–100), if available."""


# ─────────────────────────────── Manager ────────────────────────────────── #


class RadioManager:
    """Friendly wrapper around :class:`~oceanus.client.OceanusClient`.

    Hides low-level protocol details and provides:

    * Plain lifecycle — :meth:`start` / :meth:`stop` / context manager.
    * Simple playback — :meth:`tune`, :meth:`scan`, :meth:`stop_playback`,
      :meth:`set_volume`, :meth:`set_stereo`.
    * Station queries — :meth:`get_station_list`, :meth:`get_station`,
      :meth:`get_program_text`, :meth:`get_signal_quality`.
    * Typed properties — :attr:`current_station`, :attr:`station_count`.
    * Friendly callbacks — register with :meth:`on` / :meth:`off` or as a
      decorator.  Callbacks receive plain values instead of protocol
      dataclasses.

    Example::

        manager = RadioManager("COM5")

        @manager.on(RadioEvent.STATION_CHANGED)
        def on_station(station: StationInfo):
            print(f"Now playing: {station.name} ({station.ensemble})")

        @manager.on(RadioEvent.SCAN_COMPLETE)
        def on_scan_done(total: int):
            print(f"Scan finished — {total} stations found")

        with manager:
            manager.scan()
            input("Press Enter to quit…")
    """

    def __init__(
        self,
        port: str,
        *,
        settings: SerialSettings | None = None,
        poll_interval: float = 0.5,
    ) -> None:
        self._client = OceanusClient(port, settings=settings, poll_interval=poll_interval)
        self._handlers: dict[str, list[Callable]] = {}

        # Internal state updated from events.
        self._current_station: StationInfo | None = None
        self._last_status: PlayingStatus | None = None
        self._station_count: int = 0

        # Wire low-level client events to translated manager callbacks.
        self._client.on(OceanusEvent.STATUS_CHANGED, self._on_status)
        self._client.on(OceanusEvent.PROGRAM_NAME_CHANGED, self._on_program_name)
        self._client.on(OceanusEvent.PROGRAM_TEXT_CHANGED, self._on_program_text)
        self._client.on(OceanusEvent.DLS_COMMAND_CHANGED, self._on_dls_command)
        self._client.on(OceanusEvent.SIGNAL_QUALITY_CHANGED, self._on_signal_quality)
        self._client.on(OceanusEvent.SERVICE_UPDATED, self._on_service_updated)

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    def start(self) -> None:
        """Open the serial connection and start the background event poller."""
        self._client.connect()
        self._client.initialize()

    def stop(self) -> None:
        """Stop the event poller and close the serial connection."""
        self._client.disconnect()

    def __enter__(self) -> RadioManager:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    # ------------------------------------------------------------------ #
    # Advanced access
    # ------------------------------------------------------------------ #

    @property
    def client(self) -> OceanusClient:
        """The underlying :class:`~oceanus.client.OceanusClient`.

        Use this for protocol-level operations not covered by :class:`RadioManager`
        (e.g. FM playback, GPIO, raw event subscription).
        """
        return self._client

    # ------------------------------------------------------------------ #
    # Playback control
    # ------------------------------------------------------------------ #

    def tune(self, index: int) -> None:
        """Tune to a DAB station by program index."""
        self._client.antenna.set_mode(Mode.DAB)
        self._client.mot.reset_user_app_type()
        self._client.stream.play(Mode.DAB, index)
        self._client.request_mot_probe(reads=40, window_seconds=30.0)

    def scan(self, start_index: int = 0, end_index: int = 40) -> None:
        """Start an auto-scan for DAB stations.

        Resets :attr:`current_station` immediately.  A :attr:`~RadioEvent.SCAN_COMPLETE`
        event is emitted once the device transitions from *SEARCHING* back to *STOP*.
        """
        self._current_station = None
        self._client.antenna.set_mode(Mode.DAB)
        self._client.mot.reset_user_app_type()
        self._client.stream.auto_search(start_index, end_index)

    def stop_playback(self) -> None:
        """Stop current playback."""
        self._client.mot.reset_user_app_type()
        self._client.stream.stop()

    def set_volume(self, volume: int) -> None:
        """Set playback volume (0–255)."""
        self._client.stream.set_volume(volume)

    def set_stereo(self, enabled: bool) -> None:
        """Enable or disable stereo mode."""
        self._client.stream.set_stereo_mode(enabled)

    # ------------------------------------------------------------------ #
    # State / queries
    # ------------------------------------------------------------------ #

    @property
    def station_count(self) -> int:
        """Total number of stored stations as last reported by the device."""
        return self._station_count

    @property
    def current_station(self) -> StationInfo | None:
        """Currently tuned station, or ``None`` when not playing."""
        return self._current_station

    def get_station_list(self) -> list[StationInfo]:
        """Fetch the full station list from the device.

        Makes two requests per station (name + ensemble).
        Returns an empty list if the device is unavailable.
        """
        try:
            count = self._client.stream.total_programs()
        except OceanusError:
            return []

        stations: list[StationInfo] = []
        for i in range(count):
            try:
                name = self._client.stream.program_name(i, ProgramNameVariant.LONG)
            except OceanusError:
                name = "<unnamed>"
            try:
                ensemble = self._client.stream.ensemble_name(i, ProgramNameVariant.LONG)
            except OceanusError:
                ensemble = ""
            stations.append(StationInfo(index=i, name=name, ensemble=ensemble))
        return stations

    def get_station(self, index: int) -> StationInfo:
        """Fetch metadata for a single station by index."""
        try:
            name = self._client.stream.program_name(index, ProgramNameVariant.LONG)
        except OceanusError:
            name = "<unnamed>"
        try:
            ensemble = self._client.stream.ensemble_name(index, ProgramNameVariant.LONG)
        except OceanusError:
            ensemble = ""
        return StationInfo(index=index, name=name, ensemble=ensemble)

    def get_program_text(self) -> str | None:
        """Return the current DLS / programme text, or ``None`` on error."""
        try:
            return self._client.stream.program_text()
        except OceanusError:
            return None

    def get_signal_quality(self) -> int | None:
        """Return current signal quality (0–100), or ``None`` on error."""
        try:
            return self._client.stream.signal_quality()
        except OceanusError:
            return None

    # ------------------------------------------------------------------ #
    # Callback registration
    # ------------------------------------------------------------------ #

    def on(
        self,
        event: RadioEvent | str,
        callback: Callable | None = None,
    ) -> Any:
        """Register *callback* for *event*.

        Supported events (use :class:`RadioEvent` or the equivalent string):

        ========================  ====================================
        Event                     Callback signature
        ========================  ====================================
        ``"status_changed"``      ``cb(status: PlayingStatus)``
        ``"station_changed"``     ``cb(station: StationInfo)``
        ``"program_text"``        ``cb(text: str)``
        ``"mot_updated"``         ``cb(data: DlsCommandChangedData)``
        ``"signal_quality"``      ``cb(quality: int)``
        ``"scan_complete"``       ``cb(total: int)``
        ========================  ====================================

        Can be used as a direct call or as a decorator::

            manager.on(RadioEvent.STATUS_CHANGED, handler)

            @manager.on(RadioEvent.STATUS_CHANGED)
            def handler(status: PlayingStatus): ...
        """
        key = event.value if isinstance(event, RadioEvent) else str(event)

        if callback is not None:
            self._handlers.setdefault(key, []).append(callback)
            return callback

        def decorator(fn: Callable) -> Callable:
            self._handlers.setdefault(key, []).append(fn)
            return fn

        return decorator

    def off(self, event: RadioEvent | str, callback: Callable) -> None:
        """Remove a previously registered callback."""
        key = event.value if isinstance(event, RadioEvent) else str(event)
        try:
            self._handlers.get(key, []).remove(callback)
        except ValueError:
            pass

    # ------------------------------------------------------------------ #
    # Internal event translation
    # ------------------------------------------------------------------ #

    def _emit(self, event: RadioEvent, data: Any = None) -> None:
        for cb in list(self._handlers.get(event.value, [])):
            try:
                cb(data)
            except Exception:
                logger.exception("Unhandled exception in %s callback", event.value)

    def _on_status(self, data: StatusChangedData) -> None:
        prev = self._last_status
        self._last_status = data.status
        self._emit(RadioEvent.STATUS_CHANGED, data.status)

        # Infer scan completion: SEARCHING → STOP means the scan just finished.
        if prev == PlayingStatus.SEARCHING and data.status == PlayingStatus.STOP:
            self._emit(RadioEvent.SCAN_COMPLETE, self._station_count)

    def _on_program_name(self, data: ProgramNameChangedData) -> None:
        if data.play_index is None or data.program_name is None:
            return
        station = StationInfo(
            index=data.play_index,
            name=data.program_name,
            # Preserve last-known ensemble; it will be corrected by SERVICE_UPDATE.
            ensemble=self._current_station.ensemble if self._current_station else "",
        )
        self._current_station = station
        self._emit(RadioEvent.STATION_CHANGED, station)

    def _on_program_text(self, data: ProgramTextChangedData) -> None:
        self._emit(RadioEvent.PROGRAM_TEXT, data.program_text)

    def _on_dls_command(self, data: DlsCommandChangedData) -> None:
        self._emit(RadioEvent.MOT_UPDATED, data)

    def _on_signal_quality(self, data: SignalQualityChangedData) -> None:
        self._emit(RadioEvent.SIGNAL_QUALITY, data.signal_quality)

    def _on_service_updated(self, data: ServiceUpdatedData) -> None:
        if data.total_programs is not None:
            self._station_count = data.total_programs

        if data.play_index is not None:
            station = StationInfo(
                index=data.play_index,
                name=data.program_name or "<unnamed>",
                ensemble=data.ensemble_name or "",
                program_type=data.program_type,
                signal_quality=data.signal_quality,
            )
            self._current_station = station
            self._emit(RadioEvent.STATION_CHANGED, station)
