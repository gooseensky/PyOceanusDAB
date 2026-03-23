from __future__ import annotations

import asyncio
import struct
import subprocess
import threading
from fractions import Fraction
from typing import Any

from av import AudioFrame
from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription
from aiortc.contrib.media import MediaRelay
from aiortc.mediastreams import MediaStreamError

from .config import DEFAULT_BROWSER_AUDIO_CHUNK_SAMPLES, DEFAULT_BROWSER_AUDIO_SAMPLE_RATE


class AlsaPcmProvider:
    """Own a single shared arecord process for browser audio."""

    def __init__(
        self,
        *,
        device: str,
        capture_rate: int = DEFAULT_BROWSER_AUDIO_SAMPLE_RATE,
        channels: int = 2,
        sample_format: str = 'S24_LE',
    ) -> None:
        self._device = device
        self._capture_rate = capture_rate
        self._channels = channels
        self._sample_format = sample_format
        self._lock = threading.RLock()
        self._arecord_process: subprocess.Popen[bytes] | None = None

    @property
    def source_name(self) -> str:
        return f'arecord:{self._device}'

    @property
    def device_name(self) -> str:
        return self._device

    @property
    def sample_rate(self) -> int:
        return self._capture_rate

    @property
    def channels(self) -> int:
        return self._channels

    @property
    def sample_format(self) -> str:
        return self._sample_format

    @property
    def av_sample_format(self) -> str:
        return {
            'S16_LE': 's16',
            'S24_LE': 's16',
            'S32_LE': 's16',
        }[self._sample_format]

    @property
    def bytes_per_sample(self) -> int:
        return {
            'S16_LE': 2,
            'S24_LE': 3,
            'S32_LE': 4,
        }[self._sample_format]

    def start(self) -> subprocess.Popen[bytes]:
        with self._lock:
            if self._arecord_process is None:
                command = [
                    'arecord',
                    '-D',
                    self._device,
                    '-q',
                    f'-c{self._channels}',
                    f'-r{self._capture_rate}',
                    '-f',
                    self._sample_format,
                    '-t',
                    'raw',
                    '-',
                ]
                try:
                    self._arecord_process = subprocess.Popen(
                        command,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                    )
                except OSError as exc:
                    raise RuntimeError('arecord capture could not be started for browser audio') from exc
            return self._arecord_process

    def stop(self) -> None:
        with self._lock:
            process = self._arecord_process
            self._arecord_process = None
        if process is not None:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=1.0)
            except Exception:
                pass

    def set_capture_rate(self, capture_rate: int) -> bool:
        with self._lock:
            if capture_rate == self._capture_rate:
                return False
            self._capture_rate = capture_rate
            process = self._arecord_process
            self._arecord_process = None
        if process is not None:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=1.0)
            except Exception:
                pass
        return True


class ArecordAudioTrack(MediaStreamTrack):
    kind = 'audio'

    def __init__(self, provider: AlsaPcmProvider, chunk_samples: int) -> None:
        super().__init__()
        self._provider = provider
        self._chunk_samples = chunk_samples
        self._process = provider.start()
        if self._process.stdout is None:
            raise RuntimeError('arecord stdout is unavailable')
        self._stdout = self._process.stdout
        self._time_base = Fraction(1, provider.sample_rate)
        self._pts = 0
        self._input_bytes_per_frame = provider.bytes_per_sample * provider.channels
        self._chunk_bytes = chunk_samples * self._input_bytes_per_frame
        self._s32_use_low_half: bool | None = None

    async def recv(self) -> AudioFrame:
        if self.readyState != 'live':
            raise MediaStreamError

        payload = await asyncio.to_thread(self._read_exact, self._chunk_bytes)
        if not payload or len(payload) < self._chunk_bytes:
            self.stop()
            raise MediaStreamError

        layout = 'mono' if self._provider.channels == 1 else 'stereo'
        frame = AudioFrame(format=self._provider.av_sample_format, layout=layout, samples=self._chunk_samples)
        frame.planes[0].update(self._convert_payload(payload))
        frame.sample_rate = self._provider.sample_rate
        frame.time_base = self._time_base
        frame.pts = self._pts
        self._pts += self._chunk_samples
        return frame

    def _convert_payload(self, payload: bytes) -> bytes:
        if self._provider.sample_format == 'S16_LE':
            return payload
        if self._provider.sample_format == 'S24_LE':
            return self._convert_s24_payload(payload)

        total_values = self._chunk_samples * self._provider.channels
        samples_32 = struct.unpack('<' + 'i' * total_values, payload)
        use_low_half = self._should_use_s32_low_half(samples_32)

        out: list[int] = []
        for sample in samples_32:
            if use_low_half:
                sample_16 = _sign_extend_16(sample & 0xFFFF)
            else:
                sample_16 = sample >> 16
            out.append(_clamp_int(sample_16, -32768, 32767))

        return struct.pack('<' + 'h' * len(out), *out)

    def _should_use_s32_low_half(self, samples_32: tuple[int, ...]) -> bool:
        if self._s32_use_low_half is not None:
            return self._s32_use_low_half

        high_peak = max((abs(sample >> 16) for sample in samples_32), default=0)
        low_peak = max((abs(_sign_extend_16(sample & 0xFFFF)) for sample in samples_32), default=0)
        signal_floor = 64

        if high_peak <= signal_floor and low_peak <= signal_floor:
            return False

        if low_peak > max(signal_floor, high_peak * 4):
            self._s32_use_low_half = True
            return True

        if high_peak > max(signal_floor, low_peak * 4):
            self._s32_use_low_half = False
            return False

        return low_peak > high_peak

    def _read_exact(self, size: int) -> bytes:
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = self._stdout.read(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b''.join(chunks)

    def _convert_s24_payload(self, payload: bytes) -> bytes:
        values = []
        for offset in range(0, len(payload), 3):
            sample = payload[offset] | (payload[offset + 1] << 8) | (payload[offset + 2] << 16)
            if sample & 0x800000:
                sample -= 0x1000000
            values.append(_clamp_int(sample >> 8, -32768, 32767))
        return struct.pack('<' + 'h' * len(values), *values)


def _sign_extend_16(value: int) -> int:
    return value - 0x10000 if value & 0x8000 else value


def _clamp_int(value: int, minimum: int, maximum: int) -> int:
    return max(minimum, min(maximum, value))


class BrowserAudioStreamer:
    """Shared audio source for browser playback."""

    def __init__(
        self,
        pcm_provider: AlsaPcmProvider,
        *,
        sample_rate: int = DEFAULT_BROWSER_AUDIO_SAMPLE_RATE,
        chunk_samples: int = DEFAULT_BROWSER_AUDIO_CHUNK_SAMPLES,
        channels: int = 2,
    ) -> None:
        self._pcm_provider = pcm_provider
        self._sample_rate = sample_rate
        self._chunk_samples = chunk_samples
        self._channels = channels
        self._lock = threading.RLock()
        self._running = False
        self._relay: MediaRelay | None = None
        self._source_track: MediaStreamTrack | None = None
        self._subscribers = 0

    @property
    def source_name(self) -> str:
        return self._pcm_provider.source_name

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._running:
                return self.snapshot()
            self._source_track = ArecordAudioTrack(self._pcm_provider, self._chunk_samples)
            self._relay = MediaRelay()
            self._running = True
            return self.snapshot()

    def set_sample_rate(self, sample_rate: int) -> bool:
        chunk_samples = sample_rate // 50
        with self._lock:
            changed = sample_rate != self._sample_rate or chunk_samples != self._chunk_samples
            if not changed:
                return False
            self._sample_rate = sample_rate
            self._chunk_samples = chunk_samples
            source_track = self._source_track
            self._running = False
            self._relay = None
            self._source_track = None
            self._subscribers = 0
        self._pcm_provider.set_capture_rate(sample_rate)
        if source_track is not None:
            source_track.stop()
        return True

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._running = False
            source_track = self._source_track
            self._relay = None
            self._source_track = None
            self._subscribers = 0
        if source_track is not None:
            source_track.stop()
        self._pcm_provider.stop()
        return self.snapshot()

    def subscribe_track(self) -> MediaStreamTrack:
        with self._lock:
            if not self._running or self._relay is None or self._source_track is None:
                raise RuntimeError('Browser audio stream is not running')
            self._subscribers += 1
            return self._relay.subscribe(self._source_track, buffered=True)

    def track_closed(self) -> None:
        with self._lock:
            if self._subscribers > 0:
                self._subscribers -= 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                'running': self._running,
                'sample_rate': self._sample_rate,
                'channels': self._channels,
                'sample_format': self._pcm_provider.sample_format,
                'chunk_samples': self._chunk_samples,
                'source': self.source_name,
                'transport': 'webrtc',
                'subscribers': self._subscribers,
                'connected': self._subscribers > 0,
            }


class WebRtcAudioTrack(MediaStreamTrack):
    kind = 'audio'

    def __init__(self, streamer: BrowserAudioStreamer, source_track: MediaStreamTrack) -> None:
        super().__init__()
        self._streamer = streamer
        self._source_track = source_track
        self._closed = False

    async def recv(self):
        return await self._source_track.recv()

    def stop(self) -> None:
        if not self._closed:
            self._closed = True
            self._source_track.stop()
            self._streamer.track_closed()
        super().stop()


class WebRtcAudioManager:
    def __init__(self, streamer: BrowserAudioStreamer) -> None:
        self._streamer = streamer
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name='webrtc-audio-loop', daemon=True)
        self._thread.start()
        self._lock = threading.RLock()
        self._peers: set[RTCPeerConnection] = set()
        self._stopping = False

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def create_answer(self, *, sdp: str, type: str) -> dict[str, str]:
        if self._loop.is_closed():
            raise RuntimeError('WebRTC audio loop is closed')
        future = asyncio.run_coroutine_threadsafe(self._create_answer(sdp=sdp, type=type), self._loop)
        return future.result(timeout=15.0)

    def close_all(self) -> None:
        if self._loop.is_closed():
            return
        future = asyncio.run_coroutine_threadsafe(self._close_all(), self._loop)
        future.result(timeout=15.0)

    def stop(self) -> None:
        if self._loop.is_closed():
            return
        self._stopping = True
        future = asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop)
        future.result(timeout=15.0)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=2.0)
        self._loop.close()

    async def _create_answer(self, *, sdp: str, type: str) -> dict[str, str]:
        if type != 'offer':
            raise ValueError('WebRTC type must be offer')
        if not self._streamer.snapshot()['running']:
            raise RuntimeError('Browser audio stream is not running')

        peer = RTCPeerConnection()
        peer.addTrack(WebRtcAudioTrack(self._streamer, self._streamer.subscribe_track()))

        with self._lock:
            self._peers.add(peer)

        @peer.on('connectionstatechange')
        async def on_connectionstatechange() -> None:
            if not self._stopping and peer.connectionState in {'failed', 'closed', 'disconnected'}:
                await self._cleanup_peer(peer)

        await peer.setRemoteDescription(RTCSessionDescription(sdp=sdp, type=type))
        answer = await peer.createAnswer()
        await peer.setLocalDescription(answer)
        await self._wait_for_ice_gathering(peer)
        local = peer.localDescription
        if local is None:
            raise RuntimeError('WebRTC answer generation failed')
        return {'sdp': local.sdp, 'type': local.type}

    async def _wait_for_ice_gathering(self, peer: RTCPeerConnection) -> None:
        if peer.iceGatheringState == 'complete':
            return

        done = self._loop.create_future()

        @peer.on('icegatheringstatechange')
        def on_icegatheringstatechange() -> None:
            if peer.iceGatheringState == 'complete' and not done.done():
                done.set_result(None)

        await asyncio.wait_for(done, timeout=5.0)

    async def _cleanup_peer(self, peer: RTCPeerConnection) -> None:
        with self._lock:
            existed = peer in self._peers
            if existed:
                self._peers.remove(peer)
        if existed:
            await self._close_peer(peer)

    async def _close_all(self) -> None:
        with self._lock:
            peers = list(self._peers)
            self._peers.clear()
        for peer in peers:
            await self._close_peer(peer)

    async def _close_peer(self, peer: RTCPeerConnection) -> None:
        if peer.connectionState != 'closed':
            await peer.close()
        await asyncio.sleep(0)

    async def _shutdown(self) -> None:
        await self._close_all()
        await asyncio.sleep(0.1)
        current = asyncio.current_task()
        pending = [task for task in asyncio.all_tasks(self._loop) if task is not current and not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
