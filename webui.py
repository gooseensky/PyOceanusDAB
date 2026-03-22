from __future__ import annotations

import argparse
import mimetypes
import json
import math
import random
import re
import socket
import struct
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, unquote, urlparse

from oceanus import (
    DlsCommandChangedData,
    Mode,
    OceanusError,
    ProgramNameVariant,
    RadioEvent,
    RadioManager,
)
from oceanus.transport import OceanusTransport, SerialSettings

DEFAULT_SERIAL_PORT = "COM5"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 8765
BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_PATH = BASE_DIR / "templates" / "index.html"
ASSETS_DIR = BASE_DIR / "assets"
LOGOS_DIR = ASSETS_DIR / "logos"
ART_DIR = ASSETS_DIR / "art"
STATION_ASSETS_MAP_PATH = ASSETS_DIR / "stations.json"
_IMAGE_EXTENSIONS = ("jpg", "jpeg", "png", "webp", "gif", "bmp")
_SUPPORTED_MOT_APP_TYPES = {0x002, 0x004, 0x00D, 0x44A}
_MOT_SLIDESHOW_APP_TYPE = 0x002
DEFAULT_RTP_HOST = "127.0.0.1"
DEFAULT_RTP_PORT = 5004


def _detect_image_extension(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"BM"):
        return "bmp"
    return None


def _write_station_image(base_dir: Path, slug: str, data: bytes, extension: str) -> Path:
    for ext in _IMAGE_EXTENSIONS:
        candidate = base_dir / f"{slug}.{ext}"
        if candidate.exists() and ext != extension:
            try:
                candidate.unlink()
            except OSError:
                pass

    target = base_dir / f"{slug}.{extension}"
    existing = target.read_bytes() if target.exists() else None
    if existing != data:
        target.write_bytes(data)
    return target


def load_template_html() -> str:
    if not TEMPLATE_PATH.exists():
        raise FileNotFoundError(f"Template file not found: {TEMPLATE_PATH}")
    return TEMPLATE_PATH.read_text(encoding="utf-8")


def choose_port(preferred_port: str = DEFAULT_SERIAL_PORT) -> str:
    ports = OceanusTransport.list_ports()
    if not ports:
        raise RuntimeError("No COM ports found")
    return preferred_port if any(p.device == preferred_port for p in ports) else ports[0].device


def ensure_asset_directories() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    LOGOS_DIR.mkdir(parents=True, exist_ok=True)
    ART_DIR.mkdir(parents=True, exist_ok=True)


def clear_cover_art_cache() -> int:
    if not ART_DIR.exists():
        return 0

    removed = 0
    for path in sorted(ART_DIR.rglob("*"), reverse=True):
        try:
            if path.is_file() or path.is_symlink():
                path.unlink()
                removed += 1
            elif path.is_dir():
                path.rmdir()
        except OSError:
            # Skip paths that are in-use or not removable; startup should continue.
            continue
    return removed


def slugify(value: str) -> str:
    lowered = value.lower().strip()
    normalized = re.sub(r"[^a-z0-9]+", "-", lowered)
    cleaned = normalized.strip("-")
    return cleaned or "station"


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


PcmProvider = Callable[[int, int], bytes | list[int]]


class SineRtpStreamer:
    """Small RTP sender (PCMU) with pluggable PCM16 source.

    Default source is a sine wave, but can be replaced with board-fed PCM.
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        sample_rate: int = 8000,
        frequency_hz: float = 440.0,
        packet_samples: int = 160,
    ) -> None:
        self._host = host
        self._port = port
        self._sample_rate = sample_rate
        self._frequency_hz = frequency_hz
        self._packet_samples = packet_samples

        self._lock = threading.RLock()
        self._running = False
        self._muted = False
        self._volume = 0.6
        self._phase = 0.0
        self._sequence = random.randint(0, 0xFFFF)
        self._timestamp = random.randint(0, 0xFFFFFFFF)
        self._ssrc = random.randint(1, 0xFFFFFFFF)
        self._thread: threading.Thread | None = None
        self._socket: socket.socket | None = None
        self._pcm_provider: PcmProvider = self._sine_pcm_provider
        self._source_name = "sine"

    @staticmethod
    def _pcm16_to_mulaw(sample: int) -> int:
        # G.711 mu-law companding for RTP payload type 0 (PCMU).
        BIAS = 0x84
        CLIP = 32635
        sign = 0x80 if sample < 0 else 0
        magnitude = -sample if sample < 0 else sample
        magnitude = min(magnitude, CLIP) + BIAS

        exponent = 7
        mask = 0x4000
        while exponent > 0 and not (magnitude & mask):
            exponent -= 1
            mask >>= 1
        mantissa = (magnitude >> (exponent + 3)) & 0x0F
        return (~(sign | (exponent << 4) | mantissa)) & 0xFF

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._phase = 0.0
            self._sequence = random.randint(0, 0xFFFF)
            self._timestamp = random.randint(0, 0xFFFFFFFF)
            self._ssrc = random.randint(1, 0xFFFFFFFF)
            self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._thread = threading.Thread(target=self._run, name="rtp-sine", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        with self._lock:
            if self._socket is not None:
                try:
                    self._socket.close()
                except OSError:
                    pass
                self._socket = None

    def toggle_mute(self) -> dict[str, Any]:
        with self._lock:
            self._muted = not self._muted
        return self.snapshot()

    def set_pcm_provider(self, provider: PcmProvider, *, name: str = "external") -> None:
        """Swap sine source for an external PCM16 provider.

        Provider args: (sample_count, sample_rate).
        Provider return: either bytes (little-endian 16-bit PCM) or list[int].
        """
        with self._lock:
            self._pcm_provider = provider
            self._source_name = name

    def set_sine_source(self, *, frequency_hz: float | None = None) -> None:
        """Restore sine source (optionally with a new frequency)."""
        with self._lock:
            if frequency_hz is not None:
                self._frequency_hz = max(10.0, float(frequency_hz))
            self._pcm_provider = self._sine_pcm_provider
            self._source_name = "sine"

    def volume_up(self, step: float = 0.1) -> dict[str, Any]:
        with self._lock:
            self._volume = _clamp(self._volume + step, 0.0, 1.0)
        return self.snapshot()

    def volume_down(self, step: float = 0.1) -> dict[str, Any]:
        with self._lock:
            self._volume = _clamp(self._volume - step, 0.0, 1.0)
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "muted": self._muted,
                "volume": round(self._volume, 2),
                "host": self._host,
                "port": self._port,
                "sample_rate": self._sample_rate,
                "frequency_hz": self._frequency_hz,
                "payload_type": 0,
                "codec": "PCMU",
                "source": self._source_name,
            }

    def _sine_pcm_provider(self, sample_count: int, sample_rate: int) -> list[int]:
        amplitude = self._volume * 0.8
        step = 2.0 * math.pi * self._frequency_hz / float(sample_rate)
        phase = self._phase
        out: list[int] = []
        for _ in range(sample_count):
            sample = int(math.sin(phase) * amplitude * 32767.0)
            out.append(sample)
            phase += step
            if phase >= 2.0 * math.pi:
                phase -= 2.0 * math.pi
        self._phase = phase
        return out

    @staticmethod
    def _coerce_provider_output(samples: bytes | list[int], expected_count: int) -> list[int]:
        if isinstance(samples, (bytes, bytearray)):
            frame = bytes(samples)
            sample_count = min(expected_count, len(frame) // 2)
            if sample_count <= 0:
                return [0] * expected_count
            decoded = list(struct.unpack("<" + "h" * sample_count, frame[: sample_count * 2]))
            if sample_count < expected_count:
                decoded.extend([0] * (expected_count - sample_count))
            return decoded

        out = [int(x) for x in samples[:expected_count]]
        if len(out) < expected_count:
            out.extend([0] * (expected_count - len(out)))
        return out

    def _run(self) -> None:
        interval = self._packet_samples / float(self._sample_rate)
        next_send = time.monotonic()
        while True:
            with self._lock:
                running = self._running
                sock = self._socket
                muted = self._muted
                provider = self._pcm_provider
                sample_rate = self._sample_rate
                sequence = self._sequence
                timestamp = self._timestamp
                ssrc = self._ssrc
            if not running or sock is None:
                return

            try:
                source_samples = provider(self._packet_samples, sample_rate)
                samples = self._coerce_provider_output(source_samples, self._packet_samples)
            except Exception:
                samples = [0] * self._packet_samples

            payload = bytearray()
            for sample in samples:
                s = 0 if muted else int(_clamp(sample, -32768, 32767))
                payload.append(self._pcm16_to_mulaw(s))

            header = struct.pack("!BBHII", 0x80, 0x00, sequence, timestamp, ssrc)
            try:
                sock.sendto(header + payload, (self._host, self._port))
            except OSError:
                # Keep sender alive; transient socket issues should not crash UI.
                pass

            with self._lock:
                self._sequence = (sequence + 1) & 0xFFFF
                self._timestamp = (timestamp + self._packet_samples) & 0xFFFFFFFF

            next_send += interval
            sleep_for = next_send - time.monotonic()
            if sleep_for > 0:
                time.sleep(sleep_for)
            else:
                next_send = time.monotonic()


class StationAssetResolver:
    def __init__(self, assets_dir: Path, mapping_path: Path) -> None:
        self._assets_dir = assets_dir
        self._mapping_path = mapping_path
        self._mapping = self._load_mapping()

    def resolve(self, index: int, name: str | None, ensemble_name: str | None = None) -> dict[str, str]:
        item = self._lookup_mapping(index=index, name=name)
        logo_url = self._normalize_asset_reference(item.get("logo_url"))
        art_url = self._normalize_asset_reference(item.get("art_url"))

        slug_seed = name or ensemble_name or f"station-{index}"
        slug = slugify(slug_seed)

        if logo_url is None:
            logo_url = self._find_local_asset_url((
                f"logos/{slug}.svg",
                f"logos/{slug}.png",
                f"logos/{slug}.jpg",
                f"logos/{slug}.jpeg",
                f"logos/{slug}.webp",
            ))

        if art_url is None:
            art_url = self._find_local_asset_url((
                f"art/{slug}.jpg",
                f"art/{slug}.jpeg",
                f"art/{slug}.png",
                f"art/{slug}.webp",
            ))

        payload: dict[str, str] = {}
        if logo_url is not None:
            payload["logo_url"] = logo_url
        if art_url is not None:
            payload["art_url"] = art_url
        return payload

    def _load_mapping(self) -> dict[str, dict[str, str]]:
        if not self._mapping_path.exists():
            return {}
        try:
            raw = json.loads(self._mapping_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

        if not isinstance(raw, dict):
            return {}

        out: dict[str, dict[str, str]] = {}
        for key, value in raw.items():
            if not isinstance(key, str) or not isinstance(value, dict):
                continue
            filtered = {
                k: v
                for k, v in value.items()
                if k in {"logo_url", "art_url"} and isinstance(v, str) and v.strip()
            }
            out[key] = filtered
        return out

    def _lookup_mapping(self, index: int, name: str | None) -> dict[str, str]:
        by_index = self._mapping.get(str(index))
        if by_index:
            return by_index
        if name:
            by_name = self._mapping.get(name)
            if by_name:
                return by_name
            by_slug = self._mapping.get(slugify(name))
            if by_slug:
                return by_slug
        return {}

    def _normalize_asset_reference(self, value: str | None) -> str | None:
        if not value:
            return None
        candidate = value.strip()
        if candidate.startswith(("http://", "https://", "data:")):
            return candidate

        relative = candidate.lstrip("/").replace("\\", "/")
        if not relative:
            return None

        absolute = (self._assets_dir / relative).resolve()
        if not absolute.exists() or not absolute.is_file():
            return None
        if not self._is_within_assets_dir(absolute):
            return None
        return f"/assets/{quote(relative, safe='/')}"

    def _find_local_asset_url(self, candidates: tuple[str, ...]) -> str | None:
        for candidate in candidates:
            normalized = candidate.replace("\\", "/")
            absolute = (self._assets_dir / normalized).resolve()
            if absolute.exists() and absolute.is_file() and self._is_within_assets_dir(absolute):
                return f"/assets/{quote(normalized, safe='/')}"
        return None

    def _is_within_assets_dir(self, path: Path) -> bool:
        try:
            path.relative_to(self._assets_dir.resolve())
            return True
        except ValueError:
            return False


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
        rtp_streamer: SineRtpStreamer,
    ) -> None:
        self.manager = manager
        self.asset_resolver = asset_resolver
        self.rtp_streamer = rtp_streamer
        self.state = AppState()
        self._lock = threading.RLock()
        manager.on(RadioEvent.SCAN_COMPLETE, self._on_scan_complete)
        manager.on(RadioEvent.MOT_UPDATED, self._on_mot_updated)

    def _on_scan_complete(self, _total: int) -> None:
        with self._lock:
            self.state.scan_in_progress = False
        self.manager.stop_playback()

    def _on_mot_updated(self, data: DlsCommandChangedData) -> None:
        mot = data.mot_object
        if mot is None or not mot.body_bytes:
            return

        try:
            app_types = self.manager.client.mot.service_application_types()
        except OceanusError:
            app_types = ()

        if app_types:
            if _MOT_SLIDESHOW_APP_TYPE in app_types:
                allowed = True
            else:
                allowed = any(value in _SUPPORTED_MOT_APP_TYPES for value in app_types)
            if not allowed:
                return

        ext = _detect_image_extension(mot.body_bytes)
        if ext is None:
            return

        station = self.manager.current_station
        if station is None:
            try:
                index = self.manager.client.stream.play_index()
                name = self.manager.client.stream.program_name(
                    index,
                    variant=ProgramNameVariant.LONG,
                )
            except OceanusError:
                return
            slug = slugify(name or f"station-{index}")
        else:
            slug = slugify(station.name or station.ensemble or f"station-{station.index}")

        with self._lock:
            # Current broadcast image feed is treated as station logo only.
            _write_station_image(LOGOS_DIR, slug, mot.body_bytes, ext)
            self.state.art_revision += 1

    def switch_mode(self, mode: Mode) -> None:
        with self._lock:
            self.manager.client.antenna.set_mode(mode)
            self.manager.stop_playback()
            self.state.mode = mode
            if mode == Mode.DAB:
                self.state.fm_frequency_mhz = None

    def tune_index(self, index: int) -> None:
        self.manager.tune(index)

    def tune_fm_frequency(self, frequency_mhz: float) -> dict[str, Any]:
        if not (64.0 <= frequency_mhz <= 108.0):
            raise ValueError("FM frequency must be between 64.0 and 108.0 MHz")

        # Oceanus PLAY index is sent as int32. For FM we map MHz to kHz integer.
        frequency_khz = int(round(frequency_mhz * 1000))
        with self._lock:
            self.manager.client.stream.play(Mode.FM, frequency_khz)
            self.state.mode = Mode.FM
            self.state.fm_frequency_mhz = round(frequency_mhz, 1)
        return {"frequency_khz": frequency_khz}

    def stop(self) -> None:
        self.manager.stop_playback()

    def stations(self) -> list[dict[str, Any]]:
        with self._lock:
            if self.state.scan_in_progress:
                return []
        station_list = self.manager.get_station_list()
        return [
            {
                "index": s.index,
                "name": s.name,
                "ensemble_name": s.ensemble,
                **self.asset_resolver.resolve(index=s.index, name=s.name, ensemble_name=s.ensemble),
            }
            for s in station_list
        ]

    def state_snapshot(self) -> dict[str, Any]:
        with self._lock:
            data: dict[str, Any] = {
                "mode": self.state.mode.name,
                "scanning": self.state.scan_in_progress,
                "fm_frequency_mhz": self.state.fm_frequency_mhz,
                "art_revision": self.state.art_revision,
                "rtp": self.rtp_streamer.snapshot(),
            }

            client = self.manager.client

            try:
                status = client.stream.play_status().status
                data["play_status"] = status.name
            except OceanusError:
                data["play_status"] = "UNKNOWN"

            try:
                index = client.stream.play_index()
                data["play_index"] = index
            except OceanusError:
                index = None
                data["play_index"] = None

            if index is not None:
                try:
                    data["program_name"] = client.stream.program_name(
                        index,
                        variant=ProgramNameVariant.LONG,
                    )
                except OceanusError:
                    data["program_name"] = None

                try:
                    data["ensemble_name"] = client.stream.ensemble_name(
                        index,
                        variant=ProgramNameVariant.LONG,
                    )
                except OceanusError:
                    data["ensemble_name"] = None

                try:
                    data["program_type"] = client.stream.program_type(index).name
                except OceanusError:
                    data["program_type"] = None

                data.update(
                    self.asset_resolver.resolve(
                        index=index,
                        name=data.get("program_name"),
                        ensemble_name=data.get("ensemble_name"),
                    )
                )

            try:
                data["program_text"] = client.stream.program_text()
            except OceanusError:
                data["program_text"] = None

            try:
                data["signal_quality"] = client.stream.signal_quality()
            except OceanusError:
                data["signal_quality"] = None

            return data

    def start_scan_async(self) -> None:
        with self._lock:
            if self.state.scan_in_progress:
                raise RuntimeError("Scan is already in progress")
            self.state.scan_in_progress = True
        self.manager.scan()

    def rtp_start(self) -> dict[str, Any]:
        self.rtp_streamer.start()
        return self.rtp_streamer.snapshot()

    def rtp_stop(self) -> dict[str, Any]:
        self.rtp_streamer.stop()
        return self.rtp_streamer.snapshot()

    def rtp_toggle_mute(self) -> dict[str, Any]:
        return self.rtp_streamer.toggle_mute()

    def rtp_volume_up(self) -> dict[str, Any]:
        return self.rtp_streamer.volume_up()

    def rtp_volume_down(self) -> dict[str, Any]:
        return self.rtp_streamer.volume_down()


class RequestHandler(BaseHTTPRequestHandler):
    controller: RadioController | None = None
    html_template: str = ""
    assets_dir: Path = ASSETS_DIR

    def do_GET(self) -> None:
        path = urlparse(self.path).path

        if path.startswith("/assets/"):
            self._send_asset(path[len("/assets/") :])
            return

        if path == "/":
            self._send_html(self._template_html())
            return
        if path == "/api/state":
            self._send_json({"ok": True, "state": self._controller().state_snapshot()})
            return
        if path == "/api/stations":
            self._send_json({"ok": True, "stations": self._controller().stations()})
            return
        if path == "/api/rtp/state":
            self._send_json({"ok": True, "rtp": self._controller().rtp_streamer.snapshot()})
            return

        self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        try:
            payload = self._read_json()
            controller = self._controller()

            if self.path == "/api/scan":
                controller.start_scan_async()
                self._send_json({"ok": True})
                return

            if self.path == "/api/mode":
                mode_value = str(payload.get("mode", "")).upper()
                if mode_value not in {"DAB", "FM"}:
                    self._send_json({"ok": False, "error": "mode must be DAB or FM"}, status=400)
                    return
                controller.switch_mode(Mode[mode_value])
                self._send_json({"ok": True})
                return

            if self.path == "/api/tune":
                if "index" not in payload:
                    self._send_json({"ok": False, "error": "Missing index"}, status=400)
                    return
                controller.tune_index(int(payload["index"]))
                self._send_json({"ok": True})
                return

            if self.path == "/api/tune/fm":
                if "frequency_mhz" not in payload:
                    self._send_json({"ok": False, "error": "Missing frequency_mhz"}, status=400)
                    return
                result = controller.tune_fm_frequency(float(payload["frequency_mhz"]))
                self._send_json({"ok": True, **result})
                return

            if self.path == "/api/stop":
                controller.stop()
                self._send_json({"ok": True})
                return

            if self.path == "/api/rtp/start":
                self._send_json({"ok": True, "rtp": controller.rtp_start()})
                return

            if self.path == "/api/rtp/stop":
                self._send_json({"ok": True, "rtp": controller.rtp_stop()})
                return

            if self.path == "/api/rtp/mute-toggle":
                self._send_json({"ok": True, "rtp": controller.rtp_toggle_mute()})
                return

            if self.path == "/api/rtp/volume-up":
                self._send_json({"ok": True, "rtp": controller.rtp_volume_up()})
                return

            if self.path == "/api/rtp/volume-down":
                self._send_json({"ok": True, "rtp": controller.rtp_volume_down()})
                return

            self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
        except OceanusError as exc:
            self._send_json({"ok": False, "error": f"Oceanus error: {exc}"}, status=500)
        except RuntimeError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=409)
        except Exception as exc:
            self._send_json({"ok": False, "error": f"Unhandled error: {exc}"}, status=500)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _controller(self) -> RadioController:
        controller = RequestHandler.controller
        if controller is None:
            raise RuntimeError("Controller not initialized")
        return controller

    def _template_html(self) -> str:
        if not RequestHandler.html_template:
            raise RuntimeError("HTML template is not loaded")
        return RequestHandler.html_template

    def _send_asset(self, relative_path: str) -> None:
        normalized = unquote(relative_path).lstrip("/").replace("\\", "/")
        target = (RequestHandler.assets_dir / normalized).resolve()
        try:
            target.relative_to(RequestHandler.assets_dir.resolve())
        except ValueError:
            self._send_json({"ok": False, "error": "Invalid asset path"}, status=HTTPStatus.BAD_REQUEST)
            return

        if not target.exists() or not target.is_file():
            self._send_json({"ok": False, "error": "Asset not found"}, status=HTTPStatus.NOT_FOUND)
            return

        mime_type, _ = mimetypes.guess_type(str(target))
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime_type or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        # Keep now-playing art always fresh, but allow station logos to stay cached
        # to avoid visible flicker when the playlist re-renders.
        if normalized.startswith("art/"):
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        else:
            self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _send_json(self, body: dict[str, Any], status: int = 200) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, html: str) -> None:
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Oceanus Web UI")
    parser.add_argument("--serial-port", default=DEFAULT_SERIAL_PORT, help="COM port (default: COM5)")
    parser.add_argument("--baudrate", type=int, default=115200, help="Serial baudrate")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Web server host")
    parser.add_argument("--web-port", type=int, default=DEFAULT_WEB_PORT, help="Web server port")
    parser.add_argument("--rtp-host", default=DEFAULT_RTP_HOST, help="RTP destination host")
    parser.add_argument("--rtp-port", type=int, default=DEFAULT_RTP_PORT, help="RTP destination port")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    serial_port = choose_port(args.serial_port)
    ensure_asset_directories()
    removed_cover_arts = clear_cover_art_cache()

    manager = RadioManager(serial_port, settings=SerialSettings(baudrate=args.baudrate))
    manager.start()
    rtp_streamer = SineRtpStreamer(host=args.rtp_host, port=args.rtp_port)
    # Swap to board audio later with one line:
    # rtp_streamer.set_pcm_provider(board_pcm_provider, name="dab-board")

    try:
        resolver = StationAssetResolver(ASSETS_DIR, STATION_ASSETS_MAP_PATH)
        controller = RadioController(manager, resolver, rtp_streamer)
        RequestHandler.controller = controller
        RequestHandler.html_template = load_template_html()
        RequestHandler.assets_dir = ASSETS_DIR

        server = ThreadingHTTPServer((args.host, args.web_port), RequestHandler)
        print(f"Oceanus Web UI running at http://{args.host}:{args.web_port}")
        print(f"Connected to serial device: {serial_port}")
        print(f"Cover art cache cleared: {removed_cover_arts} file(s) removed from {ART_DIR}")
        print("Press Ctrl+C to stop.")

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    finally:
        rtp_streamer.stop()
        manager.stop()


if __name__ == "__main__":
    try:
        main()
    except OceanusError as exc:
        print(f"Oceanus error: {exc}")
        raise SystemExit(1) from exc
