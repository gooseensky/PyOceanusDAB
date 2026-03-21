from __future__ import annotations

import argparse
import mimetypes
import json
import re
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

from oceanus import (
    Mode,
    OceanusClient,
    OceanusError,
    PlayingStatus,
    ProgramNameVariant,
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


def load_template_html() -> str:
    if not TEMPLATE_PATH.exists():
        raise FileNotFoundError(f"Template file not found: {TEMPLATE_PATH}")
    return TEMPLATE_PATH.read_text(encoding="utf-8")


def choose_port(preferred_port: str = DEFAULT_SERIAL_PORT) -> str:
    ports = OceanusTransport.list_ports()
    if not ports:
        raise RuntimeError("No COM ports found")
    return preferred_port if any(p.device == preferred_port for p in ports) else ports[0].device


def safe_name(client: OceanusClient, index: int) -> str:
    try:
        name = client.stream.program_name(index, variant=ProgramNameVariant.LONG)
        return name if name else "<unnamed>"
    except OceanusError:
        return "<unavailable>"


def safe_ensemble_name(client: OceanusClient, index: int) -> str:
    try:
        name = client.stream.ensemble_name(index, variant=ProgramNameVariant.LONG)
        return name if name else "<unknown ensemble>"
    except OceanusError:
        return "<unavailable>"


def wait_for_scan_completion(
    client: OceanusClient,
    timeout_seconds: float = 90.0,
    poll_seconds: float = 1.0,
) -> None:
    deadline = time.time() + timeout_seconds
    scan_started = False

    while time.time() < deadline:
        try:
            status = client.stream.play_status().status
        except OceanusError:
            time.sleep(poll_seconds)
            continue

        if not scan_started:
            if status == PlayingStatus.SEARCHING:
                scan_started = True
            else:
                time.sleep(poll_seconds)
                continue

        if scan_started and status != PlayingStatus.SEARCHING:
            return

        time.sleep(poll_seconds)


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


class RadioController:
    def __init__(self, client: OceanusClient, asset_resolver: StationAssetResolver) -> None:
        self.client = client
        self.asset_resolver = asset_resolver
        self.state = AppState()
        self._lock = threading.RLock()

    def switch_mode(self, mode: Mode) -> None:
        with self._lock:
            self.client.antenna.set_mode(mode)
            self.client.stream.stop()
            self.state.mode = mode
            if mode == Mode.DAB:
                self.state.fm_frequency_mhz = None

    def tune_index(self, index: int) -> None:
        with self._lock:
            self.client.stream.play(self.state.mode, index)

    def tune_fm_frequency(self, frequency_mhz: float) -> dict[str, Any]:
        if not (64.0 <= frequency_mhz <= 108.0):
            raise ValueError("FM frequency must be between 64.0 and 108.0 MHz")

        # Oceanus PLAY index is sent as int32. For FM we map MHz to kHz integer.
        frequency_khz = int(round(frequency_mhz * 1000))
        with self._lock:
            self.client.stream.play(Mode.FM, frequency_khz)
            self.state.mode = Mode.FM
            self.state.fm_frequency_mhz = round(frequency_mhz, 1)
        return {"frequency_khz": frequency_khz}

    def stop(self) -> None:
        with self._lock:
            self.client.stream.stop()

    def stations(self) -> list[dict[str, Any]]:
        with self._lock:
            if self.state.scan_in_progress:
                return []
            total = self.client.stream.total_programs()
            rows: list[dict[str, Any]] = []
            for index in range(total):
                name = safe_name(self.client, index)
                ensemble_name = safe_ensemble_name(self.client, index)
                rows.append(
                    {
                        "index": index,
                        "name": name,
                        "ensemble_name": ensemble_name,
                        **self.asset_resolver.resolve(index=index, name=name, ensemble_name=ensemble_name),
                    }
                )
            return rows

    def state_snapshot(self) -> dict[str, Any]:
        with self._lock:
            data: dict[str, Any] = {
                "mode": self.state.mode.name,
                "scanning": self.state.scan_in_progress,
                "fm_frequency_mhz": self.state.fm_frequency_mhz,
            }

            try:
                status = self.client.stream.play_status().status
                data["play_status"] = status.name
            except OceanusError:
                data["play_status"] = "UNKNOWN"

            try:
                index = self.client.stream.play_index()
                data["play_index"] = index
            except OceanusError:
                index = None
                data["play_index"] = None

            if index is not None:
                try:
                    data["program_name"] = self.client.stream.program_name(
                        index,
                        variant=ProgramNameVariant.LONG,
                    )
                except OceanusError:
                    data["program_name"] = None

                try:
                    data["ensemble_name"] = self.client.stream.ensemble_name(
                        index,
                        variant=ProgramNameVariant.LONG,
                    )
                except OceanusError:
                    data["ensemble_name"] = None

                try:
                    data["program_type"] = self.client.stream.program_type(index).name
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
                data["program_text"] = self.client.stream.program_text()
            except OceanusError:
                data["program_text"] = None

            try:
                data["signal_quality"] = self.client.stream.signal_quality()
            except OceanusError:
                data["signal_quality"] = None

            return data

    def start_scan_async(self) -> None:
        with self._lock:
            if self.state.scan_in_progress:
                raise RuntimeError("Scan is already in progress")
            self.state.scan_in_progress = True

        threading.Thread(target=self._scan_worker, daemon=True).start()

    def _scan_worker(self) -> None:
        try:
            with self._lock:
                self.client.stream.auto_search()
            wait_for_scan_completion(self.client)
            with self._lock:
                self.client.stream.stop()
        finally:
            with self._lock:
                self.state.scan_in_progress = False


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
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    serial_port = choose_port(args.serial_port)
    ensure_asset_directories()
    removed_cover_arts = clear_cover_art_cache()

    client = OceanusClient(serial_port, settings=SerialSettings(baudrate=args.baudrate))
    client.connect()

    try:
        client.initialize()
        resolver = StationAssetResolver(ASSETS_DIR, STATION_ASSETS_MAP_PATH)
        controller = RadioController(client, resolver)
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
        client.disconnect()


if __name__ == "__main__":
    try:
        main()
    except OceanusError as exc:
        print(f"Oceanus error: {exc}")
        raise SystemExit(1) from exc
