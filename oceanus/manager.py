"""High-level RadioManager built on top of OceanusClient.

Use this module when you want a simple, user-friendly API and do not need
direct access to the underlying protocol sub-APIs.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any

from oceanus.client import OceanusClient
from oceanus.events import (
    DlsCommandChangedData,
    FrequencyChangedData,
    OceanusEvent,
    ProgramNameChangedData,
    ProgramTextChangedData,
    ServiceUpdatedData,
    SignalQualityChangedData,
    StatusChangedData,
)
from oceanus.exceptions import CommandRejectedError, OceanusError
from oceanus.protocol import Mode, PlayingStatus, ProgramNameVariant, SearchDirection
from oceanus.transport import SerialSettings

logger = logging.getLogger(__name__)

DEFAULT_FM_FREQUENCY_KHZ = 87500
FM_SCAN_MIN_FREQUENCY_KHZ = 87500
FM_SCAN_MAX_FREQUENCY_KHZ = 108000
FM_MODE_SWITCH_TIMEOUT_SECONDS = 2.0
FM_SEARCH_TIMEOUT_SECONDS = 10.0
FM_MODE_SWITCH_POLL_SECONDS = 0.1
MODE_SWITCH_SETTLE_SECONDS = 0.5
DEFAULT_VOLUME_LEVEL = 16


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
class DabInfo:
    """DAB-specific station metadata."""

    ensemble_name: str
    """Ensemble / multiplex name."""
    service_name: str | None = None
    """Service name (long variant)."""
    service_id: int | None = None
    """DAB service ID (SID)."""
    service_component_id: int | None = None
    """DAB service component ID (SCID)."""
    ensemble_id: int | None = None
    """DAB ensemble ID (EID)."""


@dataclass
class FmInfo:
    """FM-specific station metadata."""

    pi: int | None = None
    """RDS Programme Identification (PI) code."""


@dataclass
class StationInfo:
    """User-friendly station metadata.

    The :attr:`dab` field is populated for DAB stations; :attr:`fm` for FM
    stations.  The common fields are always present regardless of mode.
    """

    index: int
    """Program index on the device."""
    name: str
    """Station name (long variant)."""
    frequency_khz: int | None = None
    """Tuned frequency in kHz (FM) or ``None`` for DAB."""
    program_type: int | None = None
    """Programme type code (matches :class:`~oceanus.protocol.ProgramType`)."""
    dab: DabInfo | None = None
    """DAB-specific details, or ``None`` for FM stations."""
    fm: FmInfo | None = None
    """FM-specific details, or ``None`` for DAB stations."""


# ─────────────────────────────── Manager ────────────────────────────────── #


class RadioManager:
    """Friendly wrapper around :class:`~oceanus.client.OceanusClient`.

    Hides low-level protocol details and provides:

    * Plain lifecycle — :meth:`start` / :meth:`stop` / context manager.
    * Simple playback — :meth:`tune`, :meth:`tune_fm`, :meth:`scan`,
      :meth:`scan_dab`, :meth:`search_fm`, :meth:`stop_playback`,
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
            ensemble = station.dab.ensemble_name if station.dab else ""
            print(f"Now playing: {station.name} ({ensemble})")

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
        fm_station_cache_path: Path | str | None = None,
    ) -> None:
        self._client = OceanusClient(port, settings=settings, poll_interval=poll_interval)
        self._handlers: dict[str, list[Callable]] = {}
        self._fm_cache_path: Path | None = Path(fm_station_cache_path) if fm_station_cache_path else None

        # Internal state updated from events.
        self._current_station: StationInfo | None = None
        self._last_status: PlayingStatus | None = None
        self._station_count: int = 0
        self._active_search_mode: Mode | None = None
        self._current_mode: Mode | None = None
        self._last_fm_frequency_khz: int = DEFAULT_FM_FREQUENCY_KHZ
        self._fm_stations: list[StationInfo] = self._load_fm_station_cache()
        self._volume_level: int = DEFAULT_VOLUME_LEVEL
        self._softmute_restore_volume: int | None = None

        # Wire low-level client events to translated manager callbacks.
        self._client.on(OceanusEvent.STATUS_CHANGED, self._on_status)
        self._client.on(OceanusEvent.FREQUENCY_CHANGED, self._on_frequency_changed)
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
        self._active_search_mode = None
        self._current_mode = None
        self._current_station = None

    def reset_system(self, mode: int = 0) -> None:
        """Reset the module and restore the initialized client state."""
        self._active_search_mode = None
        self._current_mode = None
        self._current_station = None
        self._last_status = None
        self._station_count = 0
        self._fm_stations.clear()
        if self._fm_cache_path is not None and self._fm_cache_path.exists():
            try:
                self._fm_cache_path.unlink()
            except OSError:
                pass
        self._softmute_restore_volume = None
        self._client.reset_system(mode)

    def get_module_version(self) -> str | None:
        try:
            return self._client.system.module_version().name
        except OceanusError:
            return None

    def is_system_ready(self) -> bool:
        try:
            return self._client.system.is_ready()
        except OceanusError:
            return False

    def get_stream_sampling_rate(self) -> int | None:
        try:
            return self._client.stream.sampling_rate()
        except OceanusError:
            return None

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

    def set_mode(self, mode: Mode) -> None:
        """Switch the radio front-end mode without starting playback."""
        self._active_search_mode = None
        self._current_station = None
        self._client.mot.reset_user_app_type()
        self._restore_softmute()
        self._ensure_mode(mode)

    def tune(self, index: int, *, mode: Mode | None = None) -> None:
        """Tune to a station by list index for the selected mode."""
        target_mode = self._resolve_mode(mode)
        if target_mode == Mode.FM:
            station = self.get_station(index, mode=Mode.FM)
            if station.frequency_khz is None:
                raise ValueError(f"FM station {index} does not have a frequency")
            self._play_fm_frequency_khz(station.frequency_khz)
            return

        self._active_search_mode = None
        self._ensure_mode(Mode.DAB)
        self._client.mot.reset_user_app_type()
        self._begin_softmute()
        try:
            self._client.stream.play(Mode.DAB, index)
        except OceanusError:
            self._restore_softmute()
            raise
        self._client.request_mot_probe(reads=40, window_seconds=30.0)

    def scan(
        self,
        start_index: int = 0,
        end_index: int = 40,
        *,
        mode: Mode | None = None,
        forward: bool = True,
    ) -> list[StationInfo] | None:
        """Scan stations for the selected mode."""
        target_mode = self._resolve_mode(mode)
        if target_mode == Mode.FM:
            return self.scan_fm(forward=forward)
        self.scan_dab(start_index, end_index)
        return None

    def scan_dab(self, start_index: int = 0, end_index: int = 40) -> None:
        """Start an auto-scan for DAB stations.

        Resets :attr:`current_station` immediately.  A :attr:`~RadioEvent.SCAN_COMPLETE`
        event is emitted once the device transitions from *SEARCHING* back to *STOP*.
        """
        self._current_station = None
        self._active_search_mode = Mode.DAB
        self._ensure_mode(Mode.DAB)
        self._client.mot.reset_user_app_type()
        self._client.stream.auto_search(start_index, end_index)

    def scan_fm(
        self,
        *,
        forward: bool = True,
        start_frequency_mhz: float = FM_SCAN_MIN_FREQUENCY_KHZ / 1000,
        end_frequency_mhz: float = FM_SCAN_MAX_FREQUENCY_KHZ / 1000,
    ) -> list[StationInfo]:
        """Seek across the FM band and cache all discovered stations."""
        lower_khz = int(round(min(start_frequency_mhz, end_frequency_mhz) * 1000))
        upper_khz = int(round(max(start_frequency_mhz, end_frequency_mhz) * 1000))
        if not (FM_SCAN_MIN_FREQUENCY_KHZ <= lower_khz <= FM_SCAN_MAX_FREQUENCY_KHZ):
            raise ValueError("FM scan start frequency must be between 87.5 and 108.0 MHz")
        if not (FM_SCAN_MIN_FREQUENCY_KHZ <= upper_khz <= FM_SCAN_MAX_FREQUENCY_KHZ):
            raise ValueError("FM scan end frequency must be between 87.5 and 108.0 MHz")

        self._current_station = None
        self._active_search_mode = Mode.FM
        self._client.mot.reset_user_app_type()
        self._ensure_mode(Mode.FM)
        self._fm_stations = []

        found_frequencies: set[int] = set()
        previous_frequency_khz: int | None = None
        seed_frequency_khz = lower_khz if forward else upper_khz
        max_iterations = max(1, ((upper_khz - lower_khz) // 50) + 4)

        for _ in range(max_iterations):
            found_frequency_khz = self._search_fm_once(seed_frequency_khz, forward=forward)
            if found_frequency_khz is None:
                break
            if not (lower_khz <= found_frequency_khz <= upper_khz):
                break
            if found_frequency_khz in found_frequencies:
                break
            if previous_frequency_khz is not None:
                if forward and found_frequency_khz <= previous_frequency_khz:
                    break
                if not forward and found_frequency_khz >= previous_frequency_khz:
                    break

            station = self._build_fm_station(
                found_frequency_khz,
                index=len(self._fm_stations),
            )
            self._fm_stations.append(station)
            self._current_station = station

            found_frequencies.add(found_frequency_khz)
            previous_frequency_khz = found_frequency_khz
            seed_frequency_khz = found_frequency_khz

        self._active_search_mode = None
        self._save_fm_station_cache()
        self._emit(RadioEvent.SCAN_COMPLETE, len(self._fm_stations))
        return list(self._fm_stations)

    def tune_fm(self, frequency_mhz: float) -> None:
        """Tune to an FM frequency in MHz."""
        if not (64.0 <= frequency_mhz <= 108.0):
            raise ValueError("FM frequency must be between 64.0 and 108.0 MHz")

        frequency_khz = int(round(frequency_mhz * 1000))
        self._play_fm_frequency_khz(frequency_khz)

    def search_fm(self, *, forward: bool = True) -> None:
        """Start an FM seek operation in the given direction.

        Per the protocol, FM search is only valid after an FM play command.
        Seed FM playback first, then issue the search command.
        """
        self._current_station = None
        self._active_search_mode = Mode.FM
        self._client.mot.reset_user_app_type()
        self._issue_fm_search(self._seed_fm_frequency_khz(), forward=forward)

    def stop_playback(self) -> None:
        """Stop current playback."""
        self._active_search_mode = None
        self._current_mode = None
        self._client.mot.reset_user_app_type()
        self._restore_softmute()
        self._client.stream.stop()

    @property
    def volume(self) -> int:
        """Current volume level (0–16)."""
        return self._volume_level

    def set_volume(self, volume: int) -> None:
        """Set playback volume (0–16)."""
        self._volume_level = volume
        if self._softmute_restore_volume is not None:
            self._softmute_restore_volume = volume
            return
        self._client.stream.set_volume(volume)

    def set_stereo(self, enabled: bool) -> None:
        """Enable or disable stereo mode."""
        self._client.stream.set_stereo_mode(enabled)

    def _wait_for_fm_playback_state(self) -> None:
        deadline = time.monotonic() + FM_MODE_SWITCH_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            status = self._client.stream.play_status().status
            if status != PlayingStatus.STOP:
                return
            time.sleep(FM_MODE_SWITCH_POLL_SECONDS)

    def _play_fm_frequency_khz(self, frequency_khz: int) -> None:
        self._current_station = None
        self._active_search_mode = None
        self._ensure_mode(Mode.FM)
        self._last_fm_frequency_khz = frequency_khz
        self._client.mot.reset_user_app_type()
        self._begin_softmute()
        try:
            self._client.stream.play(Mode.FM, frequency_khz)
        except OceanusError:
            self._restore_softmute()
            raise

    def _begin_softmute(self) -> None:
        if self._softmute_restore_volume is None:
            self._softmute_restore_volume = self._volume_level
        self._client.stream.set_volume(0)

    def _restore_softmute(self) -> None:
        if self._softmute_restore_volume is None:
            return
        restore_volume = self._softmute_restore_volume
        self._softmute_restore_volume = None
        self._client.stream.set_volume(restore_volume)

    def _seed_fm_frequency_khz(self) -> int:
        if self._current_mode == Mode.FM:
            try:
                play_index = self._client.stream.play_index()
            except OceanusError:
                pass
            else:
                if 64000 <= play_index <= 108000:
                    self._last_fm_frequency_khz = play_index
                    return play_index
        return self._last_fm_frequency_khz

    def _ensure_mode(self, mode: Mode) -> None:
        if self._current_mode == mode:
            return
        self._client.antenna.set_mode(mode)
        self._current_mode = mode
        time.sleep(MODE_SWITCH_SETTLE_SECONDS)

    # ------------------------------------------------------------------ #
    # State / queries
    # ------------------------------------------------------------------ #

    @property
    def station_count(self) -> int:
        """Total number of stations for the current mode."""
        if self._current_mode == Mode.FM:
            return len(self._fm_stations)
        return self._station_count

    @property
    def current_station(self) -> StationInfo | None:
        """Currently tuned station, or ``None`` when not playing."""
        return self._current_station

    def get_station_list(self, *, mode: Mode | None = None) -> list[StationInfo]:
        """Fetch the full station list for the selected mode.

        Makes two requests per station (name + ensemble).
        Returns an empty list if the device is unavailable.
        """
        target_mode = self._resolve_mode(mode)
        if target_mode == Mode.FM:
            return list(self._fm_stations)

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
            try:
                frequency_khz = self._client.stream.get_dab_program_frequency(i)
            except OceanusError:
                frequency_khz = None
            stations.append(StationInfo(index=i, name=name, frequency_khz=frequency_khz, dab=DabInfo(ensemble_name=ensemble)))
        return stations

    def get_station(self, index: int, *, mode: Mode | None = None) -> StationInfo:
        """Fetch metadata for a single station by index."""
        target_mode = self._resolve_mode(mode)
        if target_mode == Mode.FM:
            for station in self._fm_stations:
                if station.index == index:
                    return station
            raise IndexError(f"FM station index out of range: {index}")

        try:
            name = self._client.stream.program_name(index, ProgramNameVariant.LONG)
        except OceanusError:
            name = "<unnamed>"
        try:
            ensemble = self._client.stream.ensemble_name(index, ProgramNameVariant.LONG)
        except OceanusError:
            ensemble = ""
        try:
            prog_info = self._client.stream.program_info(index)
        except OceanusError:
            prog_info = None
        try:
            service_name = self._client.stream.service_name(index)
        except OceanusError:
            service_name = None
        try:
            frequency_khz = self._client.stream.get_dab_program_frequency(index)
        except OceanusError:
            frequency_khz = None
        return StationInfo(
            index=index,
            name=name,
            frequency_khz=frequency_khz,
            dab=DabInfo(
                ensemble_name=ensemble,
                service_name=service_name,
                service_id=prog_info.service_id if prog_info else None,
                service_component_id=prog_info.service_component_id if prog_info else None,
                ensemble_id=prog_info.ensemble_id if prog_info else None,
            ),
        )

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

        if (
            self._softmute_restore_volume is not None
            and data.status not in (PlayingStatus.SEARCHING, PlayingStatus.TUNNING)
        ):
            self._restore_softmute()

        self._emit(RadioEvent.STATUS_CHANGED, data.status)

        # Infer DAB scan completion once the device leaves SEARCHING.
        # Per the protocol, DAB auto-search can transition to TUNNING first
        # when it auto-plays program index 0 after a successful scan.
        if (
            prev == PlayingStatus.SEARCHING
            and data.status != PlayingStatus.SEARCHING
            and self._active_search_mode == Mode.DAB
        ):
            self._emit(RadioEvent.SCAN_COMPLETE, self._station_count)
        if prev == PlayingStatus.SEARCHING and data.status != PlayingStatus.SEARCHING:
            self._active_search_mode = None

    def _on_frequency_changed(self, data: FrequencyChangedData) -> None:
        if data.play_index is None or not self._is_fm_frequency(data.play_index):
            return

        self._last_fm_frequency_khz = data.play_index
        station = self._build_fm_station(
            data.play_index,
        )
        self._current_station = station
        self._emit(RadioEvent.STATION_CHANGED, station)

    def _on_program_name(self, data: ProgramNameChangedData) -> None:
        if data.play_index is None or data.program_name is None:
            return
        if self._current_mode == Mode.FM and self._is_fm_frequency(data.play_index):
            station = self._build_fm_station(
                data.play_index,
            )
            self._current_station = station
            self._emit(RadioEvent.STATION_CHANGED, station)
            return
        station = StationInfo(
            index=data.play_index,
            name=data.program_name,
            # Preserve existing DabInfo; ensemble_name will be corrected by SERVICE_UPDATE.
            dab=self._current_station.dab if self._current_station and self._current_station.dab else DabInfo(ensemble_name=""),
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
            if self._current_mode == Mode.FM and self._is_fm_frequency(data.play_index):
                station = self._build_fm_station(
                    data.play_index,
                )
                self._current_station = station
                self._emit(RadioEvent.STATION_CHANGED, station)
                return
            prog_info = data.program_info
            service_name: str | None = None
            try:
                service_name = self._client.stream.service_name(data.play_index)
            except OceanusError:
                pass
            frequency_khz: int | None = None
            try:
                frequency_khz = self._client.stream.get_dab_program_frequency(data.play_index)
            except OceanusError:
                pass
            station = StationInfo(
                index=data.play_index,
                name=data.program_name or "<unnamed>",
                frequency_khz=frequency_khz,
                program_type=data.program_type,
                dab=DabInfo(
                    ensemble_name=data.ensemble_name or "",
                    service_name=service_name,
                    service_id=prog_info.service_id if prog_info else None,
                    service_component_id=prog_info.service_component_id if prog_info else None,
                    ensemble_id=prog_info.ensemble_id if prog_info else None,
                ),
            )
            self._current_station = station
            self._emit(RadioEvent.STATION_CHANGED, station)

    def _resolve_mode(self, mode: Mode | None) -> Mode:
        if mode is not None:
            return mode
        if self._current_mode is not None:
            return self._current_mode
        return Mode.DAB

    def _issue_fm_search(self, seed_frequency_khz: int, *, forward: bool) -> None:
        direction = SearchDirection.FORWARD if forward else SearchDirection.BACKWARD
        for attempt in range(2):
            self._ensure_mode(Mode.FM)
            self._last_fm_frequency_khz = seed_frequency_khz
            self._begin_softmute()
            try:
                self._client.stream.play(Mode.FM, seed_frequency_khz)
                self._wait_for_fm_playback_state()
                self._client.stream.search(direction)
            except CommandRejectedError as exc:
                if "NO_SUPPORT_MODE" not in str(exc) or attempt == 1:
                    self._restore_softmute()
                    raise
                time.sleep(FM_MODE_SWITCH_POLL_SECONDS)
                continue
            except OceanusError:
                self._restore_softmute()
                raise
            return

    def _search_fm_once(self, seed_frequency_khz: int, *, forward: bool) -> int | None:
        self._issue_fm_search(seed_frequency_khz, forward=forward)
        try:
            return self._wait_for_fm_search_result(seed_frequency_khz)
        finally:
            self._restore_softmute()

    def _wait_for_fm_search_result(self, seed_frequency_khz: int) -> int | None:
        deadline = time.monotonic() + FM_SEARCH_TIMEOUT_SECONDS
        saw_searching = False
        while time.monotonic() < deadline:
            status = self._client.stream.play_status().status
            try:
                play_index = self._client.stream.play_index()
            except OceanusError:
                play_index = None
            else:
                if self._is_fm_frequency(play_index):
                    self._last_fm_frequency_khz = play_index

            if status == PlayingStatus.SEARCHING:
                saw_searching = True
            elif saw_searching:
                if status == PlayingStatus.STOP:
                    return None
                if isinstance(play_index, int):
                    return play_index
            elif isinstance(play_index, int) and play_index != seed_frequency_khz:
                return play_index

            time.sleep(FM_MODE_SWITCH_POLL_SECONDS)

        raise TimeoutError("FM search timed out")

    def _load_fm_station_cache(self) -> list[StationInfo]:
        if self._fm_cache_path is None or not self._fm_cache_path.exists():
            return []
        try:
            raw = json.loads(self._fm_cache_path.read_text(encoding='utf-8'))
            stations = []
            for item in raw:
                dab_raw = item.get('dab')
                fm_raw = item.get('fm')
                stations.append(StationInfo(
                    index=item['index'],
                    name=item['name'],
                    frequency_khz=item.get('frequency_khz'),
                    program_type=item.get('program_type'),
                    dab=DabInfo(**dab_raw) if dab_raw else None,
                    fm=FmInfo(**fm_raw) if fm_raw else None,
                ))
            logger.debug('Loaded %d FM stations from cache %s', len(stations), self._fm_cache_path)
            return stations
        except Exception:
            logger.warning('Failed to load FM station cache', exc_info=True)
            return []

    def _save_fm_station_cache(self) -> None:
        if self._fm_cache_path is None:
            return
        try:
            self._fm_cache_path.parent.mkdir(parents=True, exist_ok=True)
            data = [asdict(s) for s in self._fm_stations]
            self._fm_cache_path.write_text(json.dumps(data, indent=2), encoding='utf-8')
            logger.debug('Saved %d FM stations to cache %s', len(self._fm_stations), self._fm_cache_path)
        except Exception:
            logger.warning('Failed to save FM station cache', exc_info=True)

    def _build_fm_station(
        self,
        frequency_khz: int,
        *,
        index: int | None = None,
        signal_quality: int | None = None,
    ) -> StationInfo:
        cached = next(
            (station for station in self._fm_stations if station.frequency_khz == frequency_khz),
            None,
        )
        if cached is not None:
            if index is None:
                index = cached.index

        pi: int | None = None
        try:
            pi = self._client.stream.get_rds_pi()
        except OceanusError:
            pass
        return StationInfo(
            index=-1 if index is None else index,
            name=f"{frequency_khz / 1000:.1f} MHz",
            frequency_khz=frequency_khz,
            fm=FmInfo(pi=pi),
        )

    @staticmethod
    def _is_fm_frequency(play_index: int) -> bool:
        return 64000 <= play_index <= 108000
