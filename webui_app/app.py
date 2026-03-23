from __future__ import annotations

import argparse
from http.server import ThreadingHTTPServer

from oceanus import OceanusError, RadioManager
from oceanus.protocol import I2S_BCLK_PIN, I2S_DATA_PIN, I2S_LRCLK_PIN, I2S_SSCLK_PIN
from oceanus.transport import SerialSettings

from .assets import StationAssetResolver, choose_port, clear_cover_art_cache, ensure_asset_directories, load_template_html
from .audio import AlsaPcmProvider, BrowserAudioStreamer, WebRtcAudioManager
from .config import ART_DIR, ASSETS_DIR, DEFAULT_AUDIO_DEVICE, DEFAULT_HOST, DEFAULT_I2S_VOLUME, DEFAULT_SERIAL_PORT, DEFAULT_WEB_PORT, STATION_ASSETS_MAP_PATH
from .controller import RadioController
from .server import RequestHandler


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Oceanus Web UI')
    parser.add_argument('--serial-port', default=DEFAULT_SERIAL_PORT, help='COM port (default: COM5)')
    parser.add_argument('--baudrate', type=int, default=115200, help='Serial baudrate')
    parser.add_argument(
        '--i2s-volume',
        type=int,
        default=DEFAULT_I2S_VOLUME,
        help=(
            f'Playback volume to apply when configuring I2S output '
            f'(0=mute, 16=0 dB, default: {DEFAULT_I2S_VOLUME})'
        ),
    )
    parser.add_argument('--host', default=DEFAULT_HOST, help='Web server host')
    parser.add_argument('--web-port', type=int, default=DEFAULT_WEB_PORT, help='Web server port')
    parser.add_argument(
        '--audio-device',
        default=DEFAULT_AUDIO_DEVICE,
        help=f'ALSA device for shared browser audio capture via arecord (default: {DEFAULT_AUDIO_DEVICE})',
    )
    return parser.parse_args()


def configure_i2s_master_mode(manager: RadioManager, *, volume: int) -> None:
    manager.client.gpio.configure_i2s_master(
        data_pin=I2S_DATA_PIN,
        lrclk_pin=I2S_LRCLK_PIN,
        bclk_pin=I2S_BCLK_PIN,
        sclk_pin=I2S_SSCLK_PIN,
    )
    print(
        'I2S output configured '
        f'(data={I2S_DATA_PIN}, lrclk={I2S_LRCLK_PIN}, sclk={I2S_SSCLK_PIN}, bclk={I2S_BCLK_PIN}).'
    )
    manager.set_volume(volume)
    print(f'I2S audio primed (volume={volume}).')


def main() -> None:
    args = parse_args()
    serial_port = choose_port(args.serial_port)
    ensure_asset_directories()
    removed_cover_arts = clear_cover_art_cache()

    manager = RadioManager(serial_port, settings=SerialSettings(baudrate=args.baudrate))
    manager.start()
    configure_i2s_master_mode(manager, volume=args.i2s_volume)
    browser_pcm_provider = AlsaPcmProvider(device=args.audio_device, channels=2, sample_format='S32_LE')
    browser_audio_streamer = BrowserAudioStreamer(browser_pcm_provider, channels=2)
    webrtc_audio_manager = WebRtcAudioManager(browser_audio_streamer)

    try:
        resolver = StationAssetResolver(ASSETS_DIR, STATION_ASSETS_MAP_PATH)
        controller = RadioController(manager, resolver, browser_audio_streamer, webrtc_audio_manager)
        RequestHandler.controller = controller
        RequestHandler.html_template = load_template_html()
        RequestHandler.assets_dir = ASSETS_DIR
        RequestHandler.audio_device = args.audio_device
        RequestHandler.webrtc_audio_manager = webrtc_audio_manager

        server = ThreadingHTTPServer((args.host, args.web_port), RequestHandler)
        print(f'Oceanus Web UI running at http://{args.host}:{args.web_port}')
        print(f'Connected to serial device: {serial_port}')
        print(f'Cover art cache cleared: {removed_cover_arts} file(s) removed from {ART_DIR}')
        print('Press Ctrl+C to stop.')

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    finally:
        webrtc_audio_manager.stop()
        browser_audio_streamer.stop()
        browser_pcm_provider.stop()
        manager.stop()


def run() -> None:
    try:
        main()
    except OceanusError as exc:
        print(f'Oceanus error: {exc}')
        raise SystemExit(1) from exc
