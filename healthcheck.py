#!/usr/bin/env python3
"""
The health check of the Docker image. It connects to the SCPI server of every configured wavemeter, sends an
identification query and waits for a reply. A listening socket alone does not tell, whether the daemon still serves its
clients, because the operating system accepts connections even if the event loop is stuck.

The exit code is 0, if all servers have replied and 1 otherwise.
"""

from __future__ import annotations

import socket
import sys

from decouple import config

from config_parser import parse_wavemeter_config

TIMEOUT = 5.0  # in seconds, for connecting and for the reply


def query_server(host: str, port: int) -> None:
    """
    Send an identification query to a SCPI server and wait for the reply.

    Parameters
    ----------
    host: str
        The hostname or ip address of the server
    port: int
        The port of the server

    Raises
    ------
    OSError
        If the server cannot be reached, does not reply in time or closes the connection without a reply.
    """
    with socket.create_connection((host, port), timeout=TIMEOUT) as connection:
        connection.sendall(b"*IDN?\n")
        # Any reply will do. A SCPI error shows that the server is alive as well. Read the whole line, because closing
        # a connection with unread data resets it and the server would log an error for every health check.
        with connection.makefile("rb") as reply:
            if not reply.readline():
                raise ConnectionError("The connection was closed by the server")


def main() -> int:
    """
    Query all wavemeter servers configured via the WAVEMETERS environment variable.

    Returns
    -------
    int
        0 if all servers have replied, 1 otherwise
    """
    for product_id, interface, port in parse_wavemeter_config(config("WAVEMETERS")):
        if interface is None:
            # The server is bound to all interfaces
            host = "localhost"
        elif isinstance(interface, tuple):
            host = str(interface[0].ip)
        else:
            host = str(interface.ip)
        try:
            query_server(host, port)
        except OSError as exc:
            print(f"The server of wavemeter {product_id} ({host}:{port}) does not reply: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
