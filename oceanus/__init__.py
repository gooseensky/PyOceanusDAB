"""Oceanus DAB module Python client library."""

from oceanus.client import OceanusClient
from oceanus.manager import RadioEvent, RadioManager, StationInfo, DabInfo, FmInfo
from oceanus.events import (
    DlsCommandChangedData,
    FrequencyChangedData,
    MotDebugData,
    MotDataGroupChunk,
    MotObjectData,
    OceanusEvent,
    ProgramNameChangedData,
    ProgramTextChangedData,
    SignalQualityChangedData,
    ServiceUpdatedData,
    StatusChangedData,
)
from oceanus.exceptions import (
    CommandRejectedError,
    InitializationError,
    OceanusError,
    OceanusTimeoutError,
    ProtocolFrameError,
    SerialConnectionError,
    SerialNotOpenError,
    UnexpectedResponseError,
)
from oceanus.models import DabProgramInfo, PlaybackStatus
from oceanus.protocol import (
    ChangeEventFlag,
    GpioDriveStrength,
    GpioLevel,
    GpioPinFunction,
    Mode,
    ModuleVersion,
    PlayingStatus,
    ProgramNameVariant,
    ProgramType,
    SearchDirection,
)
from oceanus.transport import OceanusTransport, SerialPortInfo, SerialSettings

__all__ = [
    # Manager (high-level API)
    "RadioManager",
    "RadioEvent",
    "StationInfo",
    "DabInfo",
    "FmInfo",
    # Client (low-level API)
    "OceanusClient",
    "OceanusTransport",
    "SerialPortInfo",
    "SerialSettings",
    # Events
    "OceanusEvent",
    "StatusChangedData",
    "ProgramNameChangedData",
    "ProgramTextChangedData",
    "DlsCommandChangedData",
    "MotDebugData",
    "MotDataGroupChunk",
    "MotObjectData",
    "FrequencyChangedData",
    "ServiceUpdatedData",
    "SignalQualityChangedData",
    # Models
    "PlaybackStatus",
    "DabProgramInfo",
    # Protocol types
    "Mode",
    "ModuleVersion",
    "PlayingStatus",
    "ProgramType",
    "ProgramNameVariant",
    "SearchDirection",
    "ChangeEventFlag",
    "GpioLevel",
    "GpioPinFunction",
    "GpioDriveStrength",
    # Exceptions
    "OceanusError",
    "CommandRejectedError",
    "InitializationError",
    "OceanusTimeoutError",
    "ProtocolFrameError",
    "SerialConnectionError",
    "SerialNotOpenError",
    "UnexpectedResponseError",
]
