import argparse
import hashlib
from pathlib import Path
import threading
import time

from oceanus import (
    DlsCommandChangedData,
    Mode,
    OceanusError,
    PlayingStatus,
    RadioEvent,
    RadioManager,
    StationInfo,
)
from oceanus.protocol import I2S_BCLK_PIN, I2S_DATA_PIN, I2S_LRCLK_PIN, I2S_SSCLK_PIN
from oceanus.transport import OceanusTransport, SerialSettings

DEFAULT_PORT = "COM5"
DEFAULT_I2S_VOLUME = 16
MOT_OUTPUT_DIR = Path(__file__).resolve().parent / "assets" / "mot"


def choose_port(preferred_port: str = DEFAULT_PORT) -> str:
    ports = OceanusTransport.list_ports()

    print("Available COM ports:")
    for p in ports:
        print(f"  {p.device}: {p.description}")
        print(f"    Hardware ID: {p.hardware_id}")

    if not ports:
        raise RuntimeError("No COM ports found")

    return preferred_port if any(p.device == preferred_port for p in ports) else ports[0].device


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Oceanus SDR utility")
    parser.add_argument("--port", default=DEFAULT_PORT, help="COM port (default: COM5)")
    parser.add_argument("--baudrate", type=int, default=115200, help="Serial baudrate")
    parser.add_argument(
        "--mode",
        choices=("dab", "fm"),
        default="dab",
        help="Radio mode to use (default: dab)",
    )
    parser.add_argument(
        "--skip-scan",
        action="store_true",
        help="Skip DAB auto-scan or FM band scan on startup",
    )
    parser.add_argument(
        "--mot-debug",
        action="store_true",
        help="Print raw MOT/DLS diagnostic events while tuned",
    )
    parser.add_argument(
        "--tune-index",
        type=int,
        help="Tune directly to this scanned station index after startup",
    )
    parser.add_argument(
        "--fm-frequency",
        type=float,
        help="Tune FM directly to this frequency in MHz (for example 101.7)",
    )
    parser.add_argument(
        "--fm-search-direction",
        choices=("backward", "forward"),
        default="forward",
        help="FM scan direction when starting in FM mode without --fm-frequency",
    )
    parser.add_argument(
        "--i2s-volume",
        type=int,
        default=DEFAULT_I2S_VOLUME,
        help=(
            f"Playback volume to apply when configuring I2S output "
            f"(0=mute, 16=0 dB, default: {DEFAULT_I2S_VOLUME})"
        ),
    )
    return parser.parse_args()


def _prime_i2s_audio(manager: RadioManager, volume: int) -> None:
    manager.set_volume(volume)
    print(f"I2S audio primed (volume={volume}).")


def _configure_i2s_master_mode(manager: RadioManager, *, volume: int) -> None:
    manager.client.gpio.configure_i2s_master(
        data_pin=I2S_DATA_PIN,
        lrclk_pin=I2S_LRCLK_PIN,
        bclk_pin=I2S_BCLK_PIN,
        sclk_pin=I2S_SSCLK_PIN,
    )
    manager.set_stereo(True)
    print(
        "I2S output configured "
        f"(data={I2S_DATA_PIN}, lrclk={I2S_LRCLK_PIN}, sclk={I2S_SSCLK_PIN}, bclk={I2S_BCLK_PIN})."
    )
    print("CLI playback configured for stereo.")
    _prime_i2s_audio(manager, volume)


def _detect_image_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"BM"):
        return "bmp"
    return None


def _slugify(value: str) -> str:
    collapsed = "-".join(value.strip().lower().split())
    sanitized = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in collapsed)
    compact = sanitized.strip("-")
    return compact or "station"


def _save_mot_object(
    *,
    station: StationInfo | None,
    transport_id: int,
    body_bytes: bytes,
    image_type: str | None,
) -> Path:
    MOT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    suffix = image_type or "bin"
    station_label = "station"
    if station is not None and station.name:
        station_label = _slugify(station.name)

    digest = hashlib.sha1(body_bytes).hexdigest()[:10]
    target = MOT_OUTPUT_DIR / f"{station_label}-tid{transport_id}-{digest}.{suffix}"
    if not target.exists() or target.read_bytes() != body_bytes:
        target.write_bytes(body_bytes)
    return target


def _choose_station_index(total: int) -> int:
    while True:
        raw = input(f"\nSelect station index (0-{total - 1}): ").strip()
        if not raw:
            print("Please enter a number.")
            continue
        try:
            value = int(raw)
        except ValueError:
            print("Invalid input, please enter a number.")
            continue
        if 0 <= value < total:
            return value
        print(f"Out of range. Choose a value between 0 and {total - 1}.")


def _format_fm_frequency(play_index: int) -> str:
    return f"{play_index / 1000:.1f} MHz"


def _event_label(event: RadioEvent) -> str:
    parts = event.value.split("_")
    camel = parts[0] + "".join(w.capitalize() for w in parts[1:])
    return f"on{camel[0].upper()}{camel[1:]}"


def _print_event(event: RadioEvent, message: str) -> None:
    print(f"{_event_label(event):<24} | {message}", flush=True)


def _format_mot_debug(data: DlsCommandChangedData) -> str | None:
    debug = data.mot_debug
    if debug is None:
        return None

    parts: list[str] = []
    if debug.object_transport_id is not None:
        parts.append(f"motTid={debug.object_transport_id}")
    if debug.data_group_type is not None:
        parts.append(f"dgType={debug.data_group_type}")
    if debug.selected_user_app_type is not None:
        parts.append(f"app=0x{debug.selected_user_app_type:04x}")
    if debug.advertised_user_app_types:
        advertised = ",".join(f"0x{value:04x}" for value in debug.advertised_user_app_types)
        parts.append(f"advertised=[{advertised}]")
    if debug.packet_raw_length is not None:
        parts.append(f"rawlen={debug.packet_raw_length}")
    if debug.raw_payload_size:
        parts.append(f"payload={debug.raw_payload_size}B")
    if debug.repeated_payload_count > 1:
        parts.append(f"repeat=x{debug.repeated_payload_count}")

    if debug.waiting_for_last_serial:
        parts.append("group=waiting-last-serial")
    elif not debug.group_complete and debug.last_serial_index is not None:
        missing = ",".join(str(idx) for idx in debug.missing_serial_indexes) or "none"
        parts.append(f"group=missing serials<{missing}> of 0..{debug.last_serial_index}")
    elif debug.group_complete:
        parts.append("group=complete")

    if debug.crc_ok is True:
        parts.append(f"crc=ok(0x{debug.received_crc:04x})")
    elif debug.crc_ok is False:
        if debug.computed_crc is not None and debug.received_crc is not None:
            parts.append(
                f"crc=bad(calc=0x{debug.computed_crc:04x} recv=0x{debug.received_crc:04x})"
            )
        else:
            parts.append("crc=bad")

    parts.append(
        "header="
        f"{debug.header_segments_collected}"
        f"/{'?' if debug.header_last_index is None else debug.header_last_index + 1}"
        f"{' ready' if debug.header_complete else ''}"
    )
    parts.append(
        "body="
        f"{debug.body_segments_collected}"
        f"/{'?' if debug.body_last_index is None else debug.body_last_index + 1}"
        f"{' ready' if debug.body_complete else ''}"
    )
    if debug.object_ready:
        parts.append("object=ready")
    if debug.raw_payload_prefix_hex:
        parts.append(f"raw={debug.raw_payload_prefix_hex}")

    return " ".join(parts)


def main() -> None:
    args = parse_args()
    port = choose_port(preferred_port=args.port)
    mode = Mode.FM if args.mode == "fm" else Mode.DAB
    print(f"\nOpening {port} @ {args.baudrate}...")

    manager = RadioManager(port, settings=SerialSettings(baudrate=args.baudrate))

    @manager.on(RadioEvent.STATUS_CHANGED)
    def on_status(status: PlayingStatus) -> None:
        _print_event(RadioEvent.STATUS_CHANGED, f"status -> {status.name}")

    @manager.on(RadioEvent.STATION_CHANGED)
    def on_station(station: StationInfo) -> None:
        if station.frequency_khz is not None:
            suffix = f" ({station.ensemble})" if station.ensemble else ""
            if station.index >= 0:
                message = f"[{station.index:02d}] {station.name}{suffix}"
            else:
                message = f"{station.name}{suffix}"
            _print_event(RadioEvent.STATION_CHANGED, message)
            return
        _print_event(
            RadioEvent.STATION_CHANGED,
            f"[{station.index:02d}] {station.name} ({station.ensemble})",
        )

    @manager.on(RadioEvent.PROGRAM_TEXT)
    def on_program_text(text: str) -> None:
        if text:
            _print_event(RadioEvent.PROGRAM_TEXT, f"program text -> {text}")

    @manager.on(RadioEvent.MOT_UPDATED)
    def on_mot_update(data: DlsCommandChangedData) -> None:
        if args.mot_debug and data.mot_chunk is not None:
            chunk = data.mot_chunk
            if chunk.packet_mode and chunk.wrapper_type is not None:
                chunk_label = (
                    f"chunk: wrapper={chunk.wrapper_type} "
                    f"app=0x{chunk.transport_id:04x} "
                    f"dgType={chunk.data_group_type} "
                    f"seg={chunk.segment_index}"
                    f"{'*' if chunk.is_last_segment else ''} "
                    f"serial={chunk.serial_index}"
                    f"{'*' if chunk.is_last_serial else ''} "
                    f"bytes={len(chunk.data)}"
                )
            else:
                chunk_label = (
                    f"chunk: type={chunk.data_group_type} "
                    f"tid={chunk.transport_id} seg={chunk.segment_index}"
                    f"{'*' if chunk.is_last_segment else ''} "
                    f"serial={chunk.serial_index}"
                    f"{'*' if chunk.is_last_serial else ''} "
                    f"bytes={len(chunk.data)}"
                )
            _print_event(
                RadioEvent.MOT_UPDATED,
                chunk_label,
            )

        if args.mot_debug:
            debug_text = _format_mot_debug(data)
            if debug_text:
                _print_event(RadioEvent.MOT_UPDATED, f"debug: {debug_text}")

        if data.mot_object is not None:
            obj = data.mot_object
            image_type = _detect_image_type(obj.body_bytes)
            saved_path = _save_mot_object(
                station=manager.current_station,
                transport_id=obj.transport_id,
                body_bytes=obj.body_bytes,
                image_type=image_type,
            )
            hint = f" image={image_type}" if image_type else ""
            _print_event(
                RadioEvent.MOT_UPDATED,
                (
                    f"object ready: tid={obj.transport_id} "
                    f"header={len(obj.header_bytes)}B body={len(obj.body_bytes)}B "
                    f"bodyType={obj.body_data_group_type}{hint} saved={saved_path}"
                ),
            )

    if args.mot_debug:
        print("MOT debug mode enabled: listening for DLS/MOT events.")

    with manager:
        _configure_i2s_master_mode(manager, volume=args.i2s_volume)

        if mode == Mode.DAB:
            if args.fm_frequency is not None:
                raise SystemExit("--fm-frequency can only be used with --mode fm")

            if not args.skip_scan:
                print("Starting DAB station scan...")
                scan_done = threading.Event()

                @manager.on(RadioEvent.SCAN_COMPLETE)
                def on_scan_complete(total: int) -> None:
                    print(f"\nScan complete — {total} station(s) found.")
                    scan_done.set()

                manager.scan_dab()
                if not scan_done.wait(timeout=90.0):
                    print("Scan wait timed out. Continuing with available stations.")

            stations = manager.get_station_list()
            total_programs = len(stations)
            print(f"Total programs: {total_programs}")

            if total_programs <= 0:
                print("No stations found.")
                return

            print("\nStation list:")
            for s in stations:
                print(f"  [{s.index:02d}] {s.name}  |  Ensemble: {s.ensemble}")

            if args.tune_index is not None:
                if not (0 <= args.tune_index < total_programs):
                    raise SystemExit(
                        f"--tune-index out of range: {args.tune_index} (expected 0..{total_programs - 1})"
                    )
                station_index = args.tune_index
                print(f"Auto-selected station index from CLI: {station_index}")
            else:
                station_index = _choose_station_index(total_programs)

            station_name = stations[station_index].name
            print(f"\nTuning to [{station_index:02d}] {station_name}...")
            manager.tune(station_index)
        else:
            if args.fm_frequency is not None and args.tune_index is not None:
                raise SystemExit("--fm-frequency and --tune-index cannot be used together")

            if args.fm_frequency is not None:
                print(f"Tuning FM to {args.fm_frequency:.1f} MHz...")
                manager.tune_fm(args.fm_frequency)
            else:
                if args.skip_scan:
                    raise SystemExit(
                        "FM mode requires either --fm-frequency or an FM band scan without --skip-scan"
                    )

                direction_label = args.fm_search_direction
                print(f"Scanning FM band ({direction_label})...")
                stations = manager.scan_fm(forward=direction_label == "forward")
                total_programs = len(stations)
                print(f"Found FM stations: {total_programs}")

                if total_programs <= 0:
                    print("No FM stations found.")
                    return

                print("\nFM station list:")
                for s in stations:
                    label = s.ensemble if s.ensemble and s.ensemble != "FM" else "FM"
                    print(f"  [{s.index:02d}] {s.name}  |  Label: {label}")

                if args.tune_index is not None:
                    if not (0 <= args.tune_index < total_programs):
                        raise SystemExit(
                            f"--tune-index out of range: {args.tune_index} (expected 0..{total_programs - 1})"
                        )
                    station_index = args.tune_index
                    print(f"Auto-selected FM station index from CLI: {station_index}")
                else:
                    station_index = _choose_station_index(total_programs)

                station_name = stations[station_index].name
                print(f"\nTuning FM to [{station_index:02d}] {station_name}...")
                manager.tune(station_index, mode=Mode.FM)
        
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            print("Stopping on user request.")

        manager.stop_playback()
        print("Playback stopped.")


if __name__ == "__main__":
    try:
        main()
    except OceanusError as exc:
        print(f"Oceanus error: {exc}")
        raise SystemExit(1) from exc
