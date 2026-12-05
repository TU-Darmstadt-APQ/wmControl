"""Tests for the ctypes bindings of the wavemeter library using a fake library."""

from __future__ import annotations

import ctypes
import logging
import re
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import wmControl.wlmData as wlmData
from testing.fake_wlm import FakeWlmDll
from wmControl import wlmConst
from wmControl.wlmConst import (
    HighSignalError,
    LowSignalError,
    NoValueError,
    NoWavemeterAvailable,
    ResourceNotAvailable,
    WavemeterException,
    WavemeterType,
)

# The C types used by wlmData.h and their ctypes counterparts
C_TYPES = {
    "void": None,
    "bool": ctypes.c_bool,
    "uint16_t": ctypes.c_uint16,
    "int32_t": ctypes.c_int32,
    "int64_t": ctypes.c_int64,
    "double": ctypes.c_double,
    "intptr_t": ctypes.c_void_p,
    "int32_t*": ctypes.POINTER(ctypes.c_int32),
    "int64_t*": ctypes.POINTER(ctypes.c_int64),
    "double*": ctypes.POINTER(ctypes.c_double),
    "char*": ctypes.POINTER(ctypes.c_char),
}
# The callback prototypes are documented in the bindings, but they are not functions exported by the library
CALLBACK_PROTOTYPES = {"CallbackProc", "CallbackProcEx"}


def read_c_prototypes() -> dict[str, tuple[str, list[str]]]:
    """
    Read the C prototypes from the comments of the bindings, which are generated from wlmData.h.

    Returns
    -------
    dict
        The return type and the types of the parameters by function name
    """
    source = Path(wlmData.__file__).read_text(encoding="utf-8")
    prototypes = {}
    for return_type, name, parameters in re.findall(r"^    # ([\w ]+?\*?) (\w+)\((.*)\)$", source, flags=re.MULTILINE):
        if name in CALLBACK_PROTOTYPES:
            continue
        parameter_types = [parameter.strip().rsplit(" ", 1)[0] for parameter in parameters.split(",")]
        prototypes[name] = (return_type, [] if parameter_types == ["void"] else parameter_types)
    return prototypes


C_PROTOTYPES = read_c_prototypes()


class LibraryLoader:
    """Replaces ctypes.CDLL and ctypes.WinDLL to record which one was used to load the library."""

    def __init__(self) -> None:
        self.loaded: list[tuple[str, str]] = []

    def __getattr__(self, name: str) -> Any:
        # Everything else is provided by ctypes
        return getattr(ctypes, name)

    def CDLL(self, path: str) -> FakeWlmDll:
        self.loaded.append(("CDLL", path))
        return FakeWlmDll(path)

    def WinDLL(self, path: str) -> FakeWlmDll:
        self.loaded.append(("WinDLL", path))
        return FakeWlmDll(path)


@pytest.fixture
def loader(monkeypatch: pytest.MonkeyPatch) -> LibraryLoader:
    """Do not load a real library. ctypes.WinDLL does not even exist on Linux."""
    library_loader = LibraryLoader()
    monkeypatch.setattr(wlmData, "ctypes", library_loader)
    return library_loader


@pytest.mark.parametrize("os_name, expected_loader", [("nt", "WinDLL"), ("posix", "CDLL")])
def test_load_dll_uses_the_calling_convention_of_the_platform(
    monkeypatch: pytest.MonkeyPatch, loader: LibraryLoader, os_name: str, expected_loader: str
):
    # Only replace the os module seen by the bindings. Patching os.name itself would affect the whole interpreter.
    monkeypatch.setattr(wlmData, "os", SimpleNamespace(name=os_name))
    assert wlmData.dll is None

    dll = wlmData.LoadDLL("path/to/library")

    assert loader.loaded == [(expected_loader, "path/to/library")]
    assert isinstance(dll, FakeWlmDll)
    assert wlmData.dll is dll


def test_load_dll_on_this_platform(loader: LibraryLoader):
    wlmData.LoadDLL("library")

    assert loader.loaded == [("WinDLL" if wlmData.os.name == "nt" else "CDLL", "library")]


def test_c_prototypes_were_found():
    assert len(C_PROTOTYPES) == 166
    assert C_PROTOTYPES["GetWavelengthNum"] == ("double", ["int32_t", "double"])
    assert C_PROTOTYPES["ClearWLMEvents"] == ("void", [])
    assert C_PROTOTYPES["Instantiate"] == ("intptr_t", ["int32_t", "int32_t", "intptr_t", "int32_t"])


def test_load_dll_declares_all_functions(loader: LibraryLoader):
    dll = wlmData.LoadDLL("library")

    assert set(dll.functions) == set(C_PROTOTYPES)


@pytest.mark.parametrize("name", sorted(C_PROTOTYPES))
def test_load_dll_declares_the_c_prototype(loader: LibraryLoader, name: str):
    """
    The prototype passed to ctypes must match the C prototype. Otherwise, ctypes truncates or misinterprets the
    parameters and return values (the default return type is a C int).
    """
    return_type, parameter_types = C_PROTOTYPES[name]

    function = wlmData.LoadDLL("library").functions[name]

    assert function.restype is C_TYPES[return_type]
    assert function.argtypes == [C_TYPES[parameter_type] for parameter_type in parameter_types]
    # Declaring the prototype must not call the function
    assert function.calls == []


@pytest.mark.parametrize("channel", [-1, 9, 100])
def test_invalid_channels_are_not_passed_to_the_library(fake_dll: FakeWlmDll, channel: int):
    for function in (wlmData.get_wavelength, wlmData.get_frequency, wlmData.set_channel):
        with pytest.raises(ValueError, match=f"Invalid channel number: {channel}"):
            function(fake_dll, channel)
    assert fake_dll.functions == {}


def test_register_callback(fake_dll: FakeWlmDll):
    def callback() -> None:
        """Never called"""

    wlmData.register_callback(fake_dll, wlmConst.cNotifyInstallCallbackEx, callback)
    assert fake_dll.callback is callback
    wlmData.register_callback(fake_dll, wlmConst.cNotifyRemoveCallback, -1)
    assert fake_dll.callback is None

    assert fake_dll.Instantiate.calls == [
        (wlmConst.cInstNotification, wlmConst.cNotifyInstallCallbackEx, callback, 0),
        (wlmConst.cInstNotification, wlmConst.cNotifyRemoveCallback, -1, 0),
    ]


def test_get_wavelength(fake_dll: FakeWlmDll):
    fake_dll.wavelengths = {1: 632.5, 9: 780.25}

    # The library returns nm and counts the channels starting at 1
    assert wlmData.get_wavelength(fake_dll, 0) == Decimal("632.5e-9")
    assert wlmData.get_wavelength(fake_dll, 8) == Decimal("780.25e-9")
    assert fake_dll.GetWavelengthNum.calls == [(1, 0.0), (9, 0.0)]


def test_get_frequency(fake_dll: FakeWlmDll):
    fake_dll.frequencies = {1: 473.5, 9: 384.25}

    # The library returns THz and counts the channels starting at 1
    assert wlmData.get_frequency(fake_dll, 0) == Decimal("473.5e12")
    assert wlmData.get_frequency(fake_dll, 8) == Decimal("384.25e12")
    assert fake_dll.GetFrequencyNum.calls == [(1, 0.0), (9, 0.0)]


@pytest.mark.parametrize(
    "function, library_function, quantity",
    [
        (wlmData.get_wavelength, "GetWavelengthNum", "wavelength"),
        (wlmData.get_frequency, "GetFrequencyNum", "frequency"),
    ],
)
@pytest.mark.parametrize(
    "error_code, exception",
    [
        (wlmConst.ErrNoValue, NoValueError),
        (wlmConst.ErrLowSignal, LowSignalError),
        (wlmConst.ErrBigSignal, HighSignalError),
        (wlmConst.ErrWlmMissing, NoWavemeterAvailable),
        (wlmConst.ErrNotAvailable, ResourceNotAvailable),
        # There is no special exception for these errors
        (wlmConst.ErrNoSignal, WavemeterException),
        (wlmConst.ErrBadSignal, WavemeterException),
        (wlmConst.ErrOutOfRange, WavemeterException),
        (-12345.0, WavemeterException),
    ],
)
def test_measurement_errors(
    fake_dll: FakeWlmDll,
    caplog: pytest.LogCaptureFixture,
    function,
    library_function: str,
    quantity: str,
    error_code: float,
    exception: type[WavemeterException],
):
    fake_dll.overrides[library_function] = float(error_code)

    with caplog.at_level(logging.ERROR, logger=wlmData.__name__), pytest.raises(WavemeterException) as exc_info:
        function(fake_dll, 2)

    assert type(exc_info.value) is exception
    assert exc_info.value.args == (f"Error reading {quantity} on channel %i", 2)
    # Only unknown error codes are logged
    is_known_error = error_code in wlmConst.wavemeter_exceptions
    assert [record.getMessage() for record in caplog.records] == (
        []
        if is_known_error
        else [f"Invalid return type received while calling '{function.__name__}': {int(error_code)}"]
    )


def test_switch_mode(fake_dll: FakeWlmDll):
    assert wlmData.get_switch_mode(fake_dll) is False

    wlmData.set_switch_mode(fake_dll, True)
    assert wlmData.get_switch_mode(fake_dll) is True
    wlmData.set_switch_mode(fake_dll, False)
    assert wlmData.get_switch_mode(fake_dll) is False

    assert fake_dll.SetSwitcherMode.calls == [(1,), (0,)]
    assert fake_dll.GetSwitcherMode.calls == [(0,)] * 3


def test_switcher_channel(fake_dll: FakeWlmDll):
    # The bindings use zero-based channels, the library starts counting at 1
    assert wlmData.get_channel(fake_dll) == [0]

    wlmData.set_channel(fake_dll, 0)
    assert wlmData.get_channel(fake_dll) == [0]
    wlmData.set_channel(fake_dll, 8)
    assert wlmData.get_channel(fake_dll) == [8]

    assert fake_dll.SetSwitcherChannel.calls == [(1,), (9,)]
    assert fake_dll.switcher_channel == 9


def test_set_auto_calibration_mode(fake_dll: FakeWlmDll):
    wlmData.set_auto_calibration_mode(fake_dll, True)
    assert fake_dll.auto_calibration == 1
    wlmData.set_auto_calibration_mode(fake_dll, False)
    assert fake_dll.auto_calibration == 0
    assert fake_dll.SetAutoCal.calls == [(1,), (0,)]


@pytest.mark.parametrize(
    "setter, library_function, value, message",
    [
        (wlmData.set_switch_mode, "SetSwitcherMode", True, "Error setting switch mode to True."),
        (wlmData.set_channel, "SetSwitcherChannel", 3, "Error setting channel to 3."),
        (
            wlmData.set_auto_calibration_mode,
            "SetAutoCal",
            False,
            "Error setting auto calibration mode to False.",
        ),
    ],
)
@pytest.mark.parametrize(
    "result, exception",
    [
        (wlmConst.ResERR_WlmMissing, NoWavemeterAvailable),
        (wlmConst.ResERR_NotAvailable, ResourceNotAvailable),
        (wlmConst.ResERR_CouldNotSet, WavemeterException),
        (-999, WavemeterException),
    ],
)
def test_setter_errors(
    fake_dll: FakeWlmDll,
    setter,
    library_function: str,
    value: bool | int,
    message: str,
    result: int,
    exception: type[WavemeterException],
):
    fake_dll.overrides[library_function] = result

    with pytest.raises(WavemeterException) as exc_info:
        setter(fake_dll, value)

    assert type(exc_info.value) is exception
    assert str(exc_info.value) == f"{message} Result code: {result}"


@pytest.mark.parametrize("result", [0, 1, 5])
def test_setters_accept_non_negative_results(fake_dll: FakeWlmDll, result: int):
    """Only negative result codes are errors."""
    fake_dll.overrides.update(SetSwitcherMode=result, SetSwitcherChannel=result, SetAutoCal=result)

    wlmData.set_switch_mode(fake_dll, True)
    wlmData.set_channel(fake_dll, 1)
    wlmData.set_auto_calibration_mode(fake_dll, True)

    assert fake_dll.SetSwitcherMode.calls == [(1,)]
    assert fake_dll.SetSwitcherChannel.calls == [(2,)]
    assert fake_dll.SetAutoCal.calls == [(1,)]


def test_get_channel_count(fake_dll: FakeWlmDll):
    fake_dll.channel_count = 4

    assert wlmData.get_channel_count(fake_dll) == 4
    assert fake_dll.GetChannelsCount.calls == [(0,)]


def test_get_wavemeter_count(fake_dll: FakeWlmDll):
    fake_dll.wavemeters = {4711: 0, 536: 1}

    assert wlmData.get_wavemeter_count(fake_dll) == 2
    assert fake_dll.GetWLMCount.calls == [(0,)]


def test_get_wavemeter_index(fake_dll: FakeWlmDll):
    fake_dll.wavemeters = {4711: 0, 536: 1}

    assert wlmData.get_wavemeter_index(fake_dll, 4711) == 0
    assert wlmData.get_wavemeter_index(fake_dll, 536) == 1
    assert fake_dll.GetWLMIndex.calls == [(4711,), (536,)]


def test_set_active_wavemeter(fake_dll: FakeWlmDll):
    fake_dll.wavemeters = {4711: 0, 536: 1}

    wlmData.set_active_wavemeter(fake_dll, 536)
    assert fake_dll.active_wavemeter == 536
    wlmData.set_active_wavemeter(fake_dll, 4711)
    assert fake_dll.active_wavemeter == 4711
    assert fake_dll.PresetWLMIndex.calls == [(536,), (4711,)]


@pytest.mark.parametrize(
    "function, library_function, name, message",
    [
        (
            wlmData.get_wavemeter_index,
            "GetWLMIndex",
            "get_wavemeter_index",
            "Error searching a wavemeter with product id %i",
        ),
        (wlmData.set_active_wavemeter, "PresetWLMIndex", "set_active_wavemeter", "Error switching to wavemeter %i"),
    ],
)
@pytest.mark.parametrize(
    "error_code, exception",
    [
        (wlmConst.ErrWlmMissing, NoWavemeterAvailable),
        (wlmConst.ErrNotAvailable, ResourceNotAvailable),
        (wlmConst.ErrNoSignal, WavemeterException),
        (-1000, WavemeterException),
    ],
)
def test_wavemeter_selection_errors(
    fake_dll: FakeWlmDll,
    caplog: pytest.LogCaptureFixture,
    function,
    library_function: str,
    name: str,
    message: str,
    error_code: int,
    exception: type[WavemeterException],
):
    fake_dll.overrides[library_function] = error_code

    with caplog.at_level(logging.ERROR, logger=wlmData.__name__), pytest.raises(WavemeterException) as exc_info:
        function(fake_dll, 1234)

    assert type(exc_info.value) is exception
    assert exc_info.value.args == (message, 1234)
    assert [record.getMessage() for record in caplog.records] == (
        []
        if error_code in wlmConst.wavemeter_exceptions
        else [f"Invalid return type received while calling '{name}': {error_code}"]
    )


def test_unknown_wavemeter(fake_dll: FakeWlmDll):
    """The fake library reports ErrWlmMissing for wavemeters, that are not running."""
    with pytest.raises(NoWavemeterAvailable):
        wlmData.get_wavemeter_index(fake_dll, 1)


@pytest.mark.parametrize(
    "version, expected",
    [
        ([8, 4711, 7, 1234], (WavemeterType.ws8, 4711, (7, 1234))),
        ([7, 536, 6, 1], (WavemeterType.ws7, 536, (6, 1))),
        ([6, 1, 0, 0], (WavemeterType.ws6, 1, (0, 0))),
        ([5, 2, 3, 4], (WavemeterType.lsa, 2, (3, 4))),
    ],
)
def test_get_wavemeter_info(fake_dll: FakeWlmDll, version: list[int], expected: tuple):
    fake_dll.version = version

    assert wlmData.get_wavemeter_info(fake_dll) == expected
    assert fake_dll.GetWLMVersion.calls == [(0,), (1,), (2,), (3,)]


@pytest.mark.parametrize(
    "error_code, exception",
    [
        (wlmConst.ErrNoValue, NoValueError),
        (wlmConst.ErrWlmMissing, NoWavemeterAvailable),
        (wlmConst.ErrNotAvailable, ResourceNotAvailable),
        (wlmConst.ErrNoSignal, WavemeterException),
    ],
)
def test_get_wavemeter_info_errors(
    fake_dll: FakeWlmDll, caplog: pytest.LogCaptureFixture, error_code: int, exception: type[WavemeterException]
):
    fake_dll.version[0] = error_code

    with caplog.at_level(logging.ERROR, logger=wlmData.__name__), pytest.raises(WavemeterException) as exc_info:
        wlmData.get_wavemeter_info(fake_dll)

    assert type(exc_info.value) is exception
    assert str(exc_info.value) == "Error reading wavemeter info."
    # The remaining details are not queried
    assert fake_dll.GetWLMVersion.calls == [(0,)]
    assert [record.getMessage() for record in caplog.records] == (
        []
        if error_code in wlmConst.wavemeter_exceptions
        else [f"Invalid return type received while calling 'get_wavemeter_info': {error_code}"]
    )


def test_get_temperature(fake_dll: FakeWlmDll):
    fake_dll.temperature = 23.25

    temperature = wlmData.get_temperature(fake_dll)

    assert isinstance(temperature, Decimal)
    assert temperature == Decimal("23.25")
    assert fake_dll.GetTemperature.calls == [(0.0,)]


def test_get_calibration_wavelength(fake_dll: FakeWlmDll):
    fake_dll.calibration_wavelengths = {0: 632.75, 1: 633.0}

    assert wlmData.get_calibration_wavelength(fake_dll, pre_calibration=True) == Decimal("632.75")
    assert wlmData.get_calibration_wavelength(fake_dll, pre_calibration=False) == Decimal("633")
    # The library is called with 0 for the value before and 1 for the value after the calibration
    assert fake_dll.GetCalWavelength.calls == [(0, 0.0), (1, 0.0)]


@pytest.mark.parametrize("application_path, expected_path", [(None, 0), ("", 0), ("C:/wlm.exe", "C:/wlm.exe")])
def test_open_window(fake_dll: FakeWlmDll, application_path: str | None, expected_path: str | int):
    fake_dll.wavemeters = {}

    wlmData.open_window(fake_dll, application_path, 4711, -1)

    assert fake_dll.wavemeters == {4711: 0}
    assert fake_dll.ControlWLMEx.calls == [(wlmConst.cCtrlWLMShow | wlmConst.cCtrlWLMWait, expected_path, 4711, -1, 1)]


@pytest.mark.parametrize(
    "flags, names",
    [
        (0, []),
        (wlmConst.ControlFlags.flErrDeviceNotFound.value, ["flErrDeviceNotFound"]),
        (
            (wlmConst.ControlFlags.flErrWrongSN | wlmConst.ControlFlags.flErrUSBError).value,
            ["flErrWrongSN", "flErrUSBError"],
        ),
    ],
)
def test_open_window_errors(fake_dll: FakeWlmDll, flags: int, names: list[str]):
    fake_dll.overrides["ControlWLMEx"] = flags

    with pytest.raises(WavemeterException, match="Error while opening the wavemeter GUI") as exc_info:
        wlmData.open_window(fake_dll, None, 4711, 100)

    assert all(name in str(exc_info.value) for name in names)


def test_open_window_ignores_additional_flags(fake_dll: FakeWlmDll):
    fake_dll.overrides["ControlWLMEx"] = (
        wlmConst.ControlFlags.flServerStarted | wlmConst.ControlFlags.flDeviceDataNewer
    ).value

    wlmData.open_window(fake_dll, None, 4711, -1)

    assert len(fake_dll.ControlWLMEx.calls) == 1
