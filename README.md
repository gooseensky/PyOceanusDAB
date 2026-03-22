# PyOctopusDAB

## Web UI

A built-in web interface is available in `webui.py`.
The UI template is stored in `templates/index.html`.

### Run

```bash
python webui.py --serial-port COM5 --baudrate 115200 --web-port 8765
```

The server binds to `0.0.0.0` by default, making it accessible from any machine on the network.
Access it via `http://<remote-ip>:8765` or use `--host 127.0.0.1` to restrict to localhost.

### Features

- Dynamic station playlist: click a station to tune.
- Scan button: starts a background station scan.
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