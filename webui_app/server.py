from __future__ import annotations

import json
import mimetypes
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from oceanus import Mode, OceanusError

from .config import ASSETS_DIR, DEFAULT_AUDIO_DEVICE, FRONTEND_DIR
from .controller import RadioController
from .audio import WebRtcAudioManager


class RequestHandler(BaseHTTPRequestHandler):
    controller: RadioController | None = None
    html_template: str = ''
    assets_dir: Path = ASSETS_DIR
    frontend_dir: Path = FRONTEND_DIR
    audio_device: str = DEFAULT_AUDIO_DEVICE
    webrtc_audio_manager: WebRtcAudioManager | None = None

    def do_GET(self) -> None:
        try:
            path = urlparse(self.path).path

            if path.startswith('/assets/'):
                self._send_asset(path[len('/assets/') :])
                return
            if path.startswith('/frontend/'):
                self._send_frontend_file(path[len('/frontend/') :])
                return

            if path == '/':
                self._send_html(self._template_html())
                return
            if path == '/api/state':
                self._send_json({'ok': True, 'state': self._controller().state_snapshot()})
                return
            if path == '/api/diagnostics':
                self._send_json({'ok': True, 'diagnostics': self._controller().diagnostics_snapshot()})
                return
            if path == '/api/stations':
                self._send_json({'ok': True, 'stations': self._controller().stations()})
                return
            self._send_json({'ok': False, 'error': 'Not found'}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            if self.path.startswith('/api/state'):
                self._send_json({'ok': True, 'state': {'mode': 'DAB', 'scanning': False, 'play_status': 'UNKNOWN', 'play_index': None, 'browser_audio': {'running': False, 'sample_rate': 48000, 'source': 'arecord', 'transport': 'webrtc'}}})
                return
            if self.path.startswith('/api/stations'):
                self._send_json({'ok': True, 'stations': []})
                return
            if self.path.startswith('/api/diagnostics'):
                self._send_json({'ok': True, 'diagnostics': {'module_version': None, 'pbl_version': None, 'firmware_version': None}})
                return
            self._send_json({'ok': False, 'error': f'Unhandled error: {exc}'}, status=500)

    def do_POST(self) -> None:
        try:
            payload = self._read_json()
            controller = self._controller()

            if self.path == '/api/scan':
                controller.start_scan_async()
                self._send_json({'ok': True})
                return

            if self.path == '/api/mode':
                mode_value = str(payload.get('mode', '')).upper()
                if mode_value not in {'DAB', 'FM'}:
                    self._send_json({'ok': False, 'error': 'mode must be DAB or FM'}, status=400)
                    return
                controller.switch_mode(Mode[mode_value])
                self._send_json({'ok': True})
                return

            if self.path == '/api/tune':
                if 'index' not in payload:
                    self._send_json({'ok': False, 'error': 'Missing index'}, status=400)
                    return
                controller.tune_index(int(payload['index']))
                self._send_json({'ok': True})
                return

            if self.path == '/api/tune/fm':
                if 'frequency_mhz' not in payload:
                    self._send_json({'ok': False, 'error': 'Missing frequency_mhz'}, status=400)
                    return
                result = controller.tune_fm_frequency(float(payload['frequency_mhz']))
                self._send_json({'ok': True, **result})
                return

            if self.path == '/api/stop':
                controller.stop()
                self._send_json({'ok': True})
                return

            if self.path == '/api/reset':
                controller.reset_system()
                self._send_json({'ok': True, 'diagnostics': controller.diagnostics_snapshot()})
                return

            if self.path == '/api/webrtc/offer':
                manager = RequestHandler.webrtc_audio_manager
                if manager is None:
                    self._send_json({'ok': False, 'error': 'WebRTC audio is not configured'}, status=500)
                    return
                if 'sdp' not in payload or 'type' not in payload:
                    self._send_json({'ok': False, 'error': 'Missing sdp or type'}, status=400)
                    return
                answer = manager.create_answer(sdp=str(payload['sdp']), type=str(payload['type']))
                self._send_json({'ok': True, **answer})
                return

            self._send_json({'ok': False, 'error': 'Not found'}, status=HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_json({'ok': False, 'error': str(exc)}, status=400)
        except OceanusError as exc:
            self._send_json({'ok': False, 'error': f'Oceanus error: {exc}'}, status=500)
        except RuntimeError as exc:
            self._send_json({'ok': False, 'error': str(exc)}, status=409)
        except Exception as exc:
            self._send_json({'ok': False, 'error': f'Unhandled error: {exc}'}, status=500)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _controller(self) -> RadioController:
        controller = RequestHandler.controller
        if controller is None:
            raise RuntimeError('Controller not initialized')
        return controller

    def _template_html(self) -> str:
        if not RequestHandler.html_template:
            raise RuntimeError('HTML template is not loaded')
        return RequestHandler.html_template

    def _send_asset(self, relative_path: str) -> None:
        self._send_file_from_root(
            root=RequestHandler.assets_dir,
            relative_path=relative_path,
            not_found_message='Asset not found',
            cache_for_one_hour=True,
            disable_cache_prefix='art/',
        )

    def _send_frontend_file(self, relative_path: str) -> None:
        self._send_file_from_root(
            root=RequestHandler.frontend_dir,
            relative_path=relative_path,
            not_found_message='Frontend file not found',
            cache_for_one_hour=True,
        )

    def _send_file_from_root(
        self,
        *,
        root: Path,
        relative_path: str,
        not_found_message: str,
        cache_for_one_hour: bool,
        disable_cache_prefix: str | None = None,
    ) -> None:
        normalized = unquote(relative_path).lstrip('/').replace('\\', '/')
        target = (root / normalized).resolve()
        try:
            target.relative_to(root.resolve())
        except ValueError:
            self._send_json({'ok': False, 'error': 'Invalid file path'}, status=HTTPStatus.BAD_REQUEST)
            return

        if not target.exists() or not target.is_file():
            self._send_json({'ok': False, 'error': not_found_message}, status=HTTPStatus.NOT_FOUND)
            return

        mime_type, _ = mimetypes.guess_type(str(target))
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header('Content-Type', mime_type or 'application/octet-stream')
        self.send_header('Content-Length', str(len(data)))
        if disable_cache_prefix is not None and normalized.startswith(disable_cache_prefix):
            self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
            self.send_header('Pragma', 'no-cache')
            self.send_header('Expires', '0')
        elif cache_for_one_hour:
            self.send_header('Cache-Control', 'public, max-age=3600')
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get('Content-Length', '0'))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode('utf-8'))

    def _send_json(self, body: dict[str, Any], status: int = 200) -> None:
        data = json.dumps(body).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, html: str) -> None:
        data = html.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
