"""
End-to-end tests of the SCPI server. The clients talk to the server via real TCP connections on the loopback interface,
while the wavemeter library is replaced by a fake.
"""

from __future__ import annotations

import asyncio
import logging
import os
import runpy
import socket
import struct
import sys
from ipaddress import ip_interface
from typing import Any, AsyncIterator, Callable

import decouple
import pytest
import pytest_asyncio
from scpi import Cmd

import server
from _version import __version__
from scpi_protocol import InputBufferOverrunException
from testing.conftest import TIMEOUT, event_bus_subscribers, wait_for_subscribers, with_timeout
from testing.fake_wlm import DEFAULT_PRODUCT_ID, FakeWlmDll
from wmControl import wlmConst
from wmControl.wavemeter import Wavemeter, wavemeter_callback_pointer
from wmControl.wlmConst import MeasureMode

OTHER_PRODUCT_ID = 536
IDN_REPLY = "HIGHFINESSE,WS8,4711,7.1234"
# The SCPI representation of NaN, which is returned for channels without a valid measurement
NAN = "9.91E+37"


class Client:
    """A SCPI client connected to the server."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer

    @classmethod
    async def connect(cls, port: int, host: str = "127.0.0.1") -> Client:
        return cls(*await with_timeout(asyncio.open_connection(host, port)))

    async def send(self, data: str | bytes) -> None:
        self.writer.write(data.encode() if isinstance(data, str) else data)
        await with_timeout(self.writer.drain())

    async def readline(self) -> str:
        """Read one reply. Returns an empty string if the server has closed the connection."""
        return (await with_timeout(self.reader.readline())).decode()

    async def query(self, request: str) -> str:
        await self.send(request + "\n")
        reply = await self.readline()
        assert reply.endswith("\n"), f"Incomplete reply: {reply!r}"
        return reply[:-1]

    async def read_until_closed(self) -> list[str]:
        """Read all replies until the server closes the connection."""
        return (await with_timeout(self.reader.read())).decode().splitlines()

    async def assert_ignored(self, request: str | bytes) -> None:
        """
        Make sure the server does not reply to `request`. The replies are sent in the order of the requests, so the
        next reply must be the reply to the query sent after the request.
        """
        await self.send(request)
        assert await self.query("*IDN?") == IDN_REPLY

    def reset(self) -> None:
        """Abort the connection with a TCP RST instead of closing it."""
        # struct linger consists of two ints on POSIX systems and of two shorts on Windows
        linger = struct.pack("hh" if os.name == "nt" else "ii", 1, 0)
        self.writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
        self.writer.transport.abort()

    async def close(self) -> None:
        self.writer.close()
        try:
            await with_timeout(self.writer.wait_closed())
        except OSError:
            pass


class ScpiServer:
    """A server using the client handler of the application to serve a wavemeter on a free port."""

    def __init__(self, wavemeter: Wavemeter) -> None:
        self.wavemeter = wavemeter
        self.handler_tasks: list[asyncio.Task] = []
        self.clients: list[Client] = []
        self.server: asyncio.Server | None = None

    @property
    def port(self) -> int:
        return self.server.sockets[0].getsockname()[1]

    async def start(self) -> None:
        handler = server.create_client_handler(self.wavemeter)

        async def tracked_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            self.handler_tasks.append(asyncio.current_task())
            await handler(reader, writer)

        self.server = await asyncio.start_server(
            tracked_handler, host="127.0.0.1", port=0, limit=server.MAX_LINE_LENGTH
        )

    async def connect(self) -> Client:
        """Connect a new client and wait until the server has accepted it."""
        handler_count = len(self.handler_tasks)
        client = await Client.connect(self.port)
        self.clients.append(client)

        async def wait_for_handler() -> None:
            while len(self.handler_tasks) == handler_count:
                await asyncio.sleep(0.001)

        await with_timeout(wait_for_handler())
        return client

    async def wait_for_handlers(self) -> list[Any]:
        """Wait until the server is done with all clients. Returns the results (None) or exceptions of the handlers."""
        return await with_timeout(asyncio.gather(*self.handler_tasks, return_exceptions=True))

    async def stop(self) -> None:
        for client in self.clients:
            await client.close()
        self.server.close()
        for task in self.handler_tasks:
            task.cancel()
        await self.wait_for_handlers()
        await with_timeout(self.server.wait_closed())


@pytest_asyncio.fixture
async def scpi_server(fake_dll: FakeWlmDll) -> AsyncIterator[ScpiServer]:
    async with Wavemeter(DEFAULT_PRODUCT_ID, application_path=None, dll_path="unused") as wavemeter:
        scpi_server = ScpiServer(wavemeter)
        await scpi_server.start()
        try:
            yield scpi_server
        finally:
            await scpi_server.stop()


@pytest_asyncio.fixture
async def client(scpi_server: ScpiServer) -> Client:
    return await scpi_server.connect()


def messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == server.__name__]


# The SCPI commands


@pytest.mark.parametrize(
    "request_, reply",
    [
        ("*IDN?", IDN_REPLY),
        ("*idn?", IDN_REPLY),
        ("MEAS:WAVE? (@1)", "6.325E-7"),
        ("MEAS:WAVE? (@2)", "7.8025E-7"),
        ("MEASURE:WAVELENGTH? (@1,2)", "6.325E-7,7.8025E-7"),
        ("measure:wavelength? (@2,1,2)", "7.8025E-7,6.325E-7,7.8025E-7"),
        (":MEAS:WAVE? (@2:1)", "7.8025E-7,6.325E-7"),
        ("MEAS:FREQ? (@1)", "4.735E+14"),
        ("MEASure:FREQuency? (@2,1)", "3.8425E+14,4.735E+14"),
        ("MEAS:TEMP?", "23.5"),
        ("MEASURE:TEMPERATURE?", "23.5"),
        ("FETC:CH:COUNT?", "8"),
        ("FETCH:CHANNEL:COUNT?", "8"),
        ("CAL:WAVE?", "633"),
        ("CAL:WAVE:POST?", "633"),
        ("CALIBRATION:WAVELENGTH:POSTCAL?", "633"),
        ("CAL:WAVE:PREC?", "632.75"),
        # Line endings and surrounding whitespace are ignored
        ("*IDN?\r", IDN_REPLY),
        ("  MEAS:TEMP?  ", "23.5"),
    ],
)
async def test_query(client: Client, request_: str, reply: str):
    assert await client.query(request_) == reply


async def test_channels_without_a_measurement_return_nan(client: Client, fake_dll: FakeWlmDll):
    fake_dll.wavelengths = {1: 632.5, 3: wlmConst.ErrLowSignal, 4: wlmConst.ErrBigSignal, 5: 780.25}
    fake_dll.frequencies = {2: 384.25}

    # Channel 2 has no value (ErrNoValue), channel 3 is underexposed and channel 4 is overexposed
    assert await client.query("MEAS:WAVE? (@1:5)") == f"6.325E-7,{NAN},{NAN},{NAN},7.8025E-7"
    assert await client.query("MEAS:FREQ? (@1,2,9)") == f"{NAN},3.8425E+14,{NAN}"


async def test_active_channel_follows_the_switcher(client: Client, fake_dll: FakeWlmDll):
    fake_dll.switcher_channel = 1
    first_channel = int(await client.query("ROUT:CLOS:STAT?"))
    fake_dll.switcher_channel = 3
    third_channel = int(await client.query("ROUTE:CLOSE:STATE?"))

    assert third_channel - first_channel == 2


@pytest.mark.xfail(
    strict=True,
    reason="ROUTe:CLOSe:STATe? leaks the zero-based channel index of the driver, while all other commands "
    "number the channels starting at 1.",
)
async def test_active_channel_uses_the_scpi_channel_numbering(client: Client, fake_dll: FakeWlmDll):
    # The switcher is set to the first channel, which is queried using MEAS:WAVE? (@1)
    fake_dll.switcher_channel = 1

    assert await client.query("ROUT:CLOS:STAT?") == "1"


async def test_multiple_requests_in_one_line(client: Client):
    await client.send("*IDN?;MEAS:TEMP?;;FETC:CH:COUNT?;\n")

    assert [await client.readline() for _ in range(3)] == [f"{IDN_REPLY}\n", "23.5\n", "8\n"]


async def test_pipelined_requests_are_answered_in_order(client: Client, fake_dll: FakeWlmDll):
    """Send more requests than the job queue of the server can hold without waiting for the replies."""
    requests = ["MEAS:WAVE? (@1)", "MEAS:WAVE? (@2)", "MEAS:TEMP?", "*IDN?"] * 25

    await client.send("".join(f"{request}\n" for request in requests))

    replies = [await client.readline() for _ in requests]
    assert replies == ["6.325E-7\n", "7.8025E-7\n", "23.5\n", f"{IDN_REPLY}\n"] * 25
    assert len(fake_dll.GetTemperature.calls) == 25


async def test_multiple_clients_are_served_independently(scpi_server: ScpiServer):
    clients = [await scpi_server.connect() for _ in range(5)]

    replies = await asyncio.gather(*(client.query(f"MEAS:WAVE? (@{1 + i % 2})") for i, client in enumerate(clients)))
    assert replies == ["6.325E-7", "7.8025E-7", "6.325E-7", "7.8025E-7", "6.325E-7"]

    # Closing a connection does not affect the other clients
    await clients[0].close()
    assert await clients[1].query("*IDN?") == IDN_REPLY


# Error replies


@pytest.mark.parametrize(
    "request_, reply",
    [
        # Too many or missing parameters
        ("*IDN? 1", "-115,UNEXPECTED NUMBER OF PARAMETERS"),
        ("MEAS:TEMP? (@1)", "-115,UNEXPECTED NUMBER OF PARAMETERS"),
        ("FETC:CH:COUNT? 1", "-115,UNEXPECTED NUMBER OF PARAMETERS"),
        ("ROUT:CLOS:STAT? 1", "-115,UNEXPECTED NUMBER OF PARAMETERS"),
        ("CAL:WAVE? 1", "-115,UNEXPECTED NUMBER OF PARAMETERS"),
        ("CAL:WAVE:PREC? 1", "-115,UNEXPECTED NUMBER OF PARAMETERS"),
        ("MEAS:WAVE?", "-115,UNEXPECTED NUMBER OF PARAMETERS"),
        ("MEAS:FREQ?", "-115,UNEXPECTED NUMBER OF PARAMETERS"),
        # Malformed channel lists
        ("MEAS:WAVE? 1", "-110,COMMAND HEADER ERROR"),
        ("MEAS:WAVE? (@a)", "-110,COMMAND HEADER ERROR"),
        ("MEAS:WAVE? (@1),(@2)", "-110,COMMAND HEADER ERROR"),
        ("MEAS:FREQ? (@1:)", "-110,COMMAND HEADER ERROR"),
        # Channels are numbered from 1 to 9
        ("MEAS:WAVE? (@0)", "-222,DATA OUT OF RANGE"),
        ("MEAS:WAVE? (@10)", "-222,DATA OUT OF RANGE"),
        ("MEAS:WAVE? (@1,2,10)", "-222,DATA OUT OF RANGE"),
        ("MEAS:FREQ? (@0:2)", "-222,DATA OUT OF RANGE"),
        ("MEAS:FREQ? (@64)", "-222,DATA OUT OF RANGE"),
        # A channel list is limited to 64 channels
        ("MEAS:WAVE? (@1:65)", "-223,TOO MUCH DATA"),
        ("MEAS:WAVE? (@1:99999999999)", "-223,TOO MUCH DATA"),
        ("MEAS:FREQ? (@99999999999:1)", "-223,TOO MUCH DATA"),
        ("MEAS:FREQ? (@" + ",".join(["1"] * 65) + ")", "-223,TOO MUCH DATA"),
    ],
)
async def test_error_reply(client: Client, fake_dll: FakeWlmDll, request_: str, reply: str):
    assert await client.query(request_) == reply

    # The wavemeter was not queried and the client is still served
    assert "GetWavelengthNum" not in fake_dll.functions
    assert "GetFrequencyNum" not in fake_dll.functions
    assert await client.query("*IDN?") == IDN_REPLY


async def test_channel_list_cap_allows_64_channels(client: Client, fake_dll: FakeWlmDll):
    reply = await client.query("MEAS:WAVE? (@" + ",".join(["1", "2"] * 32) + ")")

    assert reply == ",".join(["6.325E-7", "7.8025E-7"] * 32)
    assert len(fake_dll.GetWavelengthNum.calls) == 64


@pytest.mark.parametrize(
    "request_, library_function, error_code",
    [
        ("MEAS:WAVE? (@1,2)", "GetWavelengthNum", wlmConst.ErrWlmMissing),
        ("MEAS:WAVE? (@1)", "GetWavelengthNum", wlmConst.ErrNotAvailable),
        ("MEAS:FREQ? (@1)", "GetFrequencyNum", wlmConst.ErrNoSignal),
        ("MEAS:FREQ? (@2)", "GetFrequencyNum", -12345),
        ("*IDN?", "GetWLMVersion", wlmConst.ErrWlmMissing),
    ],
)
async def test_wavemeter_errors_are_reported_as_hardware_error(
    client: Client,
    fake_dll: FakeWlmDll,
    caplog: pytest.LogCaptureFixture,
    request_: str,
    library_function: str,
    error_code: int,
):
    fake_dll.overrides[library_function] = error_code

    with caplog.at_level(logging.INFO, logger=server.__name__):
        assert await client.query(request_) == "-240,HARDWARE ERROR"
    assert any(message.startswith("Error while querying the wavemeter: ") for message in messages(caplog))

    # The client is not dropped and served again, when the wavemeter has recovered
    del fake_dll.overrides[library_function]
    assert await client.query("MEAS:WAVE? (@1)") == "6.325E-7"


async def test_errors_do_not_abort_the_remaining_requests_of_a_line(client: Client, fake_dll: FakeWlmDll):
    fake_dll.overrides["GetFrequencyNum"] = wlmConst.ErrWlmMissing

    await client.send("MEAS:WAVE? (@0);MEAS:FREQ? (@1);*RST;MEAS:TEMP;MEAS:TEMP?\n")

    assert [await client.readline() for _ in range(3)] == [
        "-222,DATA OUT OF RANGE\n",
        "-240,HARDWARE ERROR\n",
        "23.5\n",
    ]


# Requests without a reply


@pytest.mark.parametrize(
    "command",
    ["*CLS", "*ESE 1", "*ESE?", "*ESR?", "*OPC", "*OPC?", "*RST", "*SRE 1", "*SRE?", "*STB?", "*TST?", "*WAI"],
)
async def test_unimplemented_common_commands_are_ignored(
    client: Client, caplog: pytest.LogCaptureFixture, command: str
):
    with caplog.at_level(logging.INFO, logger=server.__name__):
        await client.assert_ignored(f"{command}\n")

    name = command.split()[0].rstrip("?")
    assert f"Unsupported request received: '{name}'." in messages(caplog)


@pytest.mark.parametrize(
    "command",
    [
        # The commands are queries. There is nothing to set.
        "*IDN",
        "MEAS:TEMP",
        "MEAS:WAVE (@1)",
        "ROUT:CLOS:STAT 1",
        "CAL:WAVE",
    ],
)
async def test_commands_without_a_setter_are_ignored(client: Client, fake_dll: FakeWlmDll, command: str):
    await client.assert_ignored(f"{command}\n")

    assert set(fake_dll.functions) <= {"Instantiate", "GetWLMIndex", "PresetWLMIndex", "GetWLMVersion"}


@pytest.mark.parametrize("command", ["FOO?", "MEAS:POW? (@1)", "*OPT?", "SYST:ERR?", "MEAS:WAVELENGTHS? (@1)", "?"])
async def test_unknown_commands_are_ignored(client: Client, caplog: pytest.LogCaptureFixture, command: str):
    with caplog.at_level(logging.INFO, logger=server.__name__):
        # The remaining requests of the line are dropped as well
        await client.assert_ignored(f"{command};MEAS:TEMP?\n")

    assert any(message.startswith("Unknown request received: ") for message in messages(caplog))


@pytest.mark.parametrize("data", [b"\n", b"\r\n", b"   \n", b";;\n", b"\xff\xfe\n", b"MEAS:TEMP?\xff\n"])
async def test_empty_and_undecodable_lines_are_ignored(client: Client, data: bytes):
    await client.assert_ignored(data)


async def test_requests_rejected_by_the_scpi_parser_are_ignored(
    client: Client, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """
    The server handles a KeyError raised when splitting the line into requests. The parser of scpi-protocol 0.2.0 does
    not raise it for any input, so a parser rejecting a request is emulated here.
    """
    real_split_line = server.split_line

    def split_line(line: str) -> list:
        if line.startswith("REJECTED"):
            raise KeyError(line)
        return real_split_line(line)

    monkeypatch.setattr(server, "split_line", split_line)

    with caplog.at_level(logging.INFO, logger=server.__name__):
        await client.assert_ignored("REJECTED?;MEAS:TEMP?\n")

    assert "Received unknown request: 'REJECTED?;MEAS:TEMP?'." in messages(caplog)


async def test_request_is_dropped_if_the_wavemeter_times_out(
    client: Client, fake_dll: FakeWlmDll, caplog: pytest.LogCaptureFixture
):
    def time_out(*_args: Any) -> float:
        raise TimeoutError

    fake_dll.overrides["GetTemperature"] = time_out

    with caplog.at_level(logging.DEBUG, logger=server.__name__):
        # The remaining requests of the line are dropped as well, but the client is not disconnected
        await client.assert_ignored("MEAS:TEMP?;FETC:CH:COUNT?\n")

    assert "Timeout error while querying the wavemeter. Dropping request." in messages(caplog)
    assert "GetChannelsCount" not in fake_dll.functions


async def test_commands_with_a_setter_are_executed_without_a_reply(
    scpi_server: ScpiServer, fake_dll: FakeWlmDll, monkeypatch: pytest.MonkeyPatch
):
    """
    The protocol of the wavemeter only contains queries, but the server also supports commands, which do not send a
    reply. Add a command to select the channel of the switcher to the protocol to test it.
    """

    def create_scpi_protocol(wavemeter: Wavemeter):
        protocol = create_wavemeter_protocol(wavemeter)
        protocol["ROUTe:CLOSe"] = Cmd(set=wavemeter.set_channel, decode=lambda channel: int(channel) - 1)
        return protocol

    create_wavemeter_protocol = server.create_scpi_protocol
    monkeypatch.setattr(server, "create_scpi_protocol", create_scpi_protocol)
    client = await scpi_server.connect()

    await client.assert_ignored("ROUT:CLOS 3\n")
    assert fake_dll.switcher_channel == 3

    # Errors are reported
    assert await client.query("ROUT:CLOS") == "-115,UNEXPECTED NUMBER OF PARAMETERS"
    fake_dll.overrides["SetSwitcherChannel"] = wlmConst.ResERR_NotAvailable
    assert await client.query("ROUT:CLOS 4") == "-240,HARDWARE ERROR"
    assert fake_dll.switcher_channel == 3
    # There is no query for this command
    await client.assert_ignored("ROUT:CLOS?\n")


# Connection handling


async def test_pending_requests_are_answered_after_the_client_half_closes(scpi_server: ScpiServer, client: Client):
    """A client like `netcat -N` sends its requests, closes its side of the connection and then reads the replies."""
    await client.send("*IDN?\nMEAS:WAVE? (@1,2)\nMEAS:WAVE? (@0)\n*RST\nMEAS:TEMP?\n")
    client.writer.write_eof()

    assert await client.read_until_closed() == [IDN_REPLY, "6.325E-7,7.8025E-7", "-222,DATA OUT OF RANGE", "23.5"]
    # The server has shut down the handler without an error
    assert await scpi_server.wait_for_handlers() == [None]


async def test_request_without_newline_is_answered_when_the_client_half_closes(client: Client):
    await client.send("MEAS:TEMP?")
    client.writer.write_eof()

    assert await client.read_until_closed() == ["23.5"]


async def test_handler_terminates_when_the_client_disconnects(scpi_server: ScpiServer, client: Client):
    assert await client.query("*IDN?") == IDN_REPLY

    await client.close()

    assert await scpi_server.wait_for_handlers() == [None]


async def test_handler_terminates_when_the_client_disconnects_without_reading(scpi_server: ScpiServer, client: Client):
    await client.send("*IDN?\n" * 20)
    await client.close()

    assert await scpi_server.wait_for_handlers() == [None]
    # Other clients are still served
    assert await (await scpi_server.connect()).query("*IDN?") == IDN_REPLY


async def test_handler_terminates_when_the_client_resets_the_connection(
    scpi_server: ScpiServer, client: Client, caplog: pytest.LogCaptureFixture
):
    assert await client.query("*IDN?") == IDN_REPLY

    with caplog.at_level(logging.ERROR, logger=server.__name__):
        client.reset()
        # The connection error is handled by the server
        assert await scpi_server.wait_for_handlers() == [None]

    records = [record for record in caplog.records if record.name == server.__name__]
    # The selector event loop (Linux) raises the connection error in the handler, which logs it. The proactor event
    # loop (Windows) reports a reset connection as the end of the stream, so there is nothing to log.
    assert len(records) <= 1
    for record in records:
        assert record.getMessage() == "Error while serving client."
        assert isinstance(record.exc_info[1], ConnectionError)
    if sys.platform != "win32":
        assert len(records) == 1
    assert await (await scpi_server.connect()).query("*IDN?") == IDN_REPLY


async def test_client_is_disconnected_on_unexpected_errors(
    scpi_server: ScpiServer, client: Client, fake_dll: FakeWlmDll, caplog: pytest.LogCaptureFixture
):
    def fail(*_args: Any) -> float:
        raise RuntimeError("bug in the driver")

    fake_dll.overrides["GetTemperature"] = fail

    with caplog.at_level(logging.ERROR, logger=server.__name__):
        await client.send("*IDN?\nMEAS:TEMP?\n*IDN?\n")
        # The first request is answered, then the connection is closed by the server
        assert await client.read_until_closed() == [IDN_REPLY]
        assert await scpi_server.wait_for_handlers() == [None]

    (record,) = [record for record in caplog.records if record.name == server.__name__]
    assert record.getMessage() == "Error while serving client."
    assert str(record.exc_info[1]) == "bug in the driver"
    # Other clients are still served
    del fake_dll.overrides["GetTemperature"]
    assert await (await scpi_server.connect()).query("MEAS:TEMP?") == "23.5"


async def test_client_is_disconnected_when_the_handler_is_cancelled(scpi_server: ScpiServer, client: Client):
    """The handler is cancelled when the server shuts down."""
    assert await client.query("*IDN?") == IDN_REPLY

    scpi_server.handler_tasks[0].cancel()

    assert await client.read_until_closed() == []
    (result,) = await scpi_server.wait_for_handlers()
    assert isinstance(result, asyncio.CancelledError)


# Oversized requests

OVERRUN_REPLY = "-363,INPUT BUFFER OVERRUN"


def test_max_line_length():
    # The README documents the limit of 4 KiB
    assert server.MAX_LINE_LENGTH == 4096


@pytest.mark.parametrize("terminator", ["\n", "\r\n"])
async def test_longest_request_line_is_accepted(client: Client, terminator: str):
    """The limit does not include the terminator."""
    request = "*IDN?" + " " * (server.MAX_LINE_LENGTH - len("*IDN?") - len(terminator) + 1)
    assert len(request + terminator) == server.MAX_LINE_LENGTH + 1

    await client.send(request + terminator)

    assert await client.readline() == f"{IDN_REPLY}\n"
    # The connection is kept open
    assert await client.query("MEAS:TEMP?") == "23.5"


async def test_many_chained_requests_fit_into_one_line(client: Client):
    request = ";".join(["MEAS:WAVE? (@1:9)"] * 200)
    assert len(request) < server.MAX_LINE_LENGTH

    await client.send(request + "\n")

    assert [await client.readline() for _ in range(200)] == [f"6.325E-7,7.8025E-7{f',{NAN}' * 7}\n"] * 200


@pytest.mark.parametrize(
    "oversized",
    [
        # With and without a terminator
        "A" * (server.MAX_LINE_LENGTH + 1) + "\n",
        "A" * (server.MAX_LINE_LENGTH + 1),
        "A" * (2 * server.MAX_LINE_LENGTH),
        "*IDN?" + " " * server.MAX_LINE_LENGTH + "\n",
        # A valid request is hidden behind the part of the line, that is dropped by the server
        "A" * (server.MAX_LINE_LENGTH + 1) + ";MEAS:TEMP?\n",
        ";" * (server.MAX_LINE_LENGTH + 1) + "MEAS:TEMP?\n",
        "A" * (server.MAX_LINE_LENGTH + 1) + "\nMEAS:TEMP?\n",
        "A" * (2 * server.MAX_LINE_LENGTH - 20) + "\nMEAS:TEMP?\n",
        ("MEAS:TEMP?;" * server.MAX_LINE_LENGTH)[: server.MAX_LINE_LENGTH + 1] + "\n",
    ],
    ids=lambda oversized: f"{len(oversized)} bytes, {oversized[:6]}...{oversized[-12:]!r}",
)
async def test_oversized_request_line_is_rejected(
    scpi_server: ScpiServer, client: Client, fake_dll: FakeWlmDll, caplog: pytest.LogCaptureFixture, oversized: str
):
    with caplog.at_level(logging.INFO, logger=server.__name__):
        # The requests sent before the oversized line are answered first
        await client.send("*IDN?\nMEAS:WAVE? (@1)\n" + oversized)

        # Then the error is reported and the connection is closed by the server
        assert await client.read_until_closed() == [IDN_REPLY, "6.325E-7", OVERRUN_REPLY]
        assert await scpi_server.wait_for_handlers() == [None]

    assert messages(caplog) == ["Closing connection. The client sent a line longer than the input buffer."]
    # Nothing of the oversized line was executed
    assert "GetTemperature" not in fake_dll.functions
    # Other clients are still served
    assert await (await scpi_server.connect()).query("MEAS:TEMP?") == "23.5"


async def test_oversized_request_line_is_rejected_while_the_client_keeps_sending(
    scpi_server: ScpiServer, client: Client, fake_dll: FakeWlmDll
):
    """The server must not wait for the end of the line, which might never come."""
    await client.send("A" * (server.MAX_LINE_LENGTH + 1))

    assert await client.readline() == f"{OVERRUN_REPLY}\n"
    assert await client.readline() == ""
    assert await scpi_server.wait_for_handlers() == [None]


async def test_create_wm_server_limits_the_line_length(fake_dll: FakeWlmDll, asyncio_proxy: AsyncioProxy):
    """The limit is applied by the servers started by the application."""
    task = asyncio.create_task(server.create_wm_server(DEFAULT_PRODUCT_ID, "127.0.0.1", 0))
    ((host, port),) = addresses(await asyncio_proxy.next_server())
    client = await Client.connect(port, host)

    await client.send("*IDN?\n" + "A" * (server.MAX_LINE_LENGTH + 1) + "\n*IDN?\n")

    assert await client.read_until_closed() == [IDN_REPLY, OVERRUN_REPLY]
    await client.close()
    await cancel(task)


async def test_read_stream_reports_an_oversized_line():
    reader = asyncio.StreamReader(limit=16)
    reader.feed_data(b"*IDN?\n" + b"A" * 40 + b"\n*IDN?\n")
    reader.feed_eof()
    job_queue: asyncio.Queue = asyncio.Queue()

    await with_timeout(server.read_stream(reader, job_queue))

    first, second = [job_queue.get_nowait() for _ in range(job_queue.qsize())]
    assert first == b"*IDN?\n"
    # The error ends the stream. There is no end-of-stream marker and nothing after the oversized line is read.
    assert isinstance(second, InputBufferOverrunException)


async def test_read_stream_stops_at_an_empty_request():
    """
    An asyncio.StreamReader stops the iteration at the end of the stream. Other readers might signal it with an empty
    read. In both cases the worker is notified by an empty job, that there are no more requests.
    """

    class Reader:
        def __init__(self, lines: list[bytes]) -> None:
            self.lines = iter(lines)

        def __aiter__(self) -> Reader:
            return self

        async def __anext__(self) -> bytes:
            return next(self.lines)

    job_queue: asyncio.Queue[bytes] = asyncio.Queue()

    await with_timeout(server.read_stream(Reader([b"*IDN?\n", b"\n", b"", b"ignored\n"]), job_queue))

    assert [job_queue.get_nowait() for _ in range(job_queue.qsize())] == [b"*IDN?\n", b"\n", b""]


# The client limit


async def test_max_clients_default():
    # The README documents the default
    assert server.MAX_CLIENTS == 100


async def test_clients_are_rejected_when_the_limit_is_reached(
    scpi_server: ScpiServer, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(server, "MAX_CLIENTS", 2)
    first = await scpi_server.connect()
    second = await scpi_server.connect()
    assert await first.query("*IDN?") == IDN_REPLY
    assert await second.query("*IDN?") == IDN_REPLY

    with caplog.at_level(logging.INFO, logger=server.__name__):
        rejected = await scpi_server.connect()
        # The connection is closed by the server
        assert await rejected.read_until_closed() == []
    assert "Rejecting client. The maximum number of clients (2) is already connected." in messages(caplog)
    assert await with_timeout(scpi_server.handler_tasks[2]) is None

    # The connected clients are not affected
    assert await first.query("MEAS:TEMP?") == "23.5"
    assert await second.query("MEAS:TEMP?") == "23.5"

    # A new client is accepted as soon as another client has disconnected
    await first.close()
    await with_timeout(scpi_server.handler_tasks[0])
    replacement = await scpi_server.connect()
    assert await replacement.query("*IDN?") == IDN_REPLY
    assert await (await scpi_server.connect()).read_until_closed() == []


async def test_client_limit_is_applied_per_wavemeter(fake_dll: FakeWlmDll, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(server, "MAX_CLIENTS", 1)
    fake_dll.wavemeters = {DEFAULT_PRODUCT_ID: 0, OTHER_PRODUCT_ID: 1}

    async with (
        Wavemeter(DEFAULT_PRODUCT_ID, None, "unused") as first_wavemeter,
        Wavemeter(OTHER_PRODUCT_ID, None, "unused") as second_wavemeter,
    ):
        servers = [ScpiServer(first_wavemeter), ScpiServer(second_wavemeter)]
        try:
            for scpi_server in servers:
                await scpi_server.start()
                assert await (await scpi_server.connect()).query("*IDN?") == IDN_REPLY
                assert await (await scpi_server.connect()).read_until_closed() == []
        finally:
            for scpi_server in servers:
                await scpi_server.stop()


# Monitoring the wavemeter application


@pytest.mark.parametrize(
    "mode, int_val",
    [
        (MeasureMode.cmiDLLDetach, 0),
        (MeasureMode.cmiDLLDetach, 1),
        (MeasureMode.cmiServerInitialized, 0),
    ],
)
async def test_monitor_returns_when_the_wavemeter_application_shuts_down(
    fake_dll: FakeWlmDll, mode: MeasureMode, int_val: int
):
    fake_dll.wavemeters = {DEFAULT_PRODUCT_ID: 0, OTHER_PRODUCT_ID: 1}
    async with Wavemeter(DEFAULT_PRODUCT_ID, None, "unused") as wavemeter, Wavemeter(OTHER_PRODUCT_ID, None, "unused"):
        monitor = asyncio.create_task(server.monitor_wavemeter(wavemeter))
        await wait_for_subscribers(DEFAULT_PRODUCT_ID)

        # These events do not signal a shutdown of the monitored wavemeter
        fake_dll.emit(DEFAULT_PRODUCT_ID, MeasureMode.cmiTemperature, 1, 23.5)
        fake_dll.emit(DEFAULT_PRODUCT_ID, MeasureMode.cmiDLLAttach, 0)
        fake_dll.emit(DEFAULT_PRODUCT_ID, MeasureMode.cmiServerInitialized, 1)
        fake_dll.emit(OTHER_PRODUCT_ID, mode, int_val)
        await asyncio.sleep(0.02)
        assert not monitor.done()

        fake_dll.emit(DEFAULT_PRODUCT_ID, mode, int_val)
        assert await with_timeout(monitor) is None


# Serving a wavemeter (create_wm_server) and the application (main)


class AsyncioProxy:
    """
    Replaces the asyncio module seen by the server to get hold of the servers it starts (and with it their ports) and
    to skip the delay before the wavemeter application is restarted. Everything else is passed on to asyncio.
    """

    def __init__(self) -> None:
        self.servers: asyncio.Queue[asyncio.Server] = asyncio.Queue()
        self.requested: list[tuple[Any, int]] = []
        self.limits: list[int] = []
        self.sleeps: list[float] = []
        # The wavemeter configuration does not accept port 0. Set this to bind to another port than the one requested.
        self.port_override: int | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    async def start_server(self, client_connected_cb: Callable, host: Any, port: int, limit: int) -> asyncio.Server:
        self.requested.append((host, port))
        self.limits.append(limit)
        if self.port_override is not None:
            port = self.port_override
        started_server = await asyncio.start_server(client_connected_cb, host=host, port=port, limit=limit)
        self.servers.put_nowait(started_server)
        return started_server

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        await asyncio.sleep(0)

    async def next_server(self) -> asyncio.Server:
        """Wait for the next server started by the application."""
        return await with_timeout(self.servers.get())


@pytest.fixture
def asyncio_proxy(monkeypatch: pytest.MonkeyPatch) -> AsyncioProxy:
    proxy = AsyncioProxy()
    monkeypatch.setattr(server, "asyncio", proxy)
    return proxy


def addresses(started_server: asyncio.Server) -> list[tuple[str, int]]:
    return [sock.getsockname()[:2] for sock in started_server.sockets]


async def wait_until(condition: Callable[[], Any]) -> None:
    while not condition():
        await asyncio.sleep(0.001)


async def cancel(task: asyncio.Task) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await with_timeout(task)


async def test_create_wm_server_serves_the_wavemeter(
    fake_dll: FakeWlmDll, asyncio_proxy: AsyncioProxy, caplog: pytest.LogCaptureFixture
):
    with caplog.at_level(logging.INFO, logger=server.__name__):
        task = asyncio.create_task(server.create_wm_server(DEFAULT_PRODUCT_ID, "127.0.0.1", 0))
        started_server = await asyncio_proxy.next_server()
    ((host, port),) = addresses(started_server)

    assert asyncio_proxy.requested == [("127.0.0.1", 0)]
    assert asyncio_proxy.limits == [server.MAX_LINE_LENGTH]
    assert messages(caplog) == [f"Serving wavemeter 4711 on 127.0.0.1:{port}"]
    assert fake_dll.callback is wavemeter_callback_pointer

    client = await Client.connect(port, host)
    assert await client.query("*IDN?") == IDN_REPLY
    assert await client.query("MEAS:WAVE? (@1,2)") == "6.325E-7,7.8025E-7"
    await client.close()

    await cancel(task)
    # The wavemeter is disconnected and the port is closed
    assert Wavemeter._connected_wavemeters == set()
    assert fake_dll.callback is None
    assert not started_server.is_serving()
    with pytest.raises(OSError):
        await Client.connect(port, host)


async def test_create_wm_server_disconnects_the_clients_when_it_is_stopped(
    fake_dll: FakeWlmDll, asyncio_proxy: AsyncioProxy
):
    task = asyncio.create_task(server.create_wm_server(DEFAULT_PRODUCT_ID, "127.0.0.1", 0))
    ((host, port),) = addresses(await asyncio_proxy.next_server())
    client = await Client.connect(port, host)
    assert await client.query("*IDN?") == IDN_REPLY

    # The server must not wait for the client to disconnect on its own
    await cancel(task)

    assert await client.read_until_closed() == []
    assert Wavemeter._connected_wavemeters == set()
    await client.close()


async def test_create_wm_server_restarts_when_the_wavemeter_application_shuts_down(
    fake_dll: FakeWlmDll, asyncio_proxy: AsyncioProxy, caplog: pytest.LogCaptureFixture
):
    task = asyncio.create_task(server.create_wm_server(DEFAULT_PRODUCT_ID, "127.0.0.1", 0))
    first_server = await asyncio_proxy.next_server()
    ((host, port),) = addresses(first_server)
    client = await Client.connect(port, host)
    assert await client.query("*IDN?") == IDN_REPLY
    await wait_for_subscribers(DEFAULT_PRODUCT_ID)

    with caplog.at_level(logging.INFO, logger=server.__name__):
        fake_dll.emit(DEFAULT_PRODUCT_ID, MeasureMode.cmiDLLDetach)
        # The client is disconnected. It must not keep the server from restarting.
        assert await client.read_until_closed() == []
        second_server = await asyncio_proxy.next_server()
    await client.close()

    assert not first_server.is_serving()
    assert asyncio_proxy.sleeps == [0.5]
    assert asyncio_proxy.requested == [("127.0.0.1", 0)] * 2
    assert messages(caplog)[0] == "Restarting the wavemeter GUI for wavemeter 4711."
    # The wavemeter was disconnected and connected again
    assert fake_dll.Instantiate.calls == [
        (wlmConst.cInstNotification, wlmConst.cNotifyInstallCallbackEx, wavemeter_callback_pointer, 0),
        (wlmConst.cInstNotification, wlmConst.cNotifyRemoveCallback, -1, 0),
        (wlmConst.cInstNotification, wlmConst.cNotifyInstallCallbackEx, wavemeter_callback_pointer, 0),
    ]

    ((host, port),) = addresses(second_server)
    client = await Client.connect(port, host)
    assert await client.query("*IDN?") == IDN_REPLY
    await client.close()
    await cancel(task)
    assert fake_dll.callback is None


async def test_create_wm_server_starts_the_wavemeter_application_on_restart(
    fake_dll: FakeWlmDll, asyncio_proxy: AsyncioProxy
):
    task = asyncio.create_task(server.create_wm_server(DEFAULT_PRODUCT_ID, "127.0.0.1", 0))
    await asyncio_proxy.next_server()
    await wait_for_subscribers(DEFAULT_PRODUCT_ID)

    # The wavemeter application is closed
    del fake_dll.wavemeters[DEFAULT_PRODUCT_ID]
    fake_dll.emit(DEFAULT_PRODUCT_ID, MeasureMode.cmiServerInitialized, 0)

    # The server starts the application and waits for it to be ready before serving the wavemeter again
    async def wait_for_application_start() -> None:
        while "ControlWLMEx" not in fake_dll.functions or not event_bus_subscribers().get(str(DEFAULT_PRODUCT_ID)):
            await asyncio.sleep(0.001)

    await with_timeout(wait_for_application_start())
    assert asyncio_proxy.servers.empty()
    fake_dll.emit(DEFAULT_PRODUCT_ID, MeasureMode.cmiDLLAttach)

    ((host, port),) = addresses(await asyncio_proxy.next_server())
    client = await Client.connect(port, host)
    assert await client.query("*IDN?") == IDN_REPLY
    await client.close()
    await cancel(task)


async def test_create_wm_server_restarts_when_the_server_is_closed(
    fake_dll: FakeWlmDll, asyncio_proxy: AsyncioProxy, caplog: pytest.LogCaptureFixture
):
    task = asyncio.create_task(server.create_wm_server(DEFAULT_PRODUCT_ID, "127.0.0.1", 0))
    first_server = await asyncio_proxy.next_server()
    await wait_for_subscribers(DEFAULT_PRODUCT_ID)

    with caplog.at_level(logging.INFO, logger=server.__name__):
        first_server.close()
        second_server = await asyncio_proxy.next_server()

    # The wavemeter application is still running, so there is no need to wait for it
    assert asyncio_proxy.sleeps == []
    assert not any(message.startswith("Restarting the wavemeter GUI") for message in messages(caplog))
    ((host, port),) = addresses(second_server)
    client = await Client.connect(port, host)
    assert await client.query("*IDN?") == IDN_REPLY
    await client.close()
    await cancel(task)


async def test_create_wm_server_fails_if_the_wavemeter_is_not_available(
    fake_dll: FakeWlmDll, asyncio_proxy: AsyncioProxy
):
    fake_dll.overrides["GetWLMIndex"] = wlmConst.ErrNotAvailable

    with pytest.raises(wlmConst.ResourceNotAvailable):
        await with_timeout(server.create_wm_server(DEFAULT_PRODUCT_ID, "127.0.0.1", 0))

    assert asyncio_proxy.requested == []
    assert Wavemeter._connected_wavemeters == set()


async def test_create_wm_server_fails_if_the_port_is_in_use(fake_dll: FakeWlmDll):
    blocker = await asyncio.start_server(lambda reader, writer: None, host="127.0.0.1", port=0)
    port = blocker.sockets[0].getsockname()[1]
    try:
        with pytest.raises(OSError):
            await with_timeout(server.create_wm_server(DEFAULT_PRODUCT_ID, "127.0.0.1", port))
    finally:
        blocker.close()
        await with_timeout(blocker.wait_closed())

    # The wavemeter is disconnected again
    assert Wavemeter._connected_wavemeters == set()
    assert fake_dll.callback is None


def loopback_interfaces() -> tuple[str, str]:
    """Two addresses of this host to test binding a server to a list of interfaces."""
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
            sock.bind(("::1", 0))
    except OSError:
        # There is no IPv6 available. The whole 127.0.0.0/8 network is routed to the loopback interface.
        return "127.0.0.1", "127.0.0.2"
    return "127.0.0.1", "::1"


async def test_main_serves_all_configured_wavemeters(
    fake_dll: FakeWlmDll, asyncio_proxy: AsyncioProxy, caplog: pytest.LogCaptureFixture
):
    third_product_id = 1000
    fake_dll.wavemeters = {DEFAULT_PRODUCT_ID: 0, OTHER_PRODUCT_ID: 1, third_product_id: 2}
    interfaces = loopback_interfaces()
    config = [
        # All interfaces
        (DEFAULT_PRODUCT_ID, None, 0),
        # A single interface. The netmask is ignored.
        (OTHER_PRODUCT_ID, ip_interface("127.0.0.1/8"), 0),
        # A list of interfaces
        (third_product_id, tuple(ip_interface(interface) for interface in interfaces), 0),
    ]

    with caplog.at_level(logging.INFO, logger=server.__name__):
        task = asyncio.create_task(server.main(config))
        servers = [await asyncio_proxy.next_server() for _ in config]

    assert sorted(asyncio_proxy.requested, key=str) == sorted(
        [(None, 0), ("127.0.0.1", 0), (list(interfaces), 0)], key=str
    )
    assert f"Starting SCPI daemon v{__version__}..." in messages(caplog)
    assert "Wavemeter configurations found for: 536,1000,4711." in messages(caplog)
    assert Wavemeter._connected_wavemeters == {DEFAULT_PRODUCT_ID, OTHER_PRODUCT_ID, third_product_id}

    # Every address of every server serves the wavemeter it was configured for. Let the fake library report the
    # product id of the active wavemeter as the serial number to tell them apart.
    fake_dll.overrides["GetWLMVersion"] = lambda index: fake_dll.active_wavemeter if index == 1 else 8
    served: dict[str, set[str]] = {}
    for started_server in servers:
        for host, port in addresses(started_server):
            # A server bound to all interfaces is reached via the loopback interface
            host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
            client = await Client.connect(port, host)
            served.setdefault((await client.query("*IDN?")).split(",")[2], set()).add(host)
            await client.close()
    assert served["536"] == {"127.0.0.1"}
    assert served["1000"] == set(interfaces)
    assert "127.0.0.1" in served["4711"]

    await cancel(task)
    # main() does not wait for the servers to shut down
    await with_timeout(wait_until(lambda: not Wavemeter._connected_wavemeters))
    assert fake_dll.callback is None


async def test_main_fails_if_a_server_fails(fake_dll: FakeWlmDll, asyncio_proxy: AsyncioProxy):
    # There is only the wavemeter 4711
    fake_dll.overrides["GetWLMIndex"] = lambda version: 0 if version == DEFAULT_PRODUCT_ID else wlmConst.ErrNotAvailable
    config = [
        (DEFAULT_PRODUCT_ID, ip_interface("127.0.0.1"), 0),
        (OTHER_PRODUCT_ID, ip_interface("127.0.0.1"), 0),
    ]

    with pytest.raises(wlmConst.ResourceNotAvailable):
        await with_timeout(server.main(config))

    # main() leaves it to asyncio.run() to cancel the remaining servers
    remaining_tasks = asyncio.all_tasks() - {asyncio.current_task()}
    for task in remaining_tasks:
        task.cancel()
    await with_timeout(asyncio.gather(*remaining_tasks, return_exceptions=True))
    assert Wavemeter._connected_wavemeters == set()


async def test_main_without_wavemeters(caplog: pytest.LogCaptureFixture):
    with caplog.at_level(logging.INFO, logger=server.__name__):
        await with_timeout(server.main([]))

    assert "Wavemeter configurations found for: ." in messages(caplog)


# Starting the application (run) and the module level configuration


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """
    Configure the application using environment variables only. By default, decouple also reads a .env file, which
    might exist on the machine of a developer.
    """
    environment_only = decouple.Config(decouple.RepositoryEmpty())
    monkeypatch.setattr(decouple, "config", environment_only)
    monkeypatch.setattr(server, "config", environment_only)
    for name in ("WAVEMETERS", "APPLICATION_LOG_LEVEL", "CONNECTION_TYPE", "MAX_CLIENTS"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


class MainStub:
    """Replaces server.main() to test the startup code without running a server."""

    def __init__(self, exception: BaseException | None = None) -> None:
        self.exception = exception
        self.configs: list[Any] = []

    async def __call__(self, wavemeter_config: Any) -> None:
        self.configs.append(wavemeter_config)
        if self.exception is not None:
            raise self.exception


STOP_MESSAGES = ["#" * 49, "Stopping SCPI daemon...", "#" * 49]


def test_run_passes_the_configuration_to_main(environment: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    main = MainStub()
    environment.setattr(server, "main", main)
    environment.setenv("WAVEMETERS", '[[4734, "192.168.1.40", 5555], [511, null, 5556], [1, ["127.0.0.1", "::1"], 7]]')

    with caplog.at_level(logging.INFO, logger=server.__name__):
        server.run()

    assert main.configs == [
        [
            (4734, ip_interface("192.168.1.40"), 5555),
            (511, None, 5556),
            (1, (ip_interface("127.0.0.1"), ip_interface("::1")), 7),
        ]
    ]
    assert messages(caplog)[-3:] == STOP_MESSAGES


def test_run_without_wavemeters(environment: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    main = MainStub()
    environment.setattr(server, "main", main)

    with caplog.at_level(logging.INFO, logger=server.__name__):
        server.run()

    assert messages(caplog) == ["No wavemeters defined. Check the 'WAVEMETERS' environment variable."]
    assert main.configs == []


@pytest.mark.parametrize(
    "wavemeters", ["", "not json", '[[4711, "localhost", 5555]]', "[[4711, null]]", '{"4711": 5555}']
)
def test_run_with_invalid_configuration(
    environment: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, wavemeters: str
):
    main = MainStub()
    environment.setattr(server, "main", main)
    environment.setenv("WAVEMETERS", wavemeters)

    with caplog.at_level(logging.INFO, logger=server.__name__):
        server.run()

    (message,) = messages(caplog)
    assert message.startswith("Invalid wavemeter configuration: ")
    assert main.configs == []


def test_run_handles_keyboard_interrupt(environment: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    main = MainStub(KeyboardInterrupt())
    environment.setattr(server, "main", main)
    environment.setenv("WAVEMETERS", "[[4711, null, 5555]]")

    with caplog.at_level(logging.INFO, logger=server.__name__):
        server.run()

    assert main.configs == [[(4711, None, 5555)]]
    assert messages(caplog)[-3:] == STOP_MESSAGES


def test_run_raises_errors_of_the_server(environment: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    environment.setattr(server, "main", MainStub(OSError("address already in use")))
    environment.setenv("WAVEMETERS", "[[4711, null, 5555]]")

    with caplog.at_level(logging.INFO, logger=server.__name__), pytest.raises(OSError, match="address already in use"):
        server.run()

    assert messages(caplog)[-3:] == STOP_MESSAGES


@pytest.mark.parametrize(
    "log_level, expected",
    [(None, logging.INFO), ("DEBUG", logging.DEBUG), ("warning", logging.WARNING), ("40", logging.ERROR)],
)
def test_run_configures_the_log_level(environment: pytest.MonkeyPatch, log_level: str | None, expected: int):
    logging_config: list[dict[str, Any]] = []
    environment.setattr(logging, "basicConfig", lambda **kwargs: logging_config.append(kwargs))
    if log_level is not None:
        environment.setenv("APPLICATION_LOG_LEVEL", log_level)

    server.run()

    (kwargs,) = logging_config
    assert kwargs["level"] == expected
    assert kwargs["format"] == "%(message)s"


def test_run_serves_the_wavemeter_until_interrupted(
    environment: pytest.MonkeyPatch, fake_dll: FakeWlmDll, caplog: pytest.LogCaptureFixture
):
    """Run the application as it is done by `python server.py` and stop it using Ctrl+C."""
    replies: list[str] = []
    interrupter: list[asyncio.Task] = []

    async def interrupt() -> None:
        raise KeyboardInterrupt

    async def query_and_interrupt(port: int) -> None:
        client = await Client.connect(port)
        try:
            replies.append(await client.query("*IDN?"))
            replies.append(await client.query("MEAS:WAVE? (@1,2)"))
            # Ctrl+C is pressed, while the client is still connected
            interrupter.append(asyncio.create_task(interrupt()))
            await client.reader.read()
        finally:
            client.writer.close()

    class Asyncio(AsyncioProxy):
        async def start_server(self, client_connected_cb: Callable, host: Any, port: int, limit: int) -> asyncio.Server:
            started_server = await super().start_server(client_connected_cb, host, port, limit)
            self.client = asyncio.create_task(query_and_interrupt(started_server.sockets[0].getsockname()[1]))
            return started_server

        def run(self, coro: Any) -> None:
            # Fail instead of blocking forever
            asyncio.run(asyncio.wait_for(coro, timeout=2 * TIMEOUT))

    asyncio_proxy = Asyncio()
    # Port 0 cannot be configured, so bind to a free port instead of the configured one
    asyncio_proxy.port_override = 0
    environment.setattr(server, "asyncio", asyncio_proxy)
    environment.setenv("WAVEMETERS", '[[4711, "127.0.0.1", 5555]]')

    with caplog.at_level(logging.INFO, logger=server.__name__):
        server.run()

    assert asyncio_proxy.requested == [("127.0.0.1", 5555)]
    assert isinstance(interrupter[0].exception(), KeyboardInterrupt)
    assert asyncio_proxy.client.done()
    assert replies == [IDN_REPLY, "6.325E-7,7.8025E-7"]
    assert f"Starting SCPI daemon v{__version__}..." in messages(caplog)
    assert messages(caplog)[-3:] == STOP_MESSAGES
    assert Wavemeter._connected_wavemeters == set()
    assert fake_dll.callback is None


def import_server(run_name: str = "server_under_test") -> dict[str, Any]:
    """Execute server.py once more to test the code run at import time. The imported server module is not modified."""
    return runpy.run_path(server.__file__, run_name=run_name)


LIBRARY_DIRECTORY = os.path.join(os.path.dirname(os.path.abspath(server.__file__)), "wmControl")


@pytest.mark.parametrize(
    "platform, connection_type, expected",
    [
        ("win32", None, os.path.join(LIBRARY_DIRECTORY, "wlmData.dll")),
        ("win32", "REMOTE", os.path.join(LIBRARY_DIRECTORY, "wlmData.dll")),
        # The library installed with the wavemeter application
        ("win32", "LOCAL", "C:/Windows/System32/wlmData.dll"),
        ("linux", None, os.path.join(LIBRARY_DIRECTORY, "libwlmData.so")),
        ("linux", "REMOTE", os.path.join(LIBRARY_DIRECTORY, "libwlmData.so")),
        # There is no library for other platforms
        ("darwin", None, None),
        ("darwin", "LOCAL", None),
    ],
)
def test_library_path(environment: pytest.MonkeyPatch, platform: str, connection_type: str | None, expected: str):
    environment.setattr(sys, "platform", platform)
    if connection_type is not None:
        environment.setenv("CONNECTION_TYPE", connection_type)

    module = import_server()

    assert module["dll_path"] == expected


def test_library_directory_is_independent_of_the_working_directory():
    assert os.path.isabs(LIBRARY_DIRECTORY)
    assert os.path.isfile(os.path.join(LIBRARY_DIRECTORY, "wlmData.py"))


def test_local_connection_is_not_supported_on_linux(environment: pytest.MonkeyPatch):
    environment.setattr(sys, "platform", "linux")
    environment.setenv("CONNECTION_TYPE", "LOCAL")

    with pytest.raises(ValueError, match="Cannot connect locally using Linux."):
        import_server()


@pytest.mark.parametrize("max_clients, expected", [(None, 100), ("7", 7)])
def test_max_clients_is_configurable(environment: pytest.MonkeyPatch, max_clients: str | None, expected: int):
    environment.setattr(sys, "platform", "linux")
    if max_clients is not None:
        environment.setenv("MAX_CLIENTS", max_clients)

    assert import_server()["MAX_CLIENTS"] == expected


def test_importing_the_server_does_not_start_it(environment: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    environment.setattr(sys, "platform", "linux")
    environment.setenv("WAVEMETERS", "[[4711, null, 5555]]")

    with caplog.at_level(logging.INFO):
        module = import_server()

    assert callable(module["run"])
    assert caplog.records == []


def test_executing_the_server_as_script_starts_it(environment: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    """`python server.py` runs the daemon, which stops immediately, because there are no wavemeters configured."""
    environment.setattr(sys, "platform", "linux")

    with caplog.at_level(logging.INFO):
        import_server(run_name="__main__")

    assert [(record.name, record.getMessage()) for record in caplog.records] == [
        ("__main__", "No wavemeters defined. Check the 'WAVEMETERS' environment variable.")
    ]
