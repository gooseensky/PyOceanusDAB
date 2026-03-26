# PyOctopusDAB

## Web UI

A built-in web interface is available in `webui.py`.
The UI template is stored in `webui_app/frontend/index.html`.

### Run

```bash
python webui.py --serial-port COM5 --baudrate 115200 --web-port 8765
```

The server binds to `0.0.0.0` by default, making it accessible from any machine on the network.
Access it via `http://<remote-ip>:8765` or use `--host 127.0.0.1` to restrict to localhost.

### Features

- Dynamic station playlist: click a station to tune.
- Scan button: starts a background DAB scan or a full FM band scan.
- Mode switch button: toggles DAB/FM.
- FM manual tuning: enter frequency in MHz and tune (available in FM mode).
- Metadata panel: shows current mode, status, station, ensemble, text, signal, and more.

### Notes

- FM manual tuning currently maps MHz to a PLAY int32 index as kHz (`freq_mhz * 1000`).
- If your module firmware expects a different FM frequency unit, update `tune_fm_frequency` in `webui.py`.
- Backend logo/art support is available via `assets/stations.json` and files under `assets/logos` and `assets/art`.
- The web UI serves these files through `/assets/...` and includes `logo_url` / `art_url` in API responses when available.

## CLI

A command-line interface is available in `cli.py`.

### DAB playback

Scan, list stations, and tune one interactively:

```bash
python cli.py --port COM5 --mode dab
```

Tune a known station index after scanning:

```bash
python cli.py --port COM5 --mode dab --tune-index 3
```

### FM playback

Tune a specific FM frequency:

```bash
python cli.py --port COM5 --mode fm --fm-frequency 101.7
```

Scan the FM band, build an internal station list, and tune one by index:

```bash
python cli.py --port COM5 --mode fm --fm-search-direction forward
```

### I2S Output Setup

The DAB board always drives the I2S clocks, so the apps configure I2S output
automatically at startup.

```bash
python cli.py --port COM5 --i2s-volume 16
```

Default pin mapping from the reference firmware implementation:

- Data pin `43` -> `I2S_DATA_OUT`
- LRCLK pin `55` -> `I2S_LRCLK_OUT`
- SCLK pin `54` -> `I2S_SSCLK_OUT`
- BCLK pin `53` -> `I2S_BCLK_OUT`

During initialization, the client enables stereo mode. The CLI keeps stereo
playback enabled by default, just like the Web UI, and on
startup the app also applies an explicit playback volume so the digital audio
path does not depend on unknown firmware power-on state. The valid volume
range is `0..16`, where `0` is mute and `16` is `0 dB`. The I2S stream is one
32-bit stereo frame per sample period: `16-bit` left audio followed by `16-bit`
right audio.

Tune, seek, and FM band scan operations use a temporary soft mute so retuning
does not produce audible glitches while the module moves between stations.

### Browser audio

The Web UI can stream captured board audio directly to browsers using a simple
one-way WebRTC audio track backed by one shared `arecord` process. By default
it captures from `hw:2,0` in native `S32_LE` stereo at 48 kHz because the
Raspberry Pi ALSA capture device exposes 32-bit sample slots for this I2S link.
The actual board audio content is still `16-bit` left plus `16-bit` right per
sample period, and the Web UI converts the captured stream back to 16-bit PCM
for browser playback. The shared PCM stream stays open while playback is active,
and any connected browser can subscribe via the built-in audio player.

The Web UI now supports both DAB and FM modes. In FM mode the station-side tune
field is shown for direct frequency entry, and the Scan button walks the FM band
with repeated `STREAM_Search` calls to build a station list that can be tuned by
index just like DAB. Browser audio follows normal playback automatically, so
opening the page from another device on the network is enough to listen there.
The web UI now uses one shared `arecord` capture process and fans that live
audio out to all connected browsers automatically over WebRTC.

Install the WebRTC dependency first:

```bash
sudo apt install python3-aiortc
```

```bash
python webui.py --serial-port /dev/ttyUSB0
```

If your ALSA device differs, pass it explicitly:

```bash
python webui.py --serial-port /dev/ttyUSB0 --audio-device hw:2,0
```
