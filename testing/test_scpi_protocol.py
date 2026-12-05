"""Unit tests for the SCPI protocol definition (encoders, the channel list parser and the command table)."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

import pytest

import scpi_protocol
from testing.fake_wlm import FakeWlmDll
from wmControl.wavemeter import Wavemeter
from wmControl.wlmConst import (
    HighSignalError,
    LowSignalError,
    NoValueError,
    NoWavemeterAvailable,
    WavemeterException,
    WavemeterType,
)


@pytest.mark.parametrize(
    "exception, error_code, description, message",
    [
        (scpi_protocol.InvalidSyntaxException, -102, "Invalid syntax", "-102,INVALID SYNTAX"),
        (scpi_protocol.CommandHeaderError, -110, "Command header error", "-110,COMMAND HEADER ERROR"),
        (
            scpi_protocol.UnexpectedNumberOfParameterException,
            -115,
            "Unexpected number of parameters",
            "-115,UNEXPECTED NUMBER OF PARAMETERS",
        ),
        (scpi_protocol.DataOutOfRangeException, -222, "Data out of range", "-222,DATA OUT OF RANGE"),
        (scpi_protocol.TooMuchDataException, -223, "Too much data", "-223,TOO MUCH DATA"),
        (scpi_protocol.HardwareErrorException, -240, "Hardware error", "-240,HARDWARE ERROR"),
        (scpi_protocol.InputBufferOverrunException, -363, "Input buffer overrun", "-363,INPUT BUFFER OVERRUN"),
    ],
)
def test_scpi_exceptions(exception: type[scpi_protocol.ScpiException], error_code: int, description: str, message: str):
    exc = exception()

    assert isinstance(exc, scpi_protocol.ScpiException)
    assert exc.error_code == error_code
    assert exc.error_description == description
    assert str(exc) == message


def test_custom_scpi_exception():
    exc = scpi_protocol.ScpiException(error_code=-350, error_description="Queue overflow")

    assert (exc.error_code, exc.error_description, str(exc)) == (-350, "Queue overflow", "-350,QUEUE OVERFLOW")


def test_encode_idn():
    assert scpi_protocol._encode_idn((WavemeterType.ws8, 4711, (7, 1234))) == "HIGHFINESSE,WS8,4711,7.1234"


@pytest.mark.parametrize(
    "value, expected",
    [
        (5, "5"),
        (1.5, "1.5"),
        (Decimal("632.99100000"), "632.99100000"),
        # NaN, +INF and -INF are mapped to the values defined by SCPI-99
        (float("nan"), "9.91E+37"),
        (Decimal("NaN"), "9.91E+37"),
        (float("inf"), "9.9E+37"),
        (Decimal("Infinity"), "9.9E+37"),
        (float("-inf"), "-9.9E+37"),
        (Decimal("-Infinity"), "-9.9E+37"),
    ],
)
def test_map_to_scpi_value(value: int | float | Decimal, expected: str):
    assert scpi_protocol._map_to_scpi_value(value) == expected


@pytest.mark.parametrize(
    "values, expected",
    [
        (8, "8"),
        (Decimal("23.5"), "23.5"),
        (float("nan"), "9.91E+37"),
        ([0], "0"),
        ([Decimal("1.5"), Decimal("NaN"), 3], "1.5,9.91E+37,3"),
        ((value for value in (1.0, float("inf"))), "1.0,9.9E+37"),
        ([], ""),
    ],
)
def test_encode_number(values: Any, expected: str):
    assert scpi_protocol._encode_number(values) == expected


@pytest.mark.parametrize(
    "scpi_channel_list, result",
    [
        ("(@9)", [8]),
        ("(@3:3)", [2]),
        ("(@1:64)", list(range(64))),
        ("(@64:1)", list(range(63, -1, -1))),
        ("(@" + ",".join(["1"] * 64) + ")", [0] * 64),
        ("(@1:32,33:64)", list(range(64))),
        # Channels are not limited by the parser, but when querying the wavemeter
        ("(@1000)", [999]),
    ],
)
def test_channel_list_parser_accepts(scpi_channel_list: str, result: list[int]):
    assert scpi_protocol._parse_channel_list(scpi_channel_list) == result


@pytest.mark.parametrize(
    "scpi_channel_list, exception",
    [
        # Channels are numbered starting at 1
        ("(@0)", scpi_protocol.DataOutOfRangeException),
        ("(@1,0)", scpi_protocol.DataOutOfRangeException),
        ("(@0:2)", scpi_protocol.DataOutOfRangeException),
        ("(@2:0)", scpi_protocol.DataOutOfRangeException),
        # More than MAX_CHANNEL_LIST_LENGTH channels
        ("(@1:65)", scpi_protocol.TooMuchDataException),
        ("(@65:1)", scpi_protocol.TooMuchDataException),
        ("(@1:99999999999)", scpi_protocol.TooMuchDataException),
        ("(@99999999999:1)", scpi_protocol.TooMuchDataException),
        ("(@1:64,1)", scpi_protocol.TooMuchDataException),
        ("(@1:33,1:33)", scpi_protocol.TooMuchDataException),
        ("(@" + ",".join(["1"] * 65) + ")", scpi_protocol.TooMuchDataException),
        # Malformed lists
        ("", scpi_protocol.CommandHeaderError),
        ("(@)", scpi_protocol.CommandHeaderError),
        ("(@1,)", scpi_protocol.CommandHeaderError),
        ("(@,1)", scpi_protocol.CommandHeaderError),
        ("(@:1)", scpi_protocol.CommandHeaderError),
        ("(@1:2:3)", scpi_protocol.CommandHeaderError),
        ("(@-1)", scpi_protocol.CommandHeaderError),
        ("(@1) ", scpi_protocol.CommandHeaderError),
    ],
)
def test_channel_list_parser_rejects(scpi_channel_list: str, exception: type[scpi_protocol.ScpiException]):
    with pytest.raises(exception):
        scpi_protocol._parse_channel_list(scpi_channel_list)


def test_channel_list_limit_is_documented_value():
    # The README documents these limits
    assert scpi_protocol.MAX_CHANNEL_LIST_LENGTH == 64
    assert scpi_protocol.MAX_CHANNELS == 9


class ChannelFunction:
    """A fake wavemeter getter, that returns (or raises) the value configured for the channel."""

    def __init__(self, results: dict[int, Any]) -> None:
        self.results = results
        self.calls: list[int] = []

    async def __call__(self, channel: int) -> Any:
        self.calls.append(channel)
        await asyncio.sleep(0)
        result = self.results[channel]
        if isinstance(result, BaseException):
            raise result
        return result


async def test_query_channel_returns_results_in_request_order():
    function = ChannelFunction({0: Decimal("1"), 1: Decimal("2"), 8: Decimal("9")})

    assert await scpi_protocol._query_channel(function, iter([8, 0, 1, 0])) == [
        Decimal("9"),
        Decimal("1"),
        Decimal("2"),
        Decimal("1"),
    ]
    assert function.calls == [8, 0, 1, 0]


async def test_query_channel_without_channels():
    function = ChannelFunction({})

    assert await scpi_protocol._query_channel(function, []) == []
    assert function.calls == []


@pytest.mark.parametrize("error", [NoValueError("no value"), LowSignalError("low"), HighSignalError("high")])
async def test_query_channel_maps_missing_values_to_nan(error: WavemeterException):
    function = ChannelFunction({0: Decimal("1"), 1: error, 2: Decimal("3")})

    results = await scpi_protocol._query_channel(function, [0, 1, 2])

    assert results[0] == Decimal("1")
    assert results[1].is_nan()
    assert results[2] == Decimal("3")


@pytest.mark.parametrize("channels", [[-1], [9], [0, 9], [0, 1, 1000]])
async def test_query_channel_rejects_invalid_channels_without_querying(channels: list[int]):
    function = ChannelFunction({0: Decimal("1"), 1: Decimal("2")})

    with pytest.raises(scpi_protocol.DataOutOfRangeException):
        await scpi_protocol._query_channel(function, channels)
    assert function.calls == []


async def test_query_channel_maps_value_error_of_the_bindings():
    function = ChannelFunction({0: Decimal("1"), 1: ValueError("Invalid channel number: 1")})

    with pytest.raises(scpi_protocol.DataOutOfRangeException):
        await scpi_protocol._query_channel(function, [0, 1])


@pytest.mark.parametrize(
    "error", [NoWavemeterAvailable("gone"), WavemeterException("generic"), RuntimeError("bug"), TimeoutError()]
)
async def test_query_channel_raises_other_errors(error: Exception):
    function = ChannelFunction({0: Decimal("1"), 1: error})

    with pytest.raises(type(error)) as exc_info:
        await scpi_protocol._query_channel(function, [0, 1])
    assert exc_info.value is error


@pytest.fixture
def protocol(fake_dll: FakeWlmDll):
    return scpi_protocol.create_scpi_protocol(Wavemeter(4711, application_path=None, dll_path="unused"))


@pytest.mark.parametrize(
    "command",
    ["*CLS", "*ESE", "*ESR", "*OPC", "*RST", "*SRE", "*STB", "*TST", "*WAI"],
)
def test_mandatory_commands_are_registered_but_not_implemented(protocol, command: str):
    # Only the description of the command is registered
    assert isinstance(protocol[command], str)
    assert isinstance(protocol[command.lower()], str)


@pytest.mark.parametrize(
    "aliases",
    [
        ("*IDN", "*idn"),
        ("MEAS:WAVE", "MEASURE:WAVELENGTH", "meas:wave", ":MEAS:WAVE", "Measure:Wave"),
        ("MEAS:FREQ", "MEASURE:FREQUENCY", "measure:freq"),
        ("MEAS:TEMP", "MEASURE:TEMPERATURE"),
        ("ROUT:CLOS:STAT", "ROUTE:CLOSE:STATE"),
        ("FETC:CH:COUNT", "FETCH:CHANNEL:COUNT"),
        ("CAL:WAVE", "CAL:WAVE:POST", "CALIBRATION:WAVELENGTH:POSTCAL"),
        ("CAL:WAVE:PREC", "CALIBRATION:WAVELENGTH:PRECAL"),
    ],
)
def test_implemented_queries(protocol, aliases: tuple[str, ...]):
    command = protocol[aliases[0]]

    # Short and long forms resolve to the same command and all commands are read-only
    assert all(protocol[alias] is command for alias in aliases)
    assert callable(command["get"])
    assert callable(command["encode"])
    assert callable(command["decode"])
    assert "set" not in command


@pytest.mark.parametrize("command", ["*OPT", "MEAS", "MEAS:WAVELENGTHS", "MEAS:POW", "CAL:WAVE:POST:X", "SYST:ERR", ""])
def test_unknown_commands(protocol, command: str):
    with pytest.raises(KeyError):
        protocol[command]  # pylint: disable=pointless-statement


async def test_protocol_queries_the_wavemeter(protocol, fake_dll: FakeWlmDll):
    """Call the commands the same way the server does, but without a network connection."""

    async def query(name: str, args: str = "") -> str:
        command = protocol[name]
        call_args = (command["decode"](args),) if args else ()
        return command["encode"](await command["get"](*call_args))

    # The first wavemeter to connect creates the lock used by all queries
    Wavemeter._lock = asyncio.Lock()
    fake_dll.switcher_channel = 3

    assert await query("*IDN") == "HIGHFINESSE,WS8,4711,7.1234"
    assert await query("MEAS:WAVE", "(@1,2,3)") == "6.325E-7,7.8025E-7,9.91E+37"
    assert await query("MEAS:FREQ", "(@2,1)") == "3.8425E+14,4.735E+14"
    assert await query("MEAS:TEMP") == "23.5"
    assert await query("ROUT:CLOS:STAT") == "(@3)"
    assert await query("FETC:CH:COUNT") == "8"
    assert await query("CAL:WAVE") == "633"
    assert await query("CAL:WAVE:PREC") == "632.75"
    assert fake_dll.active_wavemeter == 4711
