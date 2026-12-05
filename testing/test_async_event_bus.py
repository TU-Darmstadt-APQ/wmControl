"""Tests for the asyncio event bus, that distributes the wavemeter events."""

from __future__ import annotations

import asyncio
import threading
from typing import Any, AsyncGenerator

import pytest

from async_event_bus import AsyncEventBus, EventRegisteredError, TopicNotRegisteredError, event_bus
from testing.conftest import event_bus_subscribers, wait_for_subscribers, with_timeout


@pytest.fixture
def bus() -> AsyncEventBus:
    return AsyncEventBus()


async def collect(bus: AsyncEventBus, topic: str, count: int) -> list[Any]:
    """Subscribe to a topic and return the first `count` events."""
    events = []
    subscription = bus.subscribe(topic)
    try:
        async for event in subscription:
            events.append(event)
            if len(events) == count:
                break
    finally:
        await subscription.aclose()
    return events


def test_module_provides_a_shared_bus():
    assert isinstance(event_bus, AsyncEventBus)


async def test_publish_delivers_events_in_order_to_all_subscribers(bus: AsyncEventBus):
    first = asyncio.create_task(collect(bus, "topic", 3))
    second = asyncio.create_task(collect(bus, "topic", 2))
    other_topic = asyncio.create_task(collect(bus, "other", 1))
    await wait_for_subscribers("topic", count=2, bus=bus)
    await wait_for_subscribers("other", bus=bus)

    for event in ("a", "b", "c"):
        bus.publish("topic", event)
    bus.publish("other", 42)

    assert await with_timeout(first) == ["a", "b", "c"]
    assert await with_timeout(second) == ["a", "b"]
    assert await with_timeout(other_topic) == [42]


async def test_events_published_without_a_subscriber_are_dropped(bus: AsyncEventBus):
    bus.publish("topic", "lost")
    bus.publish_sync("topic", "lost")

    # An event published before the subscription is not delivered later
    subscriber = asyncio.create_task(collect(bus, "topic", 1))
    await wait_for_subscribers("topic", bus=bus)
    bus.publish("topic", "delivered")
    assert await with_timeout(subscriber) == ["delivered"]


async def test_subscribers_are_removed_when_the_generator_is_closed(bus: AsyncEventBus):
    first = bus.subscribe("topic")
    second = bus.subscribe("topic")
    first_event = asyncio.create_task(anext(first))
    second_event = asyncio.create_task(anext(second))
    await wait_for_subscribers("topic", count=2, bus=bus)
    bus.publish("topic", 1)
    assert await with_timeout(first_event) == 1
    assert await with_timeout(second_event) == 1

    await first.aclose()
    # The topic is kept as long as there is another subscriber
    assert len(event_bus_subscribers(bus)["topic"]) == 1
    bus.publish("topic", 2)
    assert await with_timeout(anext(second)) == 2

    await second.aclose()
    assert event_bus_subscribers(bus) == {}


async def test_subscriber_is_removed_when_the_consumer_is_cancelled(bus: AsyncEventBus):
    subscriber = asyncio.create_task(collect(bus, "topic", 1))
    await wait_for_subscribers("topic", bus=bus)

    subscriber.cancel()
    with pytest.raises(asyncio.CancelledError):
        await with_timeout(subscriber)
    assert event_bus_subscribers(bus) == {}


async def test_publish_sync_from_a_foreign_thread(bus: AsyncEventBus):
    """The wavemeter library publishes its events from its own thread."""
    first = asyncio.create_task(collect(bus, "topic", 2))
    second = asyncio.create_task(collect(bus, "topic", 2))
    await wait_for_subscribers("topic", count=2, bus=bus)

    def publisher() -> None:
        bus.publish_sync("topic", "from")
        bus.publish_sync("topic", "thread")

    thread = threading.Thread(target=publisher)
    thread.start()
    try:
        assert await with_timeout(first) == ["from", "thread"]
        assert await with_timeout(second) == ["from", "thread"]
    finally:
        thread.join(timeout=5)
    assert not thread.is_alive()


def consume_sync(bus: AsyncEventBus, topic: str, count: int, results: list[Any]) -> None:
    """Thread target: Read `count` events using the synchronous generator."""
    subscription = bus.subscribe_sync(topic)
    try:
        for event in subscription:
            results.append(event)
            if len(results) == count:
                break
    finally:
        subscription.close()


async def test_subscribe_sync_receives_events_in_a_thread(bus: AsyncEventBus):
    first_results: list[Any] = []
    second_results: list[Any] = []
    first = threading.Thread(target=consume_sync, args=(bus, "topic", 2, first_results))
    second = threading.Thread(target=consume_sync, args=(bus, "topic", 1, second_results))
    first.start()
    second.start()
    try:
        await wait_for_subscribers("topic", count=2, bus=bus)
        # Publish from the event loop and from a thread
        bus.publish("topic", "async")
        await with_timeout(asyncio.to_thread(second.join, 5))
        # The second subscriber is gone, but the topic is still served
        assert len(event_bus_subscribers(bus)["topic"]) == 1
        bus.publish_sync("topic", "sync")
        await with_timeout(asyncio.to_thread(first.join, 5))
    finally:
        # Unblock the threads if the test failed
        for _ in range(2):
            bus.publish_sync("topic", None)
        first.join(timeout=5)
        second.join(timeout=5)

    assert first_results == ["async", "sync"]
    assert second_results == ["async"]
    assert event_bus_subscribers(bus) == {}


async def test_call_registered_coroutine(bus: AsyncEventBus):
    async def add(a: int, b: int = 0) -> int:
        return a + b

    bus.register("add", add)
    assert await bus.call("add", 1, b=2) == 3


async def test_call_registered_async_generator(bus: AsyncEventBus):
    async def count(stop: int) -> AsyncGenerator[int, None]:
        for i in range(stop):
            yield i

    bus.register("count", count)
    generator = await bus.call("count", 3)
    assert [value async for value in generator] == [0, 1, 2]


async def test_register_rejects_duplicates(bus: AsyncEventBus):
    async def function(result: str) -> str:
        return result

    bus.register("function", function)
    with pytest.raises(EventRegisteredError, match="function is already registered"):
        bus.register("function", print)
    # The original registration is still valid
    assert await bus.call("function", "original") == "original"


async def test_call_unregistered_function(bus: AsyncEventBus):
    with pytest.raises(TopicNotRegisteredError, match="Function unknown is not registered"):
        await bus.call("unknown")
    assert await bus.call("unknown", 1, ignore_unregistered=True, key="value") is None


async def test_unregister(bus: AsyncEventBus):
    async def function() -> int:
        return 1

    bus.register("function", function)
    bus.unregister("function")
    with pytest.raises(TopicNotRegisteredError):
        await bus.call("function")
    # Unregistering an unknown function is not an error and the name can be reused
    bus.unregister("function")
    bus.register("function", function)
    assert await bus.call("function") == 1


async def test_key_error_of_the_called_function_is_not_swallowed(bus: AsyncEventBus):
    async def broken() -> None:
        raise KeyError("raised by the function")

    def broken_on_call() -> None:
        raise KeyError("raised when called")

    bus.register("broken", broken)
    bus.register("broken_on_call", broken_on_call)
    with pytest.raises(KeyError, match="raised by the function"):
        await bus.call("broken", ignore_unregistered=True)
    with pytest.raises(KeyError, match="raised when called"):
        await bus.call("broken_on_call", ignore_unregistered=True)
