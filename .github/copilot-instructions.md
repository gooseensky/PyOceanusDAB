# PyOceanusDAB Copilot Instructions

## Build, test, and lint commands

- No repository-level automated build, test, or lint configuration is currently present. I did not find `pyproject.toml`, `setup.cfg`, `pytest.ini`, `tox.ini`, `noxfile.py`, `Makefile`, or requirements files that define standard repo commands, so do not invent them.
- Main supported manual entrypoints from the current repo are:
  - `python cli.py --port COM5 --mode dab`
  - `python cli.py --port COM5 --mode fm --fm-frequency 101.7`
  - `python webui.py --serial-port /dev/ttyUSB0`
- Browser audio in the web UI depends on system audio/WebRTC tooling, not a Python test harness. The README explicitly calls out `sudo apt install python3-aiortc`, and `webui_app/audio.py` shells out to `arecord`.
- There is no single-test command because there is no automated test suite checked into the repository yet.

## High-level architecture

- The core library lives under `oceanus/` and is layered.
  - `oceanus/protocol.py` defines the framed protocol constants, enums, GPIO pin assignments, and `ProtocolMessage`.
  - `oceanus/transport.py` owns the serial port and is intentionally thread-safe. All request/response exchanges go through `OceanusTransport.exchange()`, which serializes access with a lock so background polling and foreground commands do not interleave on the wire.
  - `oceanus/client.py` is the protocol-facing client. It exposes grouped sub-APIs (`system`, `stream`, `mot`, `gpio`, `antenna`), runs the background `_EventPoller`, and contains the MOT/DLS assembly logic that reconstructs slideshow/logo objects from raw data groups.
  - `oceanus/manager.py` is the application-facing layer. `RadioManager` translates low-level client events into simpler callbacks, caches DAB/FM station state, handles FM scanning/tuning semantics, and wraps retune/search operations in temporary soft mute.
- `cli.py` is a hardware-facing interactive CLI on top of `RadioManager`. It configures I2S on startup, subscribes to manager events, supports DAB and FM workflows, and writes MOT objects to `assets/mot`.
- The web UI is a thin built-in server, not a framework app.
  - `webui.py` is just the entrypoint.
  - `webui_app/app.py` wires together the `RadioManager`, asset resolver, browser audio pipeline, controller, and HTTP server.
  - `webui_app/controller.py` is the main stateful adapter for HTTP actions. It owns scan state, mode switching, tune/reset behavior, and browser audio lifecycle.
  - `webui_app/server.py` implements the HTTP API and asset serving using `ThreadingHTTPServer` and `BaseHTTPRequestHandler`.
  - `webui_app/audio.py` captures PCM from one shared `arecord` process and fans it out to browsers over WebRTC.
  - `webui_app/assets.py` resolves station logos/art from `assets/stations.json` plus local files under `assets/logos` and `assets/art`.

## Key conventions

- Prefer `RadioManager` for application logic. Drop to `manager.client.*` only when a feature truly needs protocol-level access such as GPIO control, MOT service application queries, or raw stream operations.
- Preserve the transport/client/manager layering. New app features should usually be added to `RadioManager` or `webui_app/controller.py`, not by having entrypoints talk directly to `ProtocolMessage` or raw serial I/O.
- Keep the serial path thread-safe. Do not add code that reads from or writes to the serial device outside `OceanusTransport`; the lock in `exchange()` is what makes the background poller and user actions coexist safely.
- I2S output is configured explicitly at startup in both the CLI and web UI using the fixed GPIO pin constants from `oceanus.protocol`, and volume is immediately primed. If audio startup changes, keep CLI and web UI behavior aligned.
- Retune/search flows deliberately soft-mute audio. `RadioManager` uses `_begin_softmute()` / `_restore_softmute()` around DAB tune, FM tune, and FM seek operations to avoid audible glitches; preserve that behavior when changing playback logic.
- FM handling is intentionally different from DAB:
  - FM “play index” values in the `64000..108000` range are treated as frequencies in kHz.
  - The FM station list is discovered dynamically and cached in memory as `_fm_stations`; there is no persistent FM database in the repo.
  - FM labels can come from `program_name(-1)` or from the current play index rather than a DAB-style station table.
- DAB MOT/slideshow handling is proactive. After DAB tune, `RadioManager` asks the client poller to probe MOT data (`request_mot_probe`) so images arrive quickly. In the web UI, only image-like MOT payloads are written into `assets/logos`; in the CLI, MOT objects are persisted into `assets/mot` with slug + transport-id based filenames.
- Asset lookup is data-driven before it is heuristic. `assets/stations.json` can map station index, name, or slug to `logo_url` / `art_url`; if nothing matches, the resolver falls back to slug-based filenames in `assets/logos` and `assets/art`.
- The web API is simple JSON over the standard library HTTP server. If you add endpoints, follow the existing `/api/...` contract and `{"ok": ...}` response shape in `webui_app/server.py` instead of introducing a new web framework abstraction.
