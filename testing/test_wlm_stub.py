"""
Tests for the stub of the wavemeter library, that is used by the smoke test of the Docker image (see
testing/smoke/smoke-test.sh). The tests make sure, that the committed C source matches the bindings. If a C compiler is
available, the stub is compiled and loaded by the real bindings using ctypes.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

import wmControl.wlmData as wlmData
from testing import wlm_stub
from testing.conftest import with_timeout
from testing.test_server import Client, ScpiServer
from wmControl.wavemeter import Wavemeter
from wmControl.wlmConst import NoValueError, WavemeterType

PRODUCT_ID = 4711
C_COMPILER = shutil.which("cc") or shutil.which("gcc")


def test_committed_stub_is_up_to_date():
    """The stub is generated from the bindings. Regenerate it as described in testing/wlm_stub.py if this test fails."""
    assert wlm_stub.STUB_SOURCE.read_text(encoding="utf-8") == wlm_stub.generate()


def test_stub_exports_exactly_the_functions_bound_by_load_dll():
    exported = wlm_stub.read_exported_functions(wlm_stub.STUB_SOURCE.read_text(encoding="utf-8"))
    prototypes = wlm_stub.read_c_prototypes()

    assert len(prototypes) == 166
    assert exported == set(prototypes)


def test_stub_implements_known_functions_only():
    assert set(wlm_stub.IMPLEMENTATIONS) <= set(wlm_stub.read_c_prototypes())


def test_generated_prototypes():
    source = wlm_stub.generate()

    assert "\ndouble GetWavelengthNum(int32_t p0, double p1) {\n" in source
    assert "\nvoid ClearWLMEvents(void) {\n}\n" in source
    assert "\nintptr_t Instantiate(int32_t p0, int32_t p1, intptr_t p2, int32_t p3) {\n    return 1;\n}\n" in source
    assert "\nint32_t SetSwitcherChannel(int32_t p0) {\n    return 0;\n}\n" in source


@pytest.fixture(scope="module")
def stub_library(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile the stub the same way the smoke test does."""
    if C_COMPILER is None or os.name == "nt":
        pytest.skip("Needs a C compiler, that builds a shared library for ctypes.CDLL")
    library = tmp_path_factory.mktemp("stub") / "libwlmData.so"
    subprocess.run(
        [C_COMPILER, "-shared", "-fPIC", "-Wall", "-Werror", "-o", str(library), str(wlm_stub.STUB_SOURCE)],
        check=True,
        timeout=60,
    )
    return library


def test_compiled_stub_can_be_loaded_by_the_bindings(stub_library: Path):
    # ctypes raises an AttributeError, if a function is not exported by the library
    dll = wlmData.LoadDLL(str(stub_library))

    assert wlmData.dll is dll
    assert wlmData.get_wavemeter_count(dll) == 1
    assert wlmData.get_wavemeter_index(dll, PRODUCT_ID) == 0


async def test_wavemeter_driver_with_compiled_stub(stub_library: Path):
    async with Wavemeter(PRODUCT_ID, application_path=None, dll_path=str(stub_library)) as wavemeter:
        assert await with_timeout(wavemeter.get_wavemeter_info()) == (
            WavemeterType(wlm_stub.WAVEMETER_TYPE),
            PRODUCT_ID,
            (wlm_stub.SOFTWARE_REVISION, wlm_stub.COMPILATION_NUMBER),
        )
        assert await with_timeout(wavemeter.get_wavelength(0)) == Decimal("632.5e-9")
        assert await with_timeout(wavemeter.get_wavelength(1)) == Decimal("780.25e-9")
        assert await with_timeout(wavemeter.get_frequency(0)) == Decimal("473.5e12")
        assert await with_timeout(wavemeter.get_frequency(1)) == Decimal("384.25e12")
        with pytest.raises(NoValueError):
            await with_timeout(wavemeter.get_wavelength(2))
        assert await with_timeout(wavemeter.get_temperature()) == Decimal("23.5")
        assert await with_timeout(wavemeter.get_channel_count()) == 8
        assert await with_timeout(wavemeter.get_channel()) == [0]
        assert await with_timeout(wavemeter.get_calibration_wavelength()) == Decimal("633")
        assert await with_timeout(wavemeter.get_calibration_wavelength(pre_calibration=True)) == Decimal("632.75")
        assert await with_timeout(wavemeter.get_switch_mode()) is False
        await with_timeout(wavemeter.set_switch_mode(True))
        await with_timeout(wavemeter.set_channel(1))


async def test_scpi_server_with_compiled_stub(stub_library: Path):
    """The queries and replies of the smoke test."""
    async with Wavemeter(PRODUCT_ID, application_path=None, dll_path=str(stub_library)) as wavemeter:
        scpi_server = ScpiServer(wavemeter)
        await scpi_server.start()
        try:
            client: Client = await scpi_server.connect()
            assert await client.query("*IDN?") == "HIGHFINESSE,WS8,4711,7.263"
            assert await client.query("MEAS:WAVE? (@1,2,3)") == "6.325E-7,7.8025E-7,9.91E+37"
            assert await client.query("MEAS:FREQ? (@1)") == "4.735E+14"
            assert await client.query("MEAS:TEMP?") == "23.5"
            assert await client.query("MEAS:WAVE? (@0)") == "-222,DATA OUT OF RANGE"
        finally:
            await scpi_server.stop()
