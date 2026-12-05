"""Tests for the asyncio wavemeter driver using a fake wavemeter library, which calls the callback from a thread."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
import threading
import typing
from decimal import Decimal
from types import ModuleType
from typing import Any

import pytest

import wmControl.wavemeter as wavemeter_module
import wmControl.wlmData as wlmData
from testing.conftest import event_bus_subscribers, wait_for_subscribers, with_timeout
from testing.fake_wlm import DEFAULT_PRODUCT_ID, FakeWlmDll
from wmControl import wlmConst
from wmControl.wavemeter import Wavemeter, callback, wavemeter_callback_pointer
from wmControl.wlmConst import (
    MeasureMode,
    NoWavemeterAvailable,
    ResourceNotAvailable,
    WavemeterException,
    WavemeterType,
)

OTHER_PRODUCT_ID = 536


def create_wavemeter(product_id: int = DEFAULT_PRODUCT_ID, application_path: str | None = None) -> Wavemeter:
    return Wavemeter(product_id, application_path=application_path, dll_path="path/to/library")


def connected() -> set[int]:
    return Wavemeter._connected_wavemeters


def callback_calls(fake_dll: FakeWlmDll) -> list[tuple[Any, ...]]:
    """The calls made to install or remove the callback."""
    return fake_dll.Instantiate.calls


INSTALL_CALLBACK = (wlmConst.cInstNotification, wlmConst.cNotifyInstallCallbackEx, wavemeter_callback_pointer, 0)
REMOVE_CALLBACK = (wlmConst.cInstNotification, wlmConst.cNotifyRemoveCallback, -1, 0)


async def read_events(wavemeter: Wavemeter, count: int) -> list[wlmConst.DataPackage]:
    events = []
    subscription = wavemeter.read_events()
    try:
        async for event in subscription:
            events.append(event)
            if len(events) == count:
                break
    finally:
        await subscription.aclose()
    return events


# Loading the library


def test_library_is_loaded_once(monkeypatch: pytest.MonkeyPatch):
    loaded: list[str] = []

    def load_dll(path: str) -> None:
        loaded.append(path)
        wlmData.dll = FakeWlmDll(path)

    monkeypatch.setattr(wlmData, "LoadDLL", load_dll)

    first = Wavemeter(DEFAULT_PRODUCT_ID, application_path=None, dll_path="path/to/library")
    second = Wavemeter(OTHER_PRODUCT_ID, application_path=None, dll_path="another/path")

    # The library is shared by all wavemeters
    assert loaded == ["path/to/library"]
    assert (first.product_id, second.product_id) == (DEFAULT_PRODUCT_ID, OTHER_PRODUCT_ID)


def test_get_wavemeter_count(fake_dll: FakeWlmDll):
    fake_dll.wavemeters = {DEFAULT_PRODUCT_ID: 0, OTHER_PRODUCT_ID: 1}

    assert Wavemeter.get_wavemeter_count() == 2


def test_typing_extensions_fallback(monkeypatch: pytest.MonkeyPatch):
    """`Self` is imported from typing_extensions if it is not part of the typing module (Python < 3.11)."""
    typing_extensions = ModuleType("typing_extensions")
    typing_extensions.Self = object()
    monkeypatch.setitem(sys.modules, "typing_extensions", typing_extensions)
    monkeypatch.delattr(typing, "Self")

    # Execute the module a second time using another name, so the module used by everyone else is not modified
    spec = importlib.util.spec_from_file_location("wavemeter_without_typing_self", wavemeter_module.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.Self is typing_extensions.Self
    assert module.Wavemeter is not Wavemeter
    assert wavemeter_module.Self is not typing_extensions.Self


# Connecting and disconnecting


async def test_connect_installs_the_callback(fake_dll: FakeWlmDll, caplog: pytest.LogCaptureFixture):
    wavemeter = create_wavemeter()
    assert fake_dll.functions == {}

    with caplog.at_level(logging.INFO, logger=wavemeter_module.__name__):
        await with_timeout(wavemeter.connect())

        assert connected() == {DEFAULT_PRODUCT_ID}
        assert fake_dll.callback is wavemeter_callback_pointer
        assert callback_calls(fake_dll) == [INSTALL_CALLBACK]
        # The wavemeter application is already running. It must not be started.
        assert fake_dll.GetWLMIndex.calls == [(DEFAULT_PRODUCT_ID,)]
        assert "ControlWLMEx" not in fake_dll.functions

        await with_timeout(wavemeter.disconnect())

    assert connected() == set()
    assert fake_dll.callback is None
    assert callback_calls(fake_dll) == [INSTALL_CALLBACK, REMOVE_CALLBACK]
    assert [record.getMessage() for record in caplog.records] == [
        "Connected to wavemeter 4711.",
        "Disconnected from Wavemeter 4711.",
    ]


async def test_context_manager(fake_dll: FakeWlmDll):
    wavemeter = create_wavemeter()

    async with wavemeter as entered:
        assert entered is wavemeter
        assert connected() == {DEFAULT_PRODUCT_ID}
        assert fake_dll.callback is wavemeter_callback_pointer

    assert connected() == set()
    assert fake_dll.callback is None


async def test_context_manager_disconnects_on_error(fake_dll: FakeWlmDll):
    with pytest.raises(RuntimeError, match="error in the body"):
        async with create_wavemeter():
            raise RuntimeError("error in the body")

    assert connected() == set()
    assert fake_dll.callback is None


async def test_reconnect(fake_dll: FakeWlmDll):
    wavemeter = create_wavemeter()

    for _ in range(2):
        async with wavemeter:
            assert await with_timeout(wavemeter.get_channel_count()) == 8

    assert callback_calls(fake_dll) == [INSTALL_CALLBACK, REMOVE_CALLBACK] * 2


async def test_wavemeter_can_only_be_connected_once(fake_dll: FakeWlmDll):
    async with create_wavemeter() as wavemeter:
        with pytest.raises(WavemeterException, match="Wavemeter already connected"):
            await with_timeout(create_wavemeter().connect())
        with pytest.raises(WavemeterException, match="Wavemeter already connected"):
            await with_timeout(wavemeter.connect())

        # The first connection is not affected
        assert connected() == {DEFAULT_PRODUCT_ID}
        assert fake_dll.callback is wavemeter_callback_pointer
        assert callback_calls(fake_dll) == [INSTALL_CALLBACK]


async def test_callback_is_shared_by_all_wavemeters(fake_dll: FakeWlmDll):
    fake_dll.wavemeters = {DEFAULT_PRODUCT_ID: 0, OTHER_PRODUCT_ID: 1}
    first = create_wavemeter(DEFAULT_PRODUCT_ID)
    second = create_wavemeter(OTHER_PRODUCT_ID)

    await with_timeout(first.connect())
    await with_timeout(second.connect())
    assert connected() == {DEFAULT_PRODUCT_ID, OTHER_PRODUCT_ID}
    # The callback is installed by the first wavemeter only
    assert callback_calls(fake_dll) == [INSTALL_CALLBACK]

    await with_timeout(first.disconnect())
    # and it is kept until the last wavemeter is disconnected
    assert connected() == {OTHER_PRODUCT_ID}
    assert fake_dll.callback is wavemeter_callback_pointer

    await with_timeout(second.disconnect())
    assert connected() == set()
    assert callback_calls(fake_dll) == [INSTALL_CALLBACK, REMOVE_CALLBACK]


async def test_disconnect_without_connection(fake_dll: FakeWlmDll, caplog: pytest.LogCaptureFixture):
    wavemeter = create_wavemeter()

    with caplog.at_level(logging.INFO, logger=wavemeter_module.__name__):
        await with_timeout(wavemeter.disconnect())

    assert fake_dll.functions == {}
    assert caplog.records == []


async def test_disconnect_keeps_callback_if_another_wavemeter_connects_meanwhile(fake_dll: FakeWlmDll):
    wavemeter = create_wavemeter()
    await with_timeout(wavemeter.connect())

    # Block the disconnect when it is about to remove the callback
    await Wavemeter._lock.acquire()
    disconnect_task = asyncio.create_task(wavemeter.disconnect())
    await asyncio.sleep(0.01)
    assert not disconnect_task.done()
    # Another wavemeter has connected in the meantime
    connected().add(OTHER_PRODUCT_ID)
    Wavemeter._lock.release()
    await with_timeout(disconnect_task)

    assert connected() == {OTHER_PRODUCT_ID}
    assert fake_dll.callback is wavemeter_callback_pointer
    assert callback_calls(fake_dll) == [INSTALL_CALLBACK]


async def test_disconnect_removes_wavemeter_if_the_library_fails(fake_dll: FakeWlmDll):
    wavemeter = create_wavemeter()
    await with_timeout(wavemeter.connect())

    def fail(*_args: Any) -> None:
        raise OSError("library error")

    fake_dll.overrides["Instantiate"] = fail
    with pytest.raises(OSError, match="library error"):
        await with_timeout(wavemeter.disconnect())

    assert connected() == set()


async def test_connect_fails_if_the_callback_cannot_be_installed(fake_dll: FakeWlmDll):
    def fail(*_args: Any) -> None:
        raise OSError("library error")

    fake_dll.overrides["Instantiate"] = fail
    wavemeter = create_wavemeter()

    with pytest.raises(OSError, match="library error"):
        await with_timeout(wavemeter.connect())
    assert connected() == set()

    # The wavemeter can be connected later on
    del fake_dll.overrides["Instantiate"]
    async with wavemeter:
        assert connected() == {DEFAULT_PRODUCT_ID}
        assert fake_dll.callback is wavemeter_callback_pointer


@pytest.mark.parametrize(
    "error_code, exception", [(wlmConst.ErrNotAvailable, ResourceNotAvailable), (-999, WavemeterException)]
)
async def test_connect_cleans_up_if_the_wavemeter_cannot_be_found(
    fake_dll: FakeWlmDll, error_code: int, exception: type[WavemeterException]
):
    fake_dll.overrides["GetWLMIndex"] = error_code
    wavemeter = create_wavemeter()

    with pytest.raises(WavemeterException) as exc_info:
        await with_timeout(wavemeter.connect())

    assert type(exc_info.value) is exception
    assert connected() == set()
    assert fake_dll.callback is None
    assert callback_calls(fake_dll) == [INSTALL_CALLBACK, REMOVE_CALLBACK]

    # The wavemeter can be connected later on
    del fake_dll.overrides["GetWLMIndex"]
    async with wavemeter:
        assert connected() == {DEFAULT_PRODUCT_ID}


@pytest.mark.parametrize("application_path, library_path", [(None, 0), ("C:/wlm/wlm8.exe", "C:/wlm/wlm8.exe")])
async def test_connect_starts_the_wavemeter_application(
    fake_dll: FakeWlmDll, application_path: str | None, library_path: str | int
):
    """If the wavemeter application is not running, it is started and the driver waits until it is ready."""
    fake_dll.wavemeters = {}
    wavemeter = create_wavemeter(application_path=application_path)

    connect_task = asyncio.create_task(wavemeter.connect())
    await wait_for_subscribers(DEFAULT_PRODUCT_ID)
    assert fake_dll.ControlWLMEx.calls == [
        (wlmConst.cCtrlWLMShow | wlmConst.cCtrlWLMWait, library_path, DEFAULT_PRODUCT_ID, -1, 1)
    ]
    # Other events and the events of other wavemeters do not signal, that the application is ready
    fake_dll.emit(DEFAULT_PRODUCT_ID, MeasureMode.cmiTemperature, 1, 23.5)
    fake_dll.emit(OTHER_PRODUCT_ID, MeasureMode.cmiDLLAttach)
    await asyncio.sleep(0.01)
    assert not connect_task.done()

    fake_dll.emit(DEFAULT_PRODUCT_ID, MeasureMode.cmiDLLAttach)
    await with_timeout(connect_task)

    assert connected() == {DEFAULT_PRODUCT_ID}
    assert fake_dll.GetWLMIndex.calls == [(DEFAULT_PRODUCT_ID,), (DEFAULT_PRODUCT_ID,)]
    assert fake_dll.active_wavemeter == DEFAULT_PRODUCT_ID
    await with_timeout(wavemeter.disconnect())
    assert fake_dll.callback is None


async def test_connect_cleans_up_if_the_application_cannot_be_started(fake_dll: FakeWlmDll):
    fake_dll.wavemeters = {}
    fake_dll.overrides["ControlWLMEx"] = wlmConst.ControlFlags.flErrDeviceNotFound.value

    with pytest.raises(WavemeterException, match="Error while opening the wavemeter GUI.*flErrDeviceNotFound"):
        await with_timeout(create_wavemeter().connect())

    assert connected() == set()
    assert fake_dll.callback is None


async def test_connect_cleans_up_if_the_application_is_not_found_after_it_was_started(fake_dll: FakeWlmDll):
    fake_dll.wavemeters = {}
    # The application has started, but it does not serve the requested wavemeter
    fake_dll.overrides["ControlWLMEx"] = wlmConst.ControlFlags.flServerStarted.value

    connect_task = asyncio.create_task(create_wavemeter().connect())
    await wait_for_subscribers(DEFAULT_PRODUCT_ID)
    fake_dll.emit(DEFAULT_PRODUCT_ID, MeasureMode.cmiDLLAttach)

    with pytest.raises(NoWavemeterAvailable):
        await with_timeout(connect_task)
    assert connected() == set()
    assert fake_dll.callback is None


async def test_connect_checks_the_application_if_the_event_stream_ends(
    fake_dll: FakeWlmDll, monkeypatch: pytest.MonkeyPatch
):
    """
    The event bus never ends a subscription on its own, so this cannot happen with the real event bus. If the stream
    ends without the start event, the driver must not block, but check for the application once more.
    """
    fake_dll.wavemeters = {}
    fake_dll.overrides["ControlWLMEx"] = wlmConst.ControlFlags.flServerStarted.value
    wavemeter = create_wavemeter()

    async def read_two_events():
        yield wlmConst.Temperature(DEFAULT_PRODUCT_ID, 1, 23.5)
        yield wlmConst.Pressure(DEFAULT_PRODUCT_ID, 2, 1000.0)

    monkeypatch.setattr(wavemeter, "read_events", read_two_events)

    with pytest.raises(NoWavemeterAvailable):
        await with_timeout(wavemeter.connect())
    assert fake_dll.GetWLMIndex.calls == [(DEFAULT_PRODUCT_ID,), (DEFAULT_PRODUCT_ID,)]
    assert connected() == set()
    assert fake_dll.callback is None


async def test_connect_cleans_up_if_it_is_cancelled(fake_dll: FakeWlmDll):
    fake_dll.wavemeters = {}

    connect_task = asyncio.create_task(create_wavemeter().connect())
    await wait_for_subscribers(DEFAULT_PRODUCT_ID)
    connect_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await with_timeout(connect_task)
    assert connected() == set()
    assert fake_dll.callback is None
    assert event_bus_subscribers() == {}


# Events


async def test_events_are_published_from_the_library_thread(fake_dll: FakeWlmDll):
    fake_dll.wavemeters = {DEFAULT_PRODUCT_ID: 0, OTHER_PRODUCT_ID: 1}
    async with create_wavemeter(DEFAULT_PRODUCT_ID) as first, create_wavemeter(OTHER_PRODUCT_ID) as second:
        first_events = asyncio.create_task(read_events(first, 3))
        second_events = asyncio.create_task(read_events(second, 1))
        await wait_for_subscribers(DEFAULT_PRODUCT_ID)
        await wait_for_subscribers(OTHER_PRODUCT_ID)

        fake_dll.emit(DEFAULT_PRODUCT_ID, MeasureMode.cmiWavelength2, 1000, 632.5)
        fake_dll.emit(OTHER_PRODUCT_ID, MeasureMode.cmiTemperature, 2000, 23.5)
        fake_dll.emit(DEFAULT_PRODUCT_ID, MeasureMode.cmiSwitcherChannel, 3, 0.0, 4000)
        fake_dll.emit(DEFAULT_PRODUCT_ID, MeasureMode.cmiDLLDetach, 0)

        assert await with_timeout(first_events) == [
            wlmConst.Wavelength2(DEFAULT_PRODUCT_ID, 1000, 632.5),
            wlmConst.SwitcherChannel(DEFAULT_PRODUCT_ID, 3),
            wlmConst.WavemeterServerShutdown(DEFAULT_PRODUCT_ID, 0),
        ]
        # Each wavemeter only receives its own events
        assert await with_timeout(second_events) == [wlmConst.Temperature(OTHER_PRODUCT_ID, 2000, 23.5)]

    assert event_bus_subscribers() == {}


async def test_callback_ignores_unknown_events(fake_dll: FakeWlmDll, caplog: pytest.LogCaptureFixture):
    async with create_wavemeter() as wavemeter:
        events = asyncio.create_task(read_events(wavemeter, 1))
        await wait_for_subscribers(DEFAULT_PRODUCT_ID)

        with caplog.at_level(logging.DEBUG, logger=wavemeter_module.__name__):
            fake_dll.emit(DEFAULT_PRODUCT_ID, 99999, 5, 1.5)
        fake_dll.emit(DEFAULT_PRODUCT_ID, MeasureMode.cmiPower1, 7)

        # Only the known event is delivered
        assert await with_timeout(events) == [wlmConst.Power1(DEFAULT_PRODUCT_ID, 7)]
    assert "Unknown data type received from wavemeter 4711: 99999 | 5 | 1.5." in caplog.messages


async def test_callback_can_be_called_without_subscribers(fake_dll: FakeWlmDll):
    # Events for a wavemeter nobody listens to are dropped
    callback(DEFAULT_PRODUCT_ID, int(MeasureMode.cmiTemperature), 1, 23.5, 0)
    wavemeter_callback_pointer(DEFAULT_PRODUCT_ID, int(MeasureMode.cmiTemperature), 1, 23.5, 0)

    assert event_bus_subscribers() == {}


async def test_callback_publishes_to_the_topic_of_the_wavemeter(fake_dll: FakeWlmDll):
    wavemeter = create_wavemeter()
    events = asyncio.create_task(read_events(wavemeter, 2))
    await wait_for_subscribers(DEFAULT_PRODUCT_ID)

    # Call the python function and the C callback from another thread
    await asyncio.to_thread(callback, DEFAULT_PRODUCT_ID, int(MeasureMode.cmiTemperature), 1, 23.5, 0)
    await asyncio.to_thread(wavemeter_callback_pointer, DEFAULT_PRODUCT_ID, int(MeasureMode.cmiPressure), 2, 10.0, 0)

    assert await with_timeout(events) == [
        wlmConst.Temperature(DEFAULT_PRODUCT_ID, 1, 23.5),
        wlmConst.Pressure(DEFAULT_PRODUCT_ID, 2, 10.0),
    ]


# Queries


async def test_queries(fake_dll: FakeWlmDll):
    fake_dll.switcher_channel = 2
    async with create_wavemeter() as wavemeter:
        assert await with_timeout(wavemeter.get_wavelength(0)) == Decimal("632.5e-9")
        assert await with_timeout(wavemeter.get_wavelength(1)) == Decimal("780.25e-9")
        assert await with_timeout(wavemeter.get_frequency(0)) == Decimal("473.5e12")
        assert await with_timeout(wavemeter.get_frequency(1)) == Decimal("384.25e12")
        assert await with_timeout(wavemeter.get_channel()) == [1]
        assert await with_timeout(wavemeter.get_channel_count()) == 8
        assert await with_timeout(wavemeter.get_wavemeter_info()) == (WavemeterType.ws8, 4711, (7, 1234))
        assert await with_timeout(wavemeter.get_application_index()) == 0
        assert await with_timeout(wavemeter.get_temperature()) == Decimal("23.5")
        assert await with_timeout(wavemeter.get_calibration_wavelength()) == Decimal("633")
        assert await with_timeout(wavemeter.get_calibration_wavelength(pre_calibration=True)) == Decimal("632.75")
        assert await with_timeout(wavemeter.get_switch_mode()) is False


async def test_setters(fake_dll: FakeWlmDll):
    async with create_wavemeter() as wavemeter:
        await with_timeout(wavemeter.set_switch_mode(True))
        assert await with_timeout(wavemeter.get_switch_mode()) is True
        assert fake_dll.switch_mode == 1

        await with_timeout(wavemeter.set_channel(4))
        assert await with_timeout(wavemeter.get_channel()) == [4]
        assert fake_dll.switcher_channel == 5

        await with_timeout(wavemeter.set_auto_calibration(True))
        assert fake_dll.auto_calibration == 1
        await with_timeout(wavemeter.set_auto_calibration(False))
        assert fake_dll.auto_calibration == 0


async def test_open_window(fake_dll: FakeWlmDll):
    async with create_wavemeter() as wavemeter:
        await with_timeout(wavemeter.open_window("C:/wlm/wlm8.exe", OTHER_PRODUCT_ID))

    assert fake_dll.ControlWLMEx.calls == [
        (wlmConst.cCtrlWLMShow | wlmConst.cCtrlWLMWait, "C:/wlm/wlm8.exe", OTHER_PRODUCT_ID, -1, 1)
    ]
    assert fake_dll.wavemeters == {DEFAULT_PRODUCT_ID: 0, OTHER_PRODUCT_ID: 1}


async def test_errors_of_the_library_are_raised(fake_dll: FakeWlmDll):
    async with create_wavemeter() as wavemeter:
        with pytest.raises(wlmConst.NoValueError):
            await with_timeout(wavemeter.get_wavelength(5))
        with pytest.raises(ValueError, match="Invalid channel number: 9"):
            await with_timeout(wavemeter.get_frequency(9))
        fake_dll.overrides["SetSwitcherMode"] = wlmConst.ResERR_WlmMissing
        with pytest.raises(NoWavemeterAvailable):
            await with_timeout(wavemeter.set_switch_mode(True))

        # The wavemeter is still usable
        assert await with_timeout(wavemeter.get_wavelength(0)) == Decimal("632.5e-9")


async def test_library_is_called_from_a_worker_thread(fake_dll: FakeWlmDll):
    """The library calls are blocking and must not be executed by the thread running the event loop."""
    threads: list[int] = []

    def get_temperature(_temperature: float) -> float:
        threads.append(threading.get_ident())
        return 20.0

    fake_dll.overrides["GetTemperature"] = get_temperature
    async with create_wavemeter() as wavemeter:
        assert await with_timeout(wavemeter.get_temperature()) == Decimal("20")
        assert await with_timeout(wavemeter.get_temperature()) == Decimal("20")

    # Each wavemeter uses a single worker thread
    assert len(set(threads)) == 1
    assert threads[0] != threading.get_ident()


async def test_active_wavemeter_is_selected_before_each_call(fake_dll: FakeWlmDll):
    """The library only talks to one wavemeter at a time. The driver must select it before using the library."""
    fake_dll.wavemeters = {DEFAULT_PRODUCT_ID: 0, OTHER_PRODUCT_ID: 1}
    selected: list[int | None] = []

    def get_temperature(_temperature: float) -> float:
        selected.append(fake_dll.active_wavemeter)
        return 20.0

    fake_dll.overrides["GetTemperature"] = get_temperature
    async with create_wavemeter(DEFAULT_PRODUCT_ID) as first, create_wavemeter(OTHER_PRODUCT_ID) as second:
        fake_dll.PresetWLMIndex.calls.clear()
        await with_timeout(
            asyncio.gather(
                first.get_temperature(), second.get_temperature(), second.get_temperature(), first.get_temperature()
            )
        )

    assert selected == [DEFAULT_PRODUCT_ID, OTHER_PRODUCT_ID, OTHER_PRODUCT_ID, DEFAULT_PRODUCT_ID]
    # The wavemeter is only switched if another one is active
    assert fake_dll.PresetWLMIndex.calls == [(DEFAULT_PRODUCT_ID,), (OTHER_PRODUCT_ID,), (DEFAULT_PRODUCT_ID,)]


async def test_set_active_wavemeter(fake_dll: FakeWlmDll):
    fake_dll.wavemeters = {DEFAULT_PRODUCT_ID: 0, OTHER_PRODUCT_ID: 1}
    async with create_wavemeter() as wavemeter:
        await with_timeout(wavemeter.set_active_wavemeter(OTHER_PRODUCT_ID))
        assert fake_dll.active_wavemeter == OTHER_PRODUCT_ID
        assert Wavemeter._active_id == OTHER_PRODUCT_ID

        # The next query switches back to the wavemeter
        assert await with_timeout(wavemeter.get_channel_count()) == 8
        assert fake_dll.active_wavemeter == DEFAULT_PRODUCT_ID

        fake_dll.overrides["PresetWLMIndex"] = wlmConst.ErrWlmMissing
        with pytest.raises(NoWavemeterAvailable):
            await with_timeout(wavemeter.set_active_wavemeter(1))
        # The active wavemeter is not changed, if the library rejects it
        assert Wavemeter._active_id == DEFAULT_PRODUCT_ID


# Shutting down tasks


async def test_cancel_tasks(fake_dll: FakeWlmDll, caplog: pytest.LogCaptureFixture):
    async def finished() -> str:
        return "done"

    async def cleanup_on_cancel() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cleaned_up.append(True)

    cleaned_up: list[bool] = []
    wavemeter = create_wavemeter()
    done_task = asyncio.create_task(finished())
    running_tasks = {asyncio.create_task(asyncio.Event().wait()), asyncio.create_task(cleanup_on_cancel())}
    await asyncio.sleep(0)

    with caplog.at_level(logging.ERROR, logger=wavemeter_module.__name__):
        await with_timeout(wavemeter.cancel_tasks(running_tasks | {done_task}))

    assert all(task.cancelled() for task in running_tasks)
    assert cleaned_up == [True]
    assert done_task.result() == "done"
    assert caplog.records == []


async def test_cancel_tasks_logs_errors(fake_dll: FakeWlmDll, caplog: pytest.LogCaptureFixture):
    async def fail_on_cancel() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            raise RuntimeError("error during shutdown")

    wavemeter = create_wavemeter()
    failing_task = asyncio.create_task(fail_on_cancel())
    running_task = asyncio.create_task(asyncio.Event().wait())
    await asyncio.sleep(0)

    with caplog.at_level(logging.ERROR, logger=wavemeter_module.__name__):
        # The error is logged, but not raised
        await with_timeout(wavemeter.cancel_tasks({failing_task, running_task}))

    assert running_task.cancelled()
    assert isinstance(failing_task.exception(), RuntimeError)
    (record,) = caplog.records
    assert record.getMessage() == "Error during shutdown of the controller."
    assert record.exc_info[1] is failing_task.exception()


async def test_cancel_tasks_without_tasks(fake_dll: FakeWlmDll):
    await with_timeout(create_wavemeter().cancel_tasks(set()))
