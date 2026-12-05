"""Tests for the parsers of the environment configuration."""

from __future__ import annotations

import logging
from ipaddress import ip_interface
from pathlib import Path

import pytest
from pydantic import ValidationError

from config_parser import parse_log_level, parse_wavemeter_config


@pytest.mark.parametrize(
    "log_level, expected",
    [
        (10, logging.DEBUG),
        ("10", logging.DEBUG),
        (logging.WARNING, logging.WARNING),
        ("DEBUG", logging.DEBUG),
        ("debug", logging.DEBUG),
        ("Warning", logging.WARNING),
        ("ERROR", logging.ERROR),
        ("critical", logging.CRITICAL),
        # Unknown level names fall back to INFO
        ("verbose", logging.INFO),
        ("", logging.INFO),
    ],
)
def test_parse_log_level(log_level: int | str, expected: int):
    assert parse_log_level(log_level) == expected


def test_parse_wavemeter_config_with_interface_list():
    """A wavemeter can be bound to several interfaces."""
    result = parse_wavemeter_config('[[4734, ["127.0.0.1", "::1"], 5555], [511, "192.168.1.40/24", 5556]]')

    assert result == [
        (4734, (ip_interface("127.0.0.1"), ip_interface("::1")), 5555),
        (511, ip_interface("192.168.1.40/24"), 5556),
    ]
    # The server binds to the address of the interface
    assert str(result[1][1].ip) == "192.168.1.40"


@pytest.mark.parametrize(
    "wavemeter_config",
    [
        "",  # Not JSON
        "{}",  # Not a list
        "[[4734, null]]",  # The port is missing
        "[[4734, null, 5555, 1]]",  # Too many items
        '[[4734, ["127.0.0.1", "localhost"], 5555]]',  # Hostnames are not supported
    ],
)
def test_parse_wavemeter_config_rejects_invalid_configs(wavemeter_config: str):
    with pytest.raises(ValidationError):
        parse_wavemeter_config(wavemeter_config)


def test_parse_example_config():
    """The configuration shipped as an example must be valid."""
    example = Path(__file__).resolve().parent.parent / "examples" / "example.env"
    with open(example, encoding="utf-8") as file:
        (config,) = [line.split("=", 1)[1] for line in file if line.startswith("WAVEMETERS=")]

    assert parse_wavemeter_config(config) == [(4734, ip_interface("192.168.1.40"), 5555), (511, None, 5556)]


@pytest.mark.parametrize("port", [1, 80, 5555, 65535])
def test_parse_wavemeter_config_accepts_valid_ports(port: int):
    assert parse_wavemeter_config(f"[[4711, null, {port}]]") == [(4711, None, port)]


@pytest.mark.parametrize("port", [0, -1, -5555, 65536, 100000, "5555.5", '"http"', "null"])
def test_parse_wavemeter_config_rejects_invalid_ports(port: int | str):
    """Port 0 would make the operating system choose a random port, the other ports do not exist."""
    with pytest.raises(ValidationError):
        parse_wavemeter_config(f"[[4711, null, {port}]]")
    # A single invalid port invalidates the configuration
    with pytest.raises(ValidationError):
        parse_wavemeter_config(f'[[4711, null, 5555], [536, "127.0.0.1", {port}]]')
