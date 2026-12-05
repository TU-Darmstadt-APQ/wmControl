"""
A fake of the HighFinesse wlmData library (wlmData.dll/libwlmData.so) for testing without the vendor library or a
wavemeter. It replaces the object returned by ctypes.CDLL()/ctypes.WinDLL() and emulates a small wavemeter server
including the callback, that is called by the vendor library from a foreign thread.
"""

from __future__ import annotations

import functools
import threading
from typing import Any, Callable

from wmControl import wlmConst

DEFAULT_PRODUCT_ID = 4711


class FakeFunction:
    """A function exported by the library. It records the ctypes prototype set by the bindings and all calls."""

    def __init__(self, name: str, implementation: Callable[..., Any]) -> None:
        self.name = name
        self.calls: list[tuple[Any, ...]] = []
        self.__implementation = implementation

    def __call__(self, *args: Any) -> Any:
        self.calls.append(args)
        return self.__implementation(*args)


class FakeWlmDll:
    """
    The fake library. Every attribute access returns a `FakeFunction` just like a ctypes library does. The results of
    the functions can be changed by either modifying the state of the fake or by adding a return value (or a callable)
    to `overrides`. Functions that are not emulated return 0.
    """

    def __init__(self, path: str | None = None) -> None:
        self.path = path
        self.functions: dict[str, FakeFunction] = {}
        self.overrides: dict[str, Any] = {}
        # The callback installed via Instantiate()
        self.callback: Callable[[int, int, int, float, int], None] | None = None
        # Maps the product id of the running wavemeter applications to their application index
        self.wavemeters: dict[int, int] = {DEFAULT_PRODUCT_ID: 0}
        self.active_wavemeter: int | None = None
        # Results by channel number as used by the library (starting at 1). The units are nm and THz.
        self.wavelengths: dict[int, float] = {1: 632.5, 2: 780.25}
        self.frequencies: dict[int, float] = {1: 473.5, 2: 384.25}
        self.switch_mode = 0
        self.switcher_channel = 1
        self.channel_count = 8
        self.temperature = 23.5
        # The calibration wavelength before (0) and after (1) the calibration
        self.calibration_wavelengths = {0: 632.75, 1: 633.0}
        self.auto_calibration = 0
        # (type, serial, software revision, compilation number)
        self.version = [8, DEFAULT_PRODUCT_ID, 7, 1234]

    def __getattr__(self, name: str) -> FakeFunction:
        if name.startswith("_"):
            raise AttributeError(name)
        function = FakeFunction(name, functools.partial(self.__dispatch, name))
        self.functions[name] = function
        setattr(self, name, function)  # Return the same function object on the next access
        return function

    def __dispatch(self, name: str, *args: Any) -> Any:
        if name in self.overrides:
            override = self.overrides[name]
            return override(*args) if callable(override) else override
        implementation = getattr(self, f"_{name}", None)
        return 0 if implementation is None else implementation(*args)

    def emit(self, product_id: int, mode: int, int_val: int = 0, double_val: float = 0.0, result: int = 0) -> None:
        """Call the installed callback from another thread, as it is done by the vendor library."""
        callback = self.callback
        assert callback is not None, "There is no callback installed"
        thread = threading.Thread(target=callback, args=(product_id, int(mode), int_val, double_val, result))
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive(), "The callback did not return"

    # The emulated library functions
    def _Instantiate(self, rfc: int, mode: int, p1: Any, _p2: int) -> int:
        if rfc == wlmConst.cInstNotification:
            if mode == wlmConst.cNotifyInstallCallbackEx:
                self.callback = p1
            elif mode == wlmConst.cNotifyRemoveCallback:
                self.callback = None
        return 1

    def _GetWLMIndex(self, version: int) -> int:
        return self.wavemeters.get(version, wlmConst.ErrWlmMissing)

    def _PresetWLMIndex(self, version: int) -> int:
        # The driver selects the wavemeter before it starts its application, so (unlike GetWLMIndex) selecting a
        # wavemeter, that is not running, is not treated as an error by the fake.
        self.active_wavemeter = version
        return self.wavemeters.get(version, 0)

    def _GetWLMCount(self, _v: int) -> int:
        return len(self.wavemeters)

    def _GetWLMVersion(self, index: int) -> int:
        return self.version[index]

    def _GetWavelengthNum(self, channel: int, _wavelength: float) -> float:
        return self.wavelengths.get(channel, wlmConst.ErrNoValue)

    def _GetFrequencyNum(self, channel: int, _frequency: float) -> float:
        return self.frequencies.get(channel, wlmConst.ErrNoValue)

    def _GetSwitcherMode(self, _mode: int) -> int:
        return self.switch_mode

    def _SetSwitcherMode(self, mode: int) -> int:
        self.switch_mode = mode
        return wlmConst.ResERR_NoErr

    def _GetSwitcherChannel(self, _channel: int) -> int:
        return self.switcher_channel

    def _SetSwitcherChannel(self, channel: int) -> int:
        self.switcher_channel = channel
        return wlmConst.ResERR_NoErr

    def _GetChannelsCount(self, _count: int) -> int:
        return self.channel_count

    def _GetTemperature(self, _temperature: float) -> float:
        return self.temperature

    def _GetCalWavelength(self, before_after: int, _wavelength: float) -> float:
        return self.calibration_wavelengths[before_after]

    def _SetAutoCal(self, mode: int) -> int:
        self.auto_calibration = mode
        return wlmConst.ResERR_NoErr

    def _ControlWLMEx(self, _action: int, _app: Any, version: int, _delay: int, _res: int) -> int:
        # Start the wavemeter application
        self.wavemeters.setdefault(version, len(self.wavemeters))
        return wlmConst.ControlFlags.flServerStarted.value
