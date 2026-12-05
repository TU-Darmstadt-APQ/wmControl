"""
Tests for the health check of the Docker image. The health check is a blocking script, so it is run in a thread, while
the servers it queries are served by the event loop of the test.
"""

from __future__ import annotations

import asyncio
import logging
import runpy
import socket
from typing import AsyncIterator, Awaitable, Callable

import decouple
import pytest
import pytest_asyncio

import healthcheck
import server
from testing.conftest import with_timeout
from testing.fake_wlm import DEFAULT_PRODUCT_ID, FakeWlmDll
from wmControl.wavemeter import Wavemeter

Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


class Servers:
    """Starts servers on free ports of the loopback interface and counts their connections."""

    def __init__(self) -> None:
        self.servers: list[asyncio.Server] = []
        self.connections: dict[int, int] = {}
        self.release = asyncio.Event()
        # The ports of the servers, whose handlers are done with a client
        self.finished: asyncio.Queue[int] = asyncio.Queue()

    async def start(self, handler: Handler, host: str = "127.0.0.1") -> int:
        """Start a server and return its port."""

        async def counting_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            self.connections[port] += 1
            try:
                await handler(reader, writer)
            finally:
                writer.close()
                self.finished.put_nowait(port)

        started_server = await asyncio.start_server(counting_handler, host=host, port=0)
        self.servers.append(started_server)
        port = started_server.sockets[0].getsockname()[1]
        self.connections[port] = 0
        return port

    async def reply(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """A server that answers every line like a SCPI server reporting an error."""
        async for _ in reader:
            writer.write(b"-240,HARDWARE ERROR\n")
            await writer.drain()

    async def hang_up(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """A server that reads the request and closes the connection without a reply."""
        await reader.readline()

    async def stay_silent(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """A server that accepts the connection, but never replies (until the test is done)."""
        await self.release.wait()

    async def stop(self) -> None:
        self.release.set()
        for started_server in self.servers:
            started_server.close()
            await with_timeout(started_server.wait_closed())


@pytest_asyncio.fixture
async def servers() -> AsyncIterator[Servers]:
    test_servers = Servers()
    try:
        yield test_servers
    finally:
        await test_servers.stop()


@pytest_asyncio.fixture
async def scpi_port(fake_dll: FakeWlmDll, servers: Servers) -> AsyncIterator[int]:
    """The port of a SCPI server, that serves the fake wavemeter using the client handler of the application."""
    async with Wavemeter(DEFAULT_PRODUCT_ID, application_path=None, dll_path="unused") as wavemeter:
        yield await servers.start(server.create_client_handler(wavemeter))
        await servers.stop()


def closed_port() -> int:
    """A port of the loopback interface, that nobody listens on."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Configure the health check using environment variables only and ignore the .env file of a developer."""
    environment_only = decouple.Config(decouple.RepositoryEmpty())
    monkeypatch.setattr(decouple, "config", environment_only)
    monkeypatch.setattr(healthcheck, "config", environment_only)
    monkeypatch.delenv("WAVEMETERS", raising=False)
    return monkeypatch


async def run_main() -> int:
    return await with_timeout(asyncio.to_thread(healthcheck.main), timeout=2 * healthcheck.TIMEOUT)


async def query_server(port: int, host: str = "127.0.0.1") -> None:
    await with_timeout(asyncio.to_thread(healthcheck.query_server, host, port), timeout=2 * healthcheck.TIMEOUT)


# query_server()


def test_timeout_is_shorter_than_the_timeout_of_the_docker_health_check():
    assert healthcheck.TIMEOUT == 5.0


async def test_query_server_succeeds_if_the_scpi_server_replies(scpi_port: int, fake_dll: FakeWlmDll):
    assert await query_server(scpi_port) is None

    # The identification query was answered by the wavemeter
    assert len(fake_dll.GetWLMVersion.calls) == 4


async def test_query_server_disconnects_without_an_error(
    scpi_port: int, servers: Servers, caplog: pytest.LogCaptureFixture
):
    """
    The health check runs every few seconds. It must read the whole reply before it disconnects. Otherwise, the
    connection is reset and the server logs an error for every health check.
    """
    with caplog.at_level(logging.INFO, logger=server.__name__):
        await query_server(scpi_port)
        # Wait until the server is done with the client
        assert await with_timeout(servers.finished.get()) == scpi_port

    assert [record.getMessage() for record in caplog.records if record.name == server.__name__] == []


async def test_query_server_accepts_scpi_errors(scpi_port: int, fake_dll: FakeWlmDll):
    """The server is alive, even if the wavemeter is not."""
    fake_dll.overrides["GetWLMVersion"] = -5

    assert await query_server(scpi_port) is None


async def test_query_server_fails_if_the_server_closes_the_connection(servers: Servers):
    port = await servers.start(servers.hang_up)

    with pytest.raises(ConnectionError, match="The connection was closed by the server"):
        await query_server(port)
    assert servers.connections[port] == 1


async def test_query_server_fails_if_nobody_listens():
    with pytest.raises(ConnectionRefusedError):
        await query_server(closed_port())


async def test_query_server_fails_if_the_server_does_not_reply_in_time(
    servers: Servers, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(healthcheck, "TIMEOUT", 0.05)
    port = await servers.start(servers.stay_silent)

    with pytest.raises(TimeoutError):
        await query_server(port)
    assert servers.connections[port] == 1


# main()


async def test_main_queries_the_scpi_server(environment: pytest.MonkeyPatch, scpi_port: int, capsys):
    environment.setenv("WAVEMETERS", f'[[4711, "127.0.0.1", {scpi_port}]]')

    assert await run_main() == 0
    assert capsys.readouterr().err == ""


async def test_main_queries_all_servers(environment: pytest.MonkeyPatch, servers: Servers, capsys):
    first = await servers.start(servers.reply)
    # A server bound to all interfaces is queried via localhost
    second = await servers.start(servers.reply, host=None)
    third = await servers.start(servers.reply)
    environment.setenv(
        "WAVEMETERS",
        f'[[4711, "127.0.0.1/8", {first}], [536, null, {second}], [1000, ["127.0.0.1", "127.0.0.2"], {third}]]',
    )

    assert await run_main() == 0
    assert servers.connections == {first: 1, second: 1, third: 1}
    assert capsys.readouterr().err == ""


async def test_main_queries_the_first_interface_of_a_list(environment: pytest.MonkeyPatch, servers: Servers, capsys):
    # The server only listens on 127.0.0.1, but the first interface configured is 127.0.0.2
    port = await servers.start(servers.reply)
    environment.setenv("WAVEMETERS", f'[[1000, ["127.0.0.2", "127.0.0.1"], {port}]]')

    assert await run_main() == 1
    assert servers.connections[port] == 0
    assert capsys.readouterr().err.startswith(f"The server of wavemeter 1000 (127.0.0.2:{port}) does not reply: ")


async def test_main_stops_at_the_first_server_that_does_not_reply(
    environment: pytest.MonkeyPatch, servers: Servers, capsys
):
    first = await servers.start(servers.reply)
    second = await servers.start(servers.hang_up)
    third = await servers.start(servers.reply)
    environment.setenv(
        "WAVEMETERS", f'[[4711, "127.0.0.1", {first}], [536, "127.0.0.1", {second}], [1000, "127.0.0.1", {third}]]'
    )

    assert await run_main() == 1
    assert servers.connections == {first: 1, second: 1, third: 0}
    captured = capsys.readouterr()
    assert captured.err == (
        f"The server of wavemeter 536 (127.0.0.1:{second}) does not reply: The connection was closed by the server\n"
    )
    assert captured.out == ""


def test_main_fails_if_the_server_is_not_running(environment: pytest.MonkeyPatch, capsys):
    port = closed_port()
    environment.setenv("WAVEMETERS", f"[[4711, null, {port}]]")

    assert healthcheck.main() == 1
    assert capsys.readouterr().err.startswith(f"The server of wavemeter 4711 (localhost:{port}) does not reply: ")


def test_main_without_wavemeters(environment: pytest.MonkeyPatch):
    environment.setenv("WAVEMETERS", "[]")

    assert healthcheck.main() == 0


def test_main_requires_a_configuration(environment: pytest.MonkeyPatch):
    """Without a configuration the daemon does not start either, so the health check fails with an exception."""
    with pytest.raises(decouple.UndefinedValueError):
        healthcheck.main()


# Running the script


def run_script() -> int:
    """Execute healthcheck.py like `python healthcheck.py` and return its exit code."""
    with pytest.raises(SystemExit) as exc_info:
        runpy.run_path(healthcheck.__file__, run_name="__main__")
    return exc_info.value.code


async def test_script_exits_with_0_if_the_server_replies(environment: pytest.MonkeyPatch, scpi_port: int):
    environment.setenv("WAVEMETERS", f'[[4711, "127.0.0.1", {scpi_port}]]')

    assert await with_timeout(asyncio.to_thread(run_script), timeout=2 * healthcheck.TIMEOUT) == 0


def test_script_exits_with_1_if_the_server_does_not_reply(environment: pytest.MonkeyPatch, capsys):
    environment.setenv("WAVEMETERS", f'[[4711, "127.0.0.1", {closed_port()}]]')

    assert run_script() == 1
    assert "The server of wavemeter 4711" in capsys.readouterr().err


def test_importing_the_script_does_not_run_the_health_check(environment: pytest.MonkeyPatch):
    # There is no configuration, so running the health check would raise an exception
    module = runpy.run_path(healthcheck.__file__, run_name="healthcheck_under_test")

    assert callable(module["main"])
