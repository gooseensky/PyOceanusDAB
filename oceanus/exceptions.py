class OceanusError(Exception):
    """Base exception for all Oceanus errors."""


class SerialConnectionError(OceanusError):
    """Raised when serial communication fails."""


class SerialNotOpenError(SerialConnectionError):
    """Raised when attempting I/O on a closed serial connection."""


class OceanusTimeoutError(OceanusError):
    """Raised when a protocol operation times out."""


class ProtocolFrameError(OceanusError):
    """Raised when a received frame is malformed."""


class UnexpectedResponseError(OceanusError):
    """Raised when a valid frame does not match the expected response."""


class CommandRejectedError(OceanusError):
    """Raised when the device responds with NAK for a command."""


class InitializationError(OceanusError):
    """Raised when device initialization fails."""
