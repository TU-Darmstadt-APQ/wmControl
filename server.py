#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import sys
from typing import Any, Callable, Coroutine, Iterable, Sequence

from decouple import UndefinedValueError, config
from pydantic import IPvAnyInterface, ValidationError
from scpi import Commands, split_line

from _version import __version__
from config_parser import parse_log_level, parse_wavemeter_config
from scpi_protocol import (
    HardwareErrorException,
    InputBufferOverrunException,
    ScpiException,
    UnexpectedNumberOfParameterException,
    create_scpi_protocol,
)
from wmControl.wavemeter import Wavemeter
from wmControl.wlmConst import WavemeterException, WavemeterServerInitialized, WavemeterServerShutdown

# The library is located relative to this file, not relative to the current working directory of the process
_library_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wmControl")

dll_path = None
if sys.platform == "win32":
    if config("CONNECTION_TYPE", default="REMOTE") == "LOCAL":
        dll_path = "C:/Windows/System32/wlmData.dll"
    else:
        dll_path = os.path.join(_library_path, "wlmData.dll")
elif sys.platform == "linux":
    if config("CONNECTION_TYPE", default="REMOTE") == "LOCAL":
        raise ValueError("Cannot connect locally using Linux.")
    dll_path = os.path.join(_library_path, "libwlmData.so")

# The maximum number of simultaneous client connections per wavemeter. The SCPI port is not authenticated, so without
# a limit any host that can reach it can exhaust the file descriptors of the server.
MAX_CLIENTS = config("MAX_CLIENTS", default=100, cast=int)

# The maximum length of a request line in bytes, not including the terminator. The longest request the protocol knows is a
# measurement query with a list of 64 channels, which is less than 300 bytes long. 4 KiB allows a client to chain more
# than a dozen of them in one line, while a client cannot make the server buffer more than 8 KiB of input.
MAX_LINE_LENGTH = 4096


async def read_stream(reader: asyncio.StreamReader, job_queue: asyncio.Queue[bytes | ScpiException]) -> None:
    """
    Reads input from client out of stream. If the client sends a line, that is longer than the limit of the reader,
    an InputBufferOverrunException is queued instead of a request and no more input is read.

    Parameter
    ---------
    reader: asyncio.StreamReader
        Reader of client connection.
    requests: janus.AsyncQueue
        Queue receiving requests from stream.
    """
    request: bytes
    try:
        async for request in reader:
            # Commands are separated by a newline
            if not request:
                # The client closed the connection
                break
            logging.getLogger(__name__).debug("Received '%s' from client.", request)
            await job_queue.put(request)
    except ValueError:
        # The line is longer than the limit of the reader. The reader has already dropped a part of the line, so the
        # rest of it must not be parsed as a request. Tell the worker to reply with an error and to hang up.
        logging.getLogger(__name__).info("Closing connection. The client sent a line longer than the input buffer.")
        await job_queue.put(InputBufferOverrunException())
        return
    # The client has closed its side of the connection. Signal the worker, that there will be no more requests after it
    # has processed the remaining jobs.
    await job_queue.put(b"")


async def write_stream(
    writer: asyncio.StreamWriter,
    protocol: Commands,
    job_queue: asyncio.Queue[bytes | ScpiException],
    device_timeout: float,
) -> None:
    """
    Parses the SCPI request and replies if needed. This is the main worker, because it parses the SCPI request and does
    the error handling.

    Parameter
    ---------
    writer: asyncio.StreamWriter
        Writer of client connection.
    measurements: janus.AsyncQueue
        Queue holding the results.
    """
    while "sending replies":
        request = await job_queue.get()
        if isinstance(request, ScpiException):
            # The input could not be read. Reply with the error and terminate the connection.
            writer.write(f"{request}\n".encode())
            await writer.drain()
            break
        if not request:
            # The client has closed the connection and all requests have been processed
            break
        try:
            request_str = request.decode().rstrip()
        except UnicodeDecodeError:
            continue  # TODO: reply with an error

        # Try to decode SCPI request.
        try:
            scpi_requests = split_line(request_str)
        except KeyError:
            logging.getLogger(__name__).info("Received unknown request: '%s'.", request_str)
            continue
            # await requests.put('Received unknown command.')
            # TODO: reply with an error

        for scpi_request in scpi_requests:
            try:
                parsed_command = protocol[scpi_request.name]
            except KeyError:
                # TODO: reply with an error
                logging.getLogger(__name__).info("Unknown request received: '%s'.", scpi_requests)
                break
            if not isinstance(parsed_command, dict):
                # The command is part of the protocol, but it is not implemented. Only its description is registered.
                # TODO: reply with an error
                logging.getLogger(__name__).info("Unsupported request received: '%s'.", scpi_request.name)
                continue
            logging.getLogger(__name__).debug("Received SCPI request: %s", parsed_command.get("doc", parsed_command))
            try:
                function_call = parsed_command["get" if scpi_request.query else "set"]
            except KeyError:
                # TODO: reply with an error
                continue
            result: str

            try:
                call_args = (parsed_command["decode"](scpi_request.args),) if scpi_request.args else ()
                try:
                    # Test the number of parameters before calling the function, because a coroutine function, that is
                    # wrapped by a decorator will not raise the TypeError before it is awaited.
                    inspect.signature(function_call).bind(*call_args)
                    coro = function_call(*call_args)
                except TypeError:
                    raise UnexpectedNumberOfParameterException from None
                result = await coro
            except ScpiException as exc:
                # Return a SCPI error
                writer.write(f"{exc}\n".encode())
                # Wait for the client to read the reply. Otherwise, a client that does not read its replies can grow
                # the write buffer without limit.
                await writer.drain()
                continue
            except WavemeterException as exc:
                # The wavemeter returned an error. Do not terminate the connection, but tell the client.
                logging.getLogger(__name__).info("Error while querying the wavemeter: %r", exc)
                writer.write(f"{HardwareErrorException()}\n".encode())
                continue
            except TimeoutError:
                logging.getLogger(__name__).debug("Timeout error while querying the wavemeter. Dropping request.")
                break

            if scpi_request.query:
                writer.write((parsed_command["encode"](result) + "\n").encode())
                await writer.drain()


def create_client_handler(
    wavemeter: Wavemeter,
) -> Callable[[asyncio.StreamReader, asyncio.StreamWriter], Coroutine[Any, Any, None]]:
    """
    A closure to inject the wavemeter into the client callback handler.

    Parameters
    ----------
    wavemeter: Wavemeter
        The wavemeter managed by this handler

    Returns
    -------
    Callable
        The client_connected_cb callback that can be passed to asyncio.start_server().
    """
    active_clients = 0

    async def client_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """
        The client handler exclusively serves a single client and passes the commands to the wavemeter while returning
        the results to the client. The input (reader) and output (writer) is separated by a queue to minimize any
        lag introduced by delays with the wavemeter communication.

        Parameter
        ---------
        reader : asyncio.StreamReader
            Handles the incoming traffic.
        writer : asyncio.StreamWriter
            Pushes the outbound traffic to the client.
        """
        # Limit the size of the job queue to create backpressure on the input
        job_queue: asyncio.Queue[bytes | ScpiException] = asyncio.Queue(maxsize=5)
        pending_tasks: set[asyncio.Task] = set()  # Set with TODOs.

        # Read the inputs from the client
        input_task = asyncio.create_task(read_stream(reader, job_queue=job_queue))
        pending_tasks.add(input_task)

        # Execute commands and send back the results
        protocol = create_scpi_protocol(wavemeter)
        publish = asyncio.create_task(write_stream(writer, protocol, job_queue, device_timeout=2.0))
        pending_tasks.add(publish)

        try:
            while pending_tasks:
                done: set[asyncio.Task]
                done, pending_tasks = await asyncio.wait(pending_tasks, return_when=asyncio.FIRST_COMPLETED)
                for completed_task in done:
                    try:
                        task_exc = completed_task.exception()  # Raises a CancelledError if the task has been cancelled
                    except asyncio.exceptions.CancelledError:
                        # If the task was canceled, there is no further action needed.
                        continue
                    if task_exc is not None:
                        # An exception was raised. Terminate now.
                        logging.getLogger(__name__).error("Error while serving client.", exc_info=task_exc)
                    elif completed_task is input_task:
                        # The client has closed its side of the connection. Do not cancel the worker, because it needs
                        # to reply to the requests, that are still queued. It will terminate when it is done.
                        continue
                    for pending_task in pending_tasks:
                        pending_task.cancel()
                    try:
                        await asyncio.gather(*pending_tasks)
                    except asyncio.CancelledError:
                        pass
        finally:
            logging.getLogger(__name__).debug("Shutting down client handler.")
            # Cancel all remaining tasks
            for pending_task in pending_tasks:
                pending_task.cancel()
            try:
                await asyncio.gather(*pending_tasks)
            except asyncio.CancelledError:
                pass
            finally:
                try:
                    await writer.drain()
                    writer.close()
                    await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
                except OSError:
                    # Catches TimeoutErrors (from wait_for) and ConnectionErrors (from writer.drain())
                    pass

    async def limited_client_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """
        Serve the client using the client_handler(), unless there are already MAX_CLIENTS connected to this wavemeter.
        In that case the connection is closed immediately.
        """
        nonlocal active_clients
        if active_clients >= MAX_CLIENTS:
            logging.getLogger(__name__).info(
                "Rejecting client. The maximum number of clients (%i) is already connected.", MAX_CLIENTS
            )
            writer.close()
            return
        active_clients += 1
        try:
            await client_handler(reader, writer)
        finally:
            active_clients -= 1

    return limited_client_handler


async def monitor_wavemeter(wavemeter: Wavemeter) -> None:
    """
    Monitors the wavemeter events and waits for a shutdown event. There are two events involved. One is the
    WavemeterServerShutdown event, the other is the WavemeterServerInitialized event if its value is 0.

    The function returns when the monitored wavemeter has shut down.

    Parameters
    ----------
    wavemeter: Wavemeter
        The wavemeter to be monitored
    """
    async for event in wavemeter.read_events():
        if isinstance(event, WavemeterServerShutdown):
            break
        if isinstance(event, WavemeterServerInitialized) and event.value == 0:
            break


async def create_wm_server(product_id: int, interface: str | Sequence[str] | None, port: int) -> None:
    """
    Create a wavemeter SCPI server. The server listens at the given port and passes the commands to the wavemeter with
    the given product_id.

    Parameter
    ---------
    product_id: int
        Version of the WM. Works like a serial number just not named like it.
    application_path: str or None
        The Windows of the HighFinesse
    interface: str or Sequence[str] or None
        The interface to listen on. If a str is given, the server is bound to that interface. If a sequence is given,
        the server is bound to the interfaces given. If set to None, the server is bound to all available interfaces.
    port: int
        The port number to listen at. The port of a configured wavemeter is validated by parse_wavemeter_config().
    """
    while "running the server":
        pending_tasks: set[asyncio.Task] = set()
        async with Wavemeter(product_id, application_path=None, dll_path=dll_path) as wavemeter:  # Activate wavemeter.
            server = await asyncio.start_server(
                client_connected_cb=create_client_handler(wavemeter), host=interface, port=port, limit=MAX_LINE_LENGTH
            )

            monitor_task = asyncio.create_task(monitor_wavemeter(wavemeter))
            pending_tasks.add(monitor_task)

            async with server:
                logging.getLogger(__name__).info(
                    "Serving wavemeter %i on %s",
                    wavemeter.product_id,
                    ", ".join(f"{sock.getsockname()[0]}:{sock.getsockname()[1]}" for sock in server.sockets),
                )
                client_task = asyncio.create_task(server.serve_forever())
                pending_tasks.add(client_task)
                try:
                    done, pending_tasks = await asyncio.wait(pending_tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    # Stop listening and disconnect the clients. Otherwise, Server.wait_closed() blocks until the last
                    # client has disconnected on its own. Not all versions of Python close the clients, when
                    # Server.serve_forever() is cancelled.
                    server.close()
                    server.close_clients()

                for pending_task in pending_tasks:
                    pending_task.cancel()
                try:
                    await asyncio.gather(*pending_tasks)
                except asyncio.CancelledError:
                    pass

                if monitor_task in done:
                    await asyncio.sleep(0.5)
                    logging.getLogger(__name__).info(
                        "Restarting the wavemeter GUI for wavemeter %i.", wavemeter.product_id
                    )


async def main(wavemeter_config: Iterable[tuple[int, IPvAnyInterface | Sequence[IPvAnyInterface] | None, int]]):
    server_list: set[asyncio.Task] = set()
    wavemeters_configured: set[int] = set()

    logging.getLogger(__name__).warning("#################################################")
    logging.getLogger(__name__).warning("Starting SCPI daemon v%s...", __version__)
    logging.getLogger(__name__).warning("#################################################")

    for wavemeter_id, interface, port in wavemeter_config:
        if interface is not None:
            try:
                interface_str = [str(iface.ip) for iface in interface]
            except TypeError:
                # Not an iterable
                interface_str = str(interface.ip)
        else:
            interface_str = None

        server = asyncio.create_task(create_wm_server(wavemeter_id, interface_str, port))
        server_list.add(server)
        wavemeters_configured.add(wavemeter_id)

    logging.getLogger(__name__).info(
        "Wavemeter configurations found for: %s.", ",".join(map(str, sorted(wavemeters_configured)))
    )
    await asyncio.gather(*server_list)


def run() -> None:
    """
    Configure the logging, read the wavemeter configuration from the environment and run the SCPI daemon until it is
    interrupted.
    """
    logging.basicConfig(
        # format="%(asctime)s.%(msecs)03d %(levelname)-8s %(message)s",
        format="%(message)s",
        level=config("APPLICATION_LOG_LEVEL", default=logging.INFO, cast=parse_log_level),
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # 536: Quips B WS-6 192.168.1.240
    # 4711: Quips B WS-8 192.168.1.240
    # 4734: Quips C WS-8 192.168.1.45
    try:
        wavemeters = parse_wavemeter_config(config("WAVEMETERS"))
    except UndefinedValueError:
        logging.getLogger(__name__).error("No wavemeters defined. Check the 'WAVEMETERS' environment variable.")
    except ValidationError as validation_exc:
        logging.getLogger(__name__).error(f"Invalid wavemeter configuration: {validation_exc}")
    else:
        try:
            asyncio.run(main(wavemeters))
        except KeyboardInterrupt:
            pass
        finally:
            logging.getLogger(__name__).warning("#################################################")
            logging.getLogger(__name__).warning("Stopping SCPI daemon...")
            logging.getLogger(__name__).warning("#################################################")


if __name__ == "__main__":
    run()
