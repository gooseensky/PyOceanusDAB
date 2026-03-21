"""Oceanus DAB module Python client library."""

from oceanus.client import OceanusClient
from oceanus.events import (
    FrequencyChangedData,
    OceanusEvent,
    ProgramNameChangedData,
    ProgramTextChangedData,
    ServiceMetadataSnapshot,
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
)
from oceanus.transport import OceanusTransport, SerialPortInfo, SerialSettings

__all__ = [
    # Client
    "OceanusClient",
    "OceanusTransport",
    "SerialPortInfo",
    "SerialSettings",
    # Events
    "OceanusEvent",
    "StatusChangedData",
    "ProgramNameChangedData",
    "ProgramTextChangedData",
    "FrequencyChangedData",
    "ServiceUpdatedData",
    "ServiceMetadataSnapshot",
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
