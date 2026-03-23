from __future__ import annotations

import logging
from pathlib import Path

DEFAULT_SERIAL_PORT = 'COM5'
DEFAULT_HOST = '0.0.0.0'
DEFAULT_WEB_PORT = 8765
DEFAULT_I2S_VOLUME = 16
DEFAULT_AUDIO_DEVICE = 'hw:2,0'
DEFAULT_BROWSER_AUDIO_SAMPLE_RATE = 48000
DEFAULT_BROWSER_AUDIO_CHUNK_SAMPLES = 960

PACKAGE_DIR = Path(__file__).resolve().parent
BASE_DIR = PACKAGE_DIR.parent
FRONTEND_DIR = PACKAGE_DIR / 'frontend'
TEMPLATE_PATH = FRONTEND_DIR / 'index.html'
ASSETS_DIR = BASE_DIR / 'assets'
LOGOS_DIR = ASSETS_DIR / 'logos'
ART_DIR = ASSETS_DIR / 'art'
STATION_ASSETS_MAP_PATH = ASSETS_DIR / 'stations.json'
IMAGE_EXTENSIONS = ('jpg', 'jpeg', 'png', 'webp', 'gif', 'bmp')
SUPPORTED_MOT_APP_TYPES = {0x002, 0x004, 0x00D, 0x44A}
MOT_SLIDESHOW_APP_TYPE = 0x002

logger = logging.getLogger(__name__)
