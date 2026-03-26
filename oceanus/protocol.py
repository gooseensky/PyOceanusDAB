from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import IntEnum, IntFlag

START_BYTE = 0xFE
END_BYTE = 0xFD
DEFAULT_SESSION_ID = 0x00


class CommandType(IntEnum):
    SYSTEM = 0x00
    STREAM = 0x01
    MOT = 0x03
    GPIO = 0x08


class AckType(IntEnum):
    ACK = 0x00


class AckCommand(IntEnum):
    ACK = 0x01
    NAK = 0x02


class NakError(IntEnum):
    UNKNOWN = 0xFF
    INDEX_OUT_OF_RANGE = 0xFE
    NO_SUPPORT_MODE = 0xFD
    NO_SUPPORT_PLAY_STATUS = 0xFC
    NO_SUPPORT_FW = 0xFB
    NO_DATA = 0xFA
    DATA_NO_UPDATE = 0xF9
    PARAMETER_INCORRECT = 0xF8


class SystemCommand(IntEnum):
    GET_SYS_READY = 0x00
    RESET = 0x01
    GET_MODULE_VERSION = 0x06


class ModuleVersion(IntEnum):
    T4A = 0
    T4B = 1
    T4C = 2
    T4E = 3


class StreamCommand(IntEnum):
    PLAY = 0x00
    STOP = 0x02
    SEARCH = 0x03
    AUTO_SEARCH = 0x04
    GET_PLAY_STATUS = 0x10
    GET_PLAY_INDEX = 0x12
    GET_TOTAL_PROGRAMS = 0x13
    GET_SAMPLING_RATE = 0x18
    SET_STEREO_MODE = 0x20
    SET_VOLUME = 0x22
    GET_PROGRAM_TYPE = 0x2C
    GET_PROGRAM_NAME = 0x2D
    GET_PROGRAM_TEXT = 0x2E
    GET_ENSEMBLE_NAME = 0x41
    GET_SERVICE_NAME = 0x42
    GET_DLS_CMD = 0x43
    GET_DAB_FREQUENCY = 0x46
    GET_SIGNAL_QUALITY = 0x48
    GET_PROGRAM_INFO = 0x49
    GET_RDS_PI_CODE = 0x68


class MotCommand(IntEnum):
    GET_MOT_DATA = 0x00
    GET_SERVICE_APPLICATION_TYPE = 0x01
    SET_USER_APP_TYPE = 0x02
    RETRANSMIT_GROUP = 0x02
    GET_PACKET_RAW_LENGTH = 0x03


class StreamSamplingRate(IntEnum):
    KHZ_32 = 1
    KHZ_24 = 2
    KHZ_48 = 3

    @property
    def hz(self) -> int:
        return {
            StreamSamplingRate.KHZ_32: 32000,
            StreamSamplingRate.KHZ_24: 24000,
            StreamSamplingRate.KHZ_48: 48000,
        }[self]


class GpioCommand(IntEnum):
    SET_FUNCTION = 0x00
    SET_LEVEL = 0x01
    GET_LEVEL = 0x02


class GpioPinFunction(IntEnum):
    DATA_IN = 0
    DATA_OUT = 1
    MUTE = 2
    I2S_DATA_IN = 3
    I2S_LRCLK_IN = 4
    I2S_SSCLK_IN = 5
    I2S_BCLK_IN = 6
    I2S_DATA_OUT = 7
    I2S_LRCLK_OUT = 8
    I2S_SSCLK_OUT = 9
    I2S_BCLK_OUT = 10
    SPDIF_OUT = 11
    SPI_DO = 12
    SPI_CLK = 13
    SPI_CS = 14
    SPI_DI = 15


class GpioDriveStrength(IntEnum):
    MA_2 = 0
    MA_4 = 1
    MA_6 = 2
    MA_8 = 3


class Mode(IntEnum):
    DAB = 0
    FM = 1


class SearchDirection(IntEnum):
    BACKWARD = 0
    FORWARD = 1


class ProgramNameVariant(IntEnum):
    SHORT = 0
    LONG = 1


class PlayingStatus(IntEnum):
    PLAYING = 0
    SEARCHING = 1
    TUNNING = 2
    STOP = 3


class ProgramType(IntEnum):
    NA = 0
    NEWS = 1
    CURRENT_AFFAIRS = 2
    INFORMATION = 3
    SPORT = 4
    EDUCATION = 5
    DRAMA = 6
    ARTS = 7
    SCIENCE = 8
    TALK = 9
    POP_MUSIC = 10
    ROCK_MUSIC = 11
    EASY_LISTENING = 12
    LIGHT_CLASSICAL = 13
    CLASSICAL_MUSIC = 14
    OTHER_MUSIC = 15
    WEATHER = 16
    FINANCE = 17
    CHILDRENS = 18
    FACTUAL = 19
    RELIGION = 20
    PHONE_IN = 21
    TRAVEL = 22
    LEISURE = 23
    JAZZ_AND_BLUES = 24
    COUNTRY_MUSIC = 25
    NATIONAL_MUSIC = 26
    OLDIES_MUSIC = 27
    FOLK_MUSIC = 28
    DOCUMENTARY = 29
    UNDEFINED_30 = 30
    UNDEFINED_31 = 31


class ChangeEventFlag(IntFlag):
    PROGRAM_NAME_CHANGE = 1 << 0
    PROGRAM_TEXT_CHANGE = 1 << 1
    DLS_COMMAND_CHANGE = 1 << 2
    STEREO_MODE_CHANGE = 1 << 3
    SERVICE_UPDATE = 1 << 4
    SORT_CHANGE = 1 << 5
    FREQUENCY_CHANGE = 1 << 6
    TIME_CHANGE = 1 << 7


ANTENNA_PIN = 11

# DAB board I2S GPIO pin numbers from the reference firmware implementation.
I2S_DATA_PIN = 43
I2S_LRCLK_PIN = 55
I2S_SSCLK_PIN = 54
I2S_BCLK_PIN = 53


class GpioLevel(IntEnum):
    LOW = 0x00
    HIGH = 0x01


@dataclass(frozen=True)
class ProtocolMessage:
    """A framed Oceanus protocol message."""

    command_type: int
    command_id: int
    payload: bytes = b""
    session_id: int = DEFAULT_SESSION_ID

    def encode(self) -> bytes:
        header = struct.pack(
            ">BBBBH",
            START_BYTE,
            self.command_type,
            self.command_id,
            self.session_id,
            len(self.payload),
        )
        return header + self.payload + bytes([END_BYTE])
