import argparse
import time

from oceanus import (
    FrequencyChangedData,
    Mode,
    OceanusClient,
    OceanusError,
    OceanusEvent,
    PlayingStatus,
    ProgramTextChangedData,
    ProgramNameVariant,
    SignalQualityChangedData,
    ServiceUpdatedData,
    StatusChangedData,
)
from oceanus.transport import OceanusTransport, SerialSettings

DEFAULT_PORT = "COM5"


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
        "--skip-scan",
        action="store_true",
        help="Skip station scan on startup",
    )
    return parser.parse_args()


def _safe_program_name(client: OceanusClient, index: int) -> str:
    try:
        name = client.stream.program_name(index, variant=ProgramNameVariant.LONG)
        return name if name else "<unnamed>"
    except OceanusError:
        return "<unavailable>"


def _safe_ensemble_name(client: OceanusClient, index: int) -> str:
    try:
        name = client.stream.ensemble_name(index, variant=ProgramNameVariant.LONG)
        return name if name else "<unknown ensemble>"
    except OceanusError:
        return "<unavailable>"


def _choose_station_index(total_programs: int) -> int:
    while True:
        raw = input(f"\nSelect station index (0-{total_programs - 1}): ").strip()
        if not raw:
            print("Please enter a number.")
            continue
        try:
            value = int(raw)
        except ValueError:
            print("Invalid input, please enter a number.")
            continue
        if 0 <= value < total_programs:
            return value
        print(f"Out of range. Choose a value between 0 and {total_programs - 1}.")


def _wait_for_scan_completion(
    client: OceanusClient,
    timeout_seconds: float = 90.0,
    poll_seconds: float = 1.0,
) -> None:
    """Wait for SEARCHING to start, then wait until status leaves SEARCHING."""
    deadline = time.time() + timeout_seconds
    last_status: PlayingStatus | None = None
    scan_started = False

    while time.time() < deadline:
        try:
            status = client.stream.play_status()
            current_status = status.status
        except OceanusError:
            # Keep waiting; some devices may transiently reject status during scan.
            time.sleep(poll_seconds)
            pass
            continue

        if current_status != last_status:
            last_status = current_status

        if not scan_started:
            if current_status == PlayingStatus.SEARCHING:
                scan_started = True
            else:
                time.sleep(poll_seconds)
                continue

        if scan_started and current_status != PlayingStatus.SEARCHING:
            print(f"Station scan completed (status={current_status.name}).")
            return

        time.sleep(poll_seconds)

    last_name = last_status.name if last_status is not None else "UNKNOWN"
    print(f"Station scan wait timed out; last status: {last_name}. Continuing.")


def _print_now_playing_snapshot(client: OceanusClient) -> None:
    """Best-effort one-shot metadata print for current playback."""
    try:
        text = client.stream.program_text()
        if text:
            print(f"[info] Radio text -> {text}")
    except OceanusError:
        # Many stations don't publish DLS text or it may be temporarily unavailable.
        pass

    try:
        quality = client.stream.signal_quality()
        print(f"[info] Signal quality -> {quality}")
    except OceanusError:
        # Some modes / firmwares can reject quality queries.
        pass


def _event_label(event: OceanusEvent) -> str:
    aliases = {
        OceanusEvent.STATUS_CHANGED: "onPlaybackStatusChanged",
    }
    if event in aliases:
        return aliases[event]

    parts = event.name.lower().split("_")
    camel = parts[0] + "".join(word.capitalize() for word in parts[1:])
    return f"on{camel[0].upper()}{camel[1:]}"


def _print_event(event: OceanusEvent, message: str) -> None:
    # Start on a fresh line so async event output doesn't collide with input prompts.
    print(f"\n{_event_label(event):<24} | {message}", flush=True)


def main() -> None:
    args = parse_args()
    port = choose_port(preferred_port=args.port)
    print(f"\nOpening {port} @ {args.baudrate}...")

    client = OceanusClient(port, settings=SerialSettings(baudrate=args.baudrate))

    @client.on(OceanusEvent.STATUS_CHANGED)
    def on_status(data: StatusChangedData):
        _print_event(OceanusEvent.STATUS_CHANGED, f"status -> {data.status.name}")

    @client.on(OceanusEvent.PROGRAM_TEXT_CHANGED)
    def on_program_text(data: ProgramTextChangedData):
        if data.program_text:
            _print_event(OceanusEvent.PROGRAM_TEXT_CHANGED, f"program text -> {data.program_text}")

    @client.on(OceanusEvent.FREQUENCY_CHANGED)
    def on_frequency_change(data: FrequencyChangedData):
        if data.play_index is not None and data.program_name:
            _print_event(
                OceanusEvent.FREQUENCY_CHANGED,
                f"frequency changed -> [{data.play_index:02d}] {data.program_name}",
            )
            _print_now_playing_snapshot(client)
            return
        if data.play_index is not None:
            _print_event(
                OceanusEvent.FREQUENCY_CHANGED,
                f"frequency changed -> index {data.play_index}",
            )
            _print_now_playing_snapshot(client)
            return
        _print_event(OceanusEvent.FREQUENCY_CHANGED, "frequency changed")
        _print_now_playing_snapshot(client)

    @client.on(OceanusEvent.SERVICE_UPDATED)
    def on_service_updated(data: ServiceUpdatedData):
        total = data.total_programs
        index = data.play_index
        name = data.program_name
        parts = []
        if total is not None:
            parts.append(f"total={total}")
        if index is not None:
            parts.append(f"index={index}")
        if name:
            parts.append(f"name={name}")
        details = ", ".join(parts) if parts else "details unavailable"
        _print_event(OceanusEvent.SERVICE_UPDATED, f"service updated -> {details}")
        _print_now_playing_snapshot(client)

    @client.on(OceanusEvent.SIGNAL_QUALITY_CHANGED)
    def on_signal_quality_changed(data: SignalQualityChangedData):
        _print_event(
            OceanusEvent.SIGNAL_QUALITY_CHANGED,
            f"signal quality -> {data.signal_quality}",
        )

    with client:
        client.initialize()

        if not args.skip_scan:
            print("Starting station scan...")
            client.stream.auto_search()
            _wait_for_scan_completion(client)
            # Some firmware revisions keep playing the last tuned result after scan.
            # Force idle state so user selection is the only tune action.
            client.stream.stop()
            try:
                status = client.stream.play_status()
                _print_event(OceanusEvent.STATUS_CHANGED, f"status -> {status.status.name}")
            except OceanusError:
                _print_event(OceanusEvent.STATUS_CHANGED, "status -> STOP")
            print("Scan finished. Playback stopped.")

        total_programs = client.stream.total_programs()
        print(f"Total programs: {total_programs}")

        if total_programs <= 0:
            print("No stations found.")
            return

        print("\nStation list:")
        for index in range(total_programs):
            name = _safe_program_name(client, index)
            ensemble = _safe_ensemble_name(client, index)
            print(f"  [{index:02d}] {name}  |  Ensemble: {ensemble}")

        station_index = _choose_station_index(total_programs)
        station_name = _safe_program_name(client, station_index)
        print(f"\nTuning to [{station_index:02d}] {station_name}...")
        client.stream.play(Mode.DAB, station_index)
        _print_now_playing_snapshot(client)

        print("Tuned. Listening for update events...")
        print("Press Ctrl+C to stop.")
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            print("Stopping on user request.")

        client.stream.stop()
        print("Playback stopped.")


if __name__ == "__main__":
    try:
        main()
    except OceanusError as exc:
        print(f"Oceanus error: {exc}")
        raise SystemExit(1) from exc

