from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

from oceanus.transport import OceanusTransport

from .config import ART_DIR, ASSETS_DIR, IMAGE_EXTENSIONS, STATION_ASSETS_MAP_PATH, TEMPLATE_PATH


def detect_image_extension(data: bytes) -> str | None:
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'webp'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'gif'
    if data.startswith(b'BM'):
        return 'bmp'
    return None


def write_station_image(base_dir: Path, slug: str, data: bytes, extension: str) -> Path:
    for ext in IMAGE_EXTENSIONS:
        candidate = base_dir / f'{slug}.{ext}'
        if candidate.exists() and ext != extension:
            try:
                candidate.unlink()
            except OSError:
                pass

    target = base_dir / f'{slug}.{extension}'
    existing = target.read_bytes() if target.exists() else None
    if existing != data:
        target.write_bytes(data)
    return target


def load_template_html() -> str:
    if not TEMPLATE_PATH.exists():
        raise FileNotFoundError(f'Template file not found: {TEMPLATE_PATH}')
    return TEMPLATE_PATH.read_text(encoding='utf-8')


def choose_port(preferred_port: str) -> str:
    ports = OceanusTransport.list_ports()
    if not ports:
        raise RuntimeError('No COM ports found')
    return preferred_port if any(p.device == preferred_port for p in ports) else ports[0].device


def ensure_asset_directories() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    (ASSETS_DIR / 'logos').mkdir(parents=True, exist_ok=True)
    (ASSETS_DIR / 'art').mkdir(parents=True, exist_ok=True)


def clear_cover_art_cache() -> int:
    if not ART_DIR.exists():
        return 0

    removed = 0
    for path in sorted(ART_DIR.rglob('*'), reverse=True):
        try:
            if path.is_file() or path.is_symlink():
                path.unlink()
                removed += 1
            elif path.is_dir():
                path.rmdir()
        except OSError:
            continue
    return removed


def slugify(value: str) -> str:
    lowered = value.lower().strip()
    normalized = re.sub(r'[^a-z0-9]+', '-', lowered)
    cleaned = normalized.strip('-')
    return cleaned or 'station'


class StationAssetResolver:
    def __init__(self, assets_dir: Path = ASSETS_DIR, mapping_path: Path = STATION_ASSETS_MAP_PATH) -> None:
        self._assets_dir = assets_dir
        self._mapping_path = mapping_path
        self._mapping = self._load_mapping()

    def resolve(self, index: int, name: str | None, ensemble_name: str | None = None) -> dict[str, str]:
        item = self._lookup_mapping(index=index, name=name)
        logo_url = self._normalize_asset_reference(item.get('logo_url'))
        art_url = self._normalize_asset_reference(item.get('art_url'))

        slug_seed = name or ensemble_name or f'station-{index}'
        slug = slugify(slug_seed)

        if logo_url is None:
            logo_url = self._find_local_asset_url((
                f'logos/{slug}.svg',
                f'logos/{slug}.png',
                f'logos/{slug}.jpg',
                f'logos/{slug}.jpeg',
                f'logos/{slug}.webp',
            ))

        if art_url is None:
            art_url = self._find_local_asset_url((
                f'art/{slug}.jpg',
                f'art/{slug}.jpeg',
                f'art/{slug}.png',
                f'art/{slug}.webp',
            ))

        payload: dict[str, str] = {}
        if logo_url is not None:
            payload['logo_url'] = logo_url
        if art_url is not None:
            payload['art_url'] = art_url
        return payload

    def _load_mapping(self) -> dict[str, dict[str, str]]:
        if not self._mapping_path.exists():
            return {}
        try:
            raw = json.loads(self._mapping_path.read_text(encoding='utf-8'))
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
                if k in {'logo_url', 'art_url'} and isinstance(v, str) and v.strip()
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
        if candidate.startswith(('http://', 'https://', 'data:')):
            return candidate

        relative = candidate.lstrip('/').replace('\\', '/')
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
            normalized = candidate.replace('\\', '/')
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
