[![CI workflow](https://img.shields.io/github/actions/workflow/status/TU-Darmstadt-APQ/wmControl/ci.yml?branch=main&label=ci&logo=github)](../../actions?workflow=ci)
[![code style](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/psf/black)
[![License: GPL v3](https://img.shields.io/badge/License-GPL%20v3-blue.svg)](LICENSE)
![Docker](https://img.shields.io/badge/docker-%230db7ed.svg?style=flat&logo=docker&logoColor=white)
# wmControl
Wavemeter HighFinesse WS8 control via ethernet.

Creates a host which serves for every connected wavemeter. It uses SCPI for communication with the wavemeters.

<!-- START doctoc generated TOC please keep comment here to allow auto update -->
<!-- DON'T EDIT THIS SECTION, INSTEAD RE-RUN doctoc TO UPDATE -->

## Contents

- [Installation instructions](#installation-instructions)
- [Linux](#linux)
- [Windows](#windows)
- [Usage](#usage)
- [Development](#development)
- [Security considerations](#security-considerations)
- [Versioning](#versioning)
- [Authors](#authors)
- [License](#license)

<!-- END doctoc -->

## Installation instructions
The dependencies are pinned with their hashes in `requirements.txt`, so only the reviewed files are installed.
## Linux
```bash
python3 -m venv env  # Create a virtual environment
source env/bin/activate
pip install --require-hashes -r requirements.txt
```

## Windows
```
conda install pip
pip install --require-hashes -r requirements.txt
```

## Usage
Clients talk to the server using SCPI commands over a raw TCP socket. The following example queries the wavelength of
channels 1 and 2:
```python
import asyncio


async def main():
    request = "MEASURE:WAVELENGTH? (@1,2)\n"  # SCPI-command
    reader, writer = await asyncio.open_connection(interface, port)  # Interface and port of wavemeter server.
    writer.write(request.encode())
    await writer.drain()

    # The results of all channels are returned as a comma separated list in a single line
    wave_1, wave_2 = (await reader.readline()).decode().rstrip().split(",")
    print("Wavelength channel 1: ", wave_1)
    print("Wavelength channel 2: ", wave_2)

    writer.close()
    await writer.wait_closed()


asyncio.run(main())
```

## Development
The test and development tools are defined as dependency groups in `pyproject.toml`. The `--group` parameter requires
[pip >= 25.1](https://ichard26.github.io/blog/2025/04/whats-new-in-pip-25.1/):
```bash
pip install --require-hashes -r requirements.txt
pip install --group dev
pre-commit install
```

`requirements.txt` is generated from the version ranges in `pyproject.toml`. Do not edit it by hand. After changing a
dependency in `pyproject.toml`, regenerate it with [uv](https://docs.astral.sh/uv/):
```bash
pip install --group lock
scripts/update-requirements.sh            # keep the current pins where pyproject.toml still allows them
scripts/update-requirements.sh --upgrade  # move every pin to the newest allowed version
```
The workflow "Update requirements" does this once a day and opens a pull request if there are new versions.

To configure the host use a *.env*-file. Within it, a wavemeter is represented by a list of the version of the wavemeter,
the IP-address or interface of the host and a port of the host. You can also use a *.bat*-file to automate the host.

An example for both is shown in the example dictionary.

## Security considerations
The SCPI server is a raw TCP socket server. As usual for SCPI over raw sockets, there is **no authentication and no
encryption**. Every host that can reach the port can query the wavemeter. The server only implements queries and does
not expose any command that changes the state of the wavemeter.

* Bind each wavemeter to the IP address of a trusted (lab) network interface. Setting the interface to `null` binds the
  server to *all* interfaces of the host. Use `"127.0.0.1"` to serve local clients only.
* Do not expose the port to untrusted networks. Use a firewall, or a VPN/SSH tunnel for remote access.
* A request line is limited to 4 KiB and a channel list to 64 channels. A longer line is answered with the SCPI error
  `-363,INPUT BUFFER OVERRUN` and the connection is closed. The number of simultaneous clients per
  wavemeter is limited to 100 and can be changed using the `MAX_CLIENTS` environment variable. Idle connections are not
  closed by the server.
* The connection from the server to the HighFinesse wavemeter application (see `wlmData.ini`) is not authenticated
  either and must be kept on a trusted network.

## Versioning

We use [SemVer](http://semver.org/) for versioning. For the versions available, see the [tags on this repository](../../tags).

## Authors

* **Simon Schultheis** - *Initial work* - [cacigev](https://github.com/cacigev)
* Patrick Baus - [PatrickBaus](https://github.com/PatrickBaus)

## License


This project is licensed under the GPL v3 license - see the [LICENSE](LICENSE) file for details
