from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from oceanus import DlsCommandChangedData, Mode, OceanusError, PlayingStatus, ProgramNameVariant, RadioEvent, RadioManager

from .assets import StationAssetResolver, detect_image_extension, slugify, write_station_image
from .audio import BrowserAudioStreamer, WebRtcAudioManager
from .config import LOGOS_DIR, MOT_SLIDESHOW_APP_TYPE, SUPPORTED_MOT_APP_TYPES, logger


@dataclass
class AppState:
    mode: Mode = Mode.DAB
    scan_in_progress: bool = False
    fm_frequency_mhz: float | None = None
    art_revision: int = 0


class RadioController:
    def __init__(
        self,
        manager: RadioManager,
        asset_resolver: StationAssetResolver,
        browser_audio_streamer: BrowserAudioStreamer | None = None,
        webrtc_audio_manager: WebRtcAudioManager | None = None,
    ) -> None:
        self.manager = manager
        self.asset_resolver = asset_resolver
        self.browser_audio_streamer = browser_audio_streamer
        self.webrtc_audio_manager = webrtc_audio_manager
        self.state = AppState()
        self._lock = threading.RLock()
        self._scan_thread: threading.Thread | None = None
        manager.on(RadioEvent.SCAN_COMPLETE, self._on_scan_complete)
        manager.on(RadioEvent.MOT_UPDATED, self._on_mot_updated)
        manager.on(RadioEvent.STATUS_CHANGED, self._on_status_changed)

    def _on_scan_complete(self, _total: int) -> None:
        with self._lock:
            self.state.scan_in_progress = False
        self.manager.stop_playback()
        self.browser_audio_stop()

    def _on_status_changed(self, status: PlayingStatus) -> None:
        with self._lock:
            scan_worker_active = self._scan_thread is not None and self._scan_thread.is_alive()
            self.state.scan_in_progress = scan_worker_active or status == PlayingStatus.SEARCHING

        if scan_worker_active:
            self.browser_audio_stop()
            return

        if status == PlayingStatus.PLAYING:
            self.browser_audio_start()
        elif status == PlayingStatus.SEARCHING:
            self.browser_audio_stop()

    def _on_mot_updated(self, data: DlsCommandChangedData) -> None:
        mot = data.mot_object
        if mot is None or not mot.body_bytes:
            return

        try:
            app_types = self.manager.client.mot.service_application_types()
        except OceanusError:
            app_types = ()

        if app_types:
            if MOT_SLIDESHOW_APP_TYPE in app_types:
                allowed = True
            else:
                allowed = any(value in SUPPORTED_MOT_APP_TYPES for value in app_types)
            if not allowed:
                return

        ext = detect_image_extension(mot.body_bytes)
        if ext is None:
            return

        station = self.manager.current_station
        if station is None:
            try:
                index = self.manager.client.stream.play_index()
                name_index = -1 if 64000 <= index <= 108000 else index
                name = self.manager.client.stream.program_name(name_index, variant=ProgramNameVariant.LONG)
            except OceanusError:
                return
            slug = slugify(name or f'station-{index}')
        else:
            slug = slugify(station.name or station.ensemble or f'station-{station.index}')

        with self._lock:
            write_station_image(LOGOS_DIR, slug, mot.body_bytes, ext)
            self.state.art_revision += 1

    def switch_mode(self, mode: Mode) -> None:
        with self._lock:
            self.browser_audio_stop()
            self.manager.stop_playback()
            self.manager.set_mode(mode)
            self.state.mode = mode
            self.state.scan_in_progress = False
            if mode == Mode.DAB:
                self.state.fm_frequency_mhz = None

    def tune_index(self, index: int) -> None:
        with self._lock:
            mode = self.state.mode
        self.manager.tune(index, mode=mode)
        if mode == Mode.FM:
            station = self.manager.get_station(index, mode=Mode.FM)
            with self._lock:
                self.state.fm_frequency_mhz = round((station.frequency_khz or 0) / 1000, 1)

    def tune_fm_frequency(self, frequency_mhz: float) -> dict[str, Any]:
        if not (64.0 <= frequency_mhz <= 108.0):
            raise ValueError('FM frequency must be between 64.0 and 108.0 MHz')

        with self._lock:
            self.manager.tune_fm(frequency_mhz)
            self.state.mode = Mode.FM
            self.state.fm_frequency_mhz = round(frequency_mhz, 1)
        return {'frequency_khz': int(round(frequency_mhz * 1000))}

    def stop(self) -> None:
        self.browser_audio_stop()
        self.manager.stop_playback()

    def stations(self) -> list[dict[str, Any]]:
        with self._lock:
            if self.state.scan_in_progress:
                return []
            mode = self.state.mode
        try:
            station_list = self.manager.get_station_list(mode=mode)
        except Exception:
            logger.debug('Station list unavailable during transient module state')
            return []
        return [
            {
                'index': s.index,
                'name': s.name,
                'ensemble_name': s.ensemble,
                'frequency_mhz': round(s.frequency_khz / 1000, 1) if s.frequency_khz is not None else None,
                **self.asset_resolver.resolve(index=s.index, name=s.name, ensemble_name=s.ensemble),
            }
            for s in station_list
        ]

    def state_snapshot(self) -> dict[str, Any]:
        with self._lock:
            data: dict[str, Any] = {
                'mode': self.state.mode.name,
                'scanning': self.state.scan_in_progress,
                'fm_frequency_mhz': self.state.fm_frequency_mhz,
                'art_revision': self.state.art_revision,
                'browser_audio': (
                    self.browser_audio_streamer.snapshot()
                    if self.browser_audio_streamer is not None
                    else {'running': False, 'sample_rate': 48000, 'source': 'arecord'}
                ),
            }

            try:
                client = self.manager.client

                status = client.stream.play_status().status
                data['play_status'] = status.name
            except Exception:
                data['play_status'] = 'UNKNOWN'
                return data

            scan_worker_active = self._scan_thread is not None and self._scan_thread.is_alive()
            if scan_worker_active or status == PlayingStatus.SEARCHING:
                data['browser_audio'] = self.browser_audio_stop()
            elif status == PlayingStatus.PLAYING:
                data['browser_audio'] = self.browser_audio_start()
            elif (
                status not in (PlayingStatus.TUNNING, PlayingStatus.PLAYING)
                and self.browser_audio_streamer is not None
                and self.browser_audio_streamer.snapshot().get('running')
            ):
                data['browser_audio'] = self.browser_audio_stop()

            try:
                index = client.stream.play_index()
                data['play_index'] = index
            except Exception:
                index = None
                data['play_index'] = None

            if index is not None:
                if self.state.mode == Mode.FM and 64000 <= index <= 108000:
                    data['fm_frequency_mhz'] = round(index / 1000, 1)

                try:
                    name_index = -1 if self.state.mode == Mode.FM else index
                    data['program_name'] = client.stream.program_name(name_index, variant=ProgramNameVariant.LONG)
                except OceanusError:
                    data['program_name'] = None

                if self.state.mode == Mode.FM and not data['program_name']:
                    data['program_name'] = f'{index / 1000:.1f} MHz'

                if self.state.mode == Mode.DAB:
                    try:
                        data['ensemble_name'] = client.stream.ensemble_name(index, variant=ProgramNameVariant.LONG)
                    except OceanusError:
                        data['ensemble_name'] = None

                    try:
                        data['program_type'] = client.stream.program_type(index).name
                    except OceanusError:
                        data['program_type'] = None
                else:
                    data['ensemble_name'] = None
                    data['program_type'] = None

                data.update(
                    self.asset_resolver.resolve(
                        index=index,
                        name=data.get('program_name'),
                        ensemble_name=data.get('ensemble_name'),
                    )
                )

            try:
                data['program_text'] = client.stream.program_text()
            except OceanusError:
                data['program_text'] = None

            try:
                data['signal_quality'] = client.stream.signal_quality()
            except OceanusError:
                data['signal_quality'] = None

            return data

    def diagnostics_snapshot(self) -> dict[str, Any]:
        try:
            module_version = self.manager.get_module_version()
        except Exception:
            module_version = None
        return {
            'module_version': module_version,
            'pbl_version': None,
            'firmware_version': None,
        }

    def browser_audio_start(self) -> dict[str, Any]:
        if self.browser_audio_streamer is None:
            return {'running': False}
        sampling_rate = self.manager.get_stream_sampling_rate()
        if sampling_rate is not None:
            reconfigured = self.browser_audio_streamer.set_sample_rate(sampling_rate)
            if reconfigured and self.webrtc_audio_manager is not None:
                self.webrtc_audio_manager.close_all()
        return self.browser_audio_streamer.start()

    def browser_audio_stop(self) -> dict[str, Any]:
        if self.webrtc_audio_manager is not None:
            self.webrtc_audio_manager.close_all()
        if self.browser_audio_streamer is None:
            return {'running': False}
        return self.browser_audio_streamer.stop()

    def reset_system(self) -> None:
        self.browser_audio_stop()
        self.manager.reset_system(0)

    def start_scan_async(self) -> None:
        with self._lock:
            if self.state.scan_in_progress or (
                self._scan_thread is not None and self._scan_thread.is_alive()
            ):
                raise RuntimeError('Scan is already in progress')
            self.state.scan_in_progress = True
            mode = self.state.mode

        def worker() -> None:
            try:
                self.manager.scan(mode=mode)
            except Exception:
                logger.exception('Scan failed')
                with self._lock:
                    self.state.scan_in_progress = False
            finally:
                with self._lock:
                    if self._scan_thread is threading.current_thread():
                        self._scan_thread = None

        scan_thread = threading.Thread(target=worker, name=f'radio-scan-{mode.name.lower()}', daemon=True)
        with self._lock:
            self._scan_thread = scan_thread
        scan_thread.start()
