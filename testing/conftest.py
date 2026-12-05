"""Shared fixtures for the test suite."""

from __future__ import annotations

import asyncio
import concurrent.futures
from types import SimpleNamespace
from typing import Any, Awaitable, TypeVar

import pytest

import wmControl.wavemeter
import wmControl.wlmData as wlmData
from async_event_bus import event_bus
from testing.fake_wlm import FakeWlmDll
from wmControl.wavemeter import Wavemeter

T = TypeVar("T")

# The timeout applied to every step of a test, that waits for something. It is only reached if a test fails.
TIMEOUT = 5.0


async def with_timeout(awaitable: Awaitable[T], timeout: float = TIMEOUT) -> T:
    """Await `awaitable`, but fail instead of blocking forever."""
    return await asyncio.wait_for(awaitable, timeout=timeout)


def event_bus_subscribers(bus: Any = event_bus) -> dict[str, set]:
    """Return the (private) subscriber table of an event bus."""
    return bus._AsyncEventBus__subscribers  # pylint: disable=protected-access


async def wait_for_subscribers(topic: str | int, count: int = 1, bus: Any = event_bus) -> None:
    """Wait until at least `count` subscribers are listening on `topic`."""

    async def poll() -> None:
        while len(event_bus_subscribers(bus).get(str(topic), ())) < count:
            await asyncio.sleep(0.001)

    await with_timeout(poll())


def _reset_global_state() -> None:
    # The wavemeter class and the event bus keep global state. The asyncio.Lock and the janus queues are bound to the
    # event loop of the test, that created them, and must not leak into the next test.
    Wavemeter._lock = None  # pylint: disable=protected-access
    Wavemeter._active_id = None  # pylint: disable=protected-access
    Wavemeter._connected_wavemeters.clear()  # pylint: disable=protected-access
    event_bus_subscribers().clear()
    wlmData.dll = None


@pytest.fixture(autouse=True)
def clean_global_state():
    """Isolate the tests from each other and make sure no test accidentally loads a real library."""
    _reset_global_state()
    yield
    _reset_global_state()


@pytest.fixture(autouse=True)
def shutdown_wavemeter_threads(monkeypatch: pytest.MonkeyPatch):
    """
    Each connected wavemeter starts a worker thread to call the (blocking) library. The threads are only stopped when
    the wavemeter object is garbage collected, so stop them at the end of each test.
    """
    executors: list[concurrent.futures.ThreadPoolExecutor] = []

    def create_executor(*args: Any, **kwargs: Any) -> concurrent.futures.ThreadPoolExecutor:
        executors.append(concurrent.futures.ThreadPoolExecutor(*args, **kwargs))
        return executors[-1]

    # Only replace the name used by the wavemeter module, not the executor used by asyncio
    monkeypatch.setattr(
        wmControl.wavemeter, "concurrent", SimpleNamespace(futures=SimpleNamespace(ThreadPoolExecutor=create_executor))
    )
    yield
    for executor in executors:
        executor.shutdown(wait=True)


@pytest.fixture
def fake_dll() -> FakeWlmDll:
    """Install a fake wavemeter library, that serves a single wavemeter with the product id 4711."""
    dll = FakeWlmDll("fake")
    wlmData.dll = dll
    return dll
