from __future__ import annotations

from dataclasses import dataclass

from oceanus.protocol import ChangeEventFlag, PlayingStatus


@dataclass(frozen=True)
class PlaybackStatus:
    """Current playback state and pending-change flags returned by the device."""

    status: PlayingStatus
    event_flags: ChangeEventFlag


@dataclass(frozen=True)
class DabProgramInfo:
    """DAB service metadata for a specific program index."""

    service_component_number: int
    service_component_id: int
    service_id: int
    ensemble_id: int
