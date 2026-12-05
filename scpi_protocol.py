from __future__ import annotations

import asyncio
import re
from decimal import Decimal
from functools import partial
from typing import Callable, Iterable

from scpi import Cmd, Commands

from wmControl.wavemeter import Wavemeter
from wmControl.wlmConst import NoValueError, SignalError, WavemeterException, WavemeterType


class ScpiException(Exception):
    """Syntax errors of scpi-command. See also SCPI-Volume 2-Command Reference page 517 and 520ff."""

    @property
    def error_code(self) -> int:
        return self.__error_code

    @property
    def error_description(self) -> str:
        return self.__error_description

    def __init__(self, error_code: int, error_description: str):
        self.__error_code = error_code
        self.__error_description = error_description

    def __str__(self):
        return f"{self.__error_code},{self.__error_description.upper()}"


class InvalidSyntaxException(ScpiException):
    """Invalid syntax"""

    def __init__(self):
        super().__init__(error_code=-102, error_description="Invalid syntax")


class CommandHeaderError(ScpiException):
    """An unspecified error was detected in the header."""

    def __init__(self):
        super().__init__(error_code=-110, error_description="Command header error")


class UnexpectedNumberOfParameterException(ScpiException):
    """Too many or few parameters."""

    def __init__(self):
        super().__init__(error_code=-115, error_description="Unexpected number of parameters")


class DataOutOfRangeException(ScpiException):
    """A parameter is outside the legal range of the device."""

    def __init__(self):
        super().__init__(error_code=-222, error_description="Data out of range")


class HardwareErrorException(ScpiException):
    """The command could not be executed, because of a problem with the device."""

    def __init__(self):
        super().__init__(error_code=-240, error_description="Hardware error")


class InputBufferOverrunException(ScpiException):
    """A request line is longer than the input buffer of the server."""

    def __init__(self):
        super().__init__(error_code=-363, error_description="Input buffer overrun")


class TooMuchDataException(ScpiException):
    """The request contains more data than the device can handle."""

    def __init__(self):
        super().__init__(error_code=-223, error_description="Too much data")


def _encode_idn(value: tuple[WavemeterType, int, tuple[int, int]]) -> str:
    wavemeter, serial, software_version = value
    return f"HighFinesse,{wavemeter.name},{serial},{software_version[0]}.{software_version[1]}".upper()


def _map_to_scpi_value(value: int | float | Decimal) -> str:
    if value != value:
        # Test for NaN and replace it with "9.91e37" as per SCPI-99
        return str(Decimal("9.91e37"))
    if float(value) == float("inf"):
        return str(Decimal("9.9e37"))
    if float(value) == float("-inf"):
        return str(Decimal("-9.9e37"))
    return str(value)


def _encode_number(values: int | float | Decimal | Iterable[float] | Iterable[float] | Iterable[Decimal]) -> str:
    try:
        # TODO: Map +INF and -INF as well
        values = map(_map_to_scpi_value, values)
    except TypeError:
        # if values is not a list
        values = (_map_to_scpi_value(values),)

    return ",".join(values)


def _encode_channel_list(channels: Iterable[int]) -> str:
    """
    Encode zero-based channel indices as a SCPI channel list, which numbers the channels starting at 1.
    See page 8-4 of the SCPI-99 "syntax and style" handbook of the SCPI standard.
    """
    return f"(@{','.join(str(channel + 1) for channel in channels)})"


# matches channel_lists. See page 8-4 of the SCPI-99 "syntax and style" handbook of the SCPI standard
# https://www.ivifoundation.org/docs/scpi-99.pdf
match_channel_list = re.compile(r"^\(@([\d,:]+)\)$")
match_channel = re.compile(r"^(?:\d+|\d+:\d+)$")

# The maximum number of channels, that can be queried with a single request. The channel list is supplied by the
# (untrusted) client, so its size must be checked *before* expanding a range like (@1:99999999999).
MAX_CHANNEL_LIST_LENGTH = 64


def _parse_channel_list(channels: str) -> list[int]:
    """
    Takes a channel list in SCPI 99 syntax and returns an ordered list of integers. The list is order sensitive. For
    more details see Volume 1: Syntax and Style of the SCPI standard at https://www.ivifoundation.org/docs/scpi-99.pdf,
    page 8-3.
    Parameters
    ----------
    channels: str
        SCPI formatted channel_list string
    Returns
    -------
    list of int
        A list of integers containing the parsed channels.
    Raises
    ------
    CommandHeaderError
        If the channel list is malformed.
    DataOutOfRangeException
        If a channel number is less than 1.
    TooMuchDataException
        If the list contains more than MAX_CHANNEL_LIST_LENGTH channels.
    """
    sanitized_channels = match_channel_list.match(channels)
    if sanitized_channels is None:
        raise CommandHeaderError()

    parsed_channels = []
    for channel in sanitized_channels.group(1).split(","):
        if match_channel.match(channel) is None:
            raise CommandHeaderError()

        try:
            parsed_channels.append(int(channel))
        except ValueError:
            # The channel is a list not an int
            channel_range = list(map(int, channel.split(":")))
            # Reject oversized ranges before expanding them
            if abs(channel_range[1] - channel_range[0]) >= MAX_CHANNEL_LIST_LENGTH:
                raise TooMuchDataException() from None
            # Test if the list is ascending or descending
            if channel_range[1] >= channel_range[0]:
                channel_range[1] += 1
                parsed_channels.extend(range(*channel_range))
            else:
                channel_range[1] -= 1
                parsed_channels.extend(range(*channel_range, -1))

        if len(parsed_channels) > MAX_CHANNEL_LIST_LENGTH:
            raise TooMuchDataException()

    # SCPI channels are numbered starting at 1
    if any(channel < 1 for channel in parsed_channels):
        raise DataOutOfRangeException()

    # The Wavemeter lib uses zero-based numbering
    return [channel - 1 for channel in parsed_channels]


# The number of channels supported by the wavemeter library. The library uses the (zero-based) channels 0 to 8.
MAX_CHANNELS = 9


async def _query_channel(
    function: Callable, channels: Iterable[int]
) -> Iterable[int] | Iterable[float] | Iterable[Decimal]:
    channels = list(channels)
    if not all(0 <= channel < MAX_CHANNELS for channel in channels):
        raise DataOutOfRangeException()
    coros = [function(channel) for channel in channels]

    # results = await asyncio.gather(*coros)
    # return results
    # results = []
    # for coro in asyncio.as_completed(coros):
    #     try:
    #         results.append(await coro)
    #     except LowSignalError:
    #         results.append("-1")

    results = await asyncio.gather(*coros, return_exceptions=True)
    for i in range(len(results)):
        if isinstance(results[i], NoValueError):
            results[i] = Decimal("NaN")
            continue
        if isinstance(results[i], SignalError):
            results[i] = Decimal("NaN")
            continue
        if isinstance(results[i], ValueError):
            # The channel number was rejected by the wavemeter bindings
            raise DataOutOfRangeException()
        if isinstance(results[i], BaseException):
            # Do not return an exception as a result
            raise results[i]

    return results


IDNCmd = partial(Cmd, encode=_encode_idn, decode=lambda x: x, doc="identification query")
ChannelListCmdR = partial(Cmd, encode=_encode_channel_list)
NumberCmdR = partial(Cmd, encode=_encode_number)


def create_scpi_protocol(wavemeter: Wavemeter) -> Commands:
    """
    Creates for every wavemeter a dictionary of commands.

    Parameter
    ---------
    wavemeter: Wavemeter
        Device which receive commands.
    """
    return Commands(
        {
            # Mandatory commands.
            "*CLS": "Clear Status Command",
            "*ESE": "Standard Event Status Enable Command",
            "*ESR": "Standard Event Status Register Query",
            "*IDN": IDNCmd(get=wavemeter.get_wavemeter_info),
            "*OPC": "Operation Complete Command",
            "*RST": "Reset Command",  # No switcher mode active? Setting wavelength measurement to vacuum wavelength? ...
            "*SRE": "Service Request Enable Command",
            "*STB": "Read Status Byte Query",
            "*TST": "Self-Test Query",
            "*WAI": "Wait-to-Continue Command",
            # Device specific commands.
            "MEASure:WAVElength": NumberCmdR(
                decode=_parse_channel_list,
                get=partial(_query_channel, wavemeter.get_wavelength),
                doc="wavelength measurement query",
            ),  # wavelength of specific channel
            # Note for thesis: Calling wavelength and right after frequency leads to two different measurements.
            "MEASure:FREQuency": NumberCmdR(
                decode=_parse_channel_list,
                get=partial(_query_channel, wavemeter.get_frequency),
                doc="frequency measurement query",
            ),
            "MEASure:TEMPerature": NumberCmdR(decode=lambda x: x, get=wavemeter.get_temperature),
            "ROUTe:CLOSe:STATe": ChannelListCmdR(
                decode=lambda x: x, get=wavemeter.get_channel, doc="active switcher channel query"
            ),
            "FETCh:CHannel:COUNT": NumberCmdR(decode=lambda x: x, get=wavemeter.get_channel_count),
            "CALibration:WAVElength[:POSTcal]": NumberCmdR(
                decode=lambda x: x, get=partial(wavemeter.get_calibration_wavelength, False)
            ),
            "CALibration:WAVElength:PRECal": NumberCmdR(
                decode=lambda x: x, get=partial(wavemeter.get_calibration_wavelength, True)
            ),
        }
    )
