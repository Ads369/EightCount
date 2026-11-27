"""Unit-тесты at-least-once отправки: retry, старт с задержкой и отказ."""

import asyncio
from unittest.mock import AsyncMock

import pytest

import kafka_integration.producer as producer


class FakeProducer:
    def __init__(self, failures: int):
        self.failures = failures
        self.sent: list[dict] = []

    async def send_and_wait(self, topic, key, value, headers):
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("broker unavailable")
        self.sent.append(
            {"topic": topic, "key": key, "value": value, "headers": headers}
        )


class FakeStartupProducer:
    def __init__(self, failures: int):
        self.failures = failures
        self.start_calls = 0
        self.stop_calls = 0

    async def start(self):
        self.start_calls += 1
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("kafka down")

    async def stop(self):
        self.stop_calls += 1


@pytest.fixture(autouse=True)
def reset_producer_state(monkeypatch):
    monkeypatch.setattr(producer, "_producer", None)
    monkeypatch.setattr(producer, "_start_lock", asyncio.Lock())
    monkeypatch.setattr(producer, "PRODUCER_STARTUP_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(producer, "PRODUCER_STARTUP_BACKOFF_S", 0)


def test_send_event_retries_and_succeeds(monkeypatch):
    fake = FakeProducer(failures=2)
    monkeypatch.setattr(producer, "_producer", fake)
    monkeypatch.setattr(producer, "PRODUCER_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(producer, "PRODUCER_RETRY_BACKOFF_S", 0)

    asyncio.run(
        producer.send_event(
            "checkin.events",
            "evt-1",
            {"action": "checkin.processed", "data": {"owner": "Ivan"}},
        )
    )

    assert fake.failures == 0
    assert len(fake.sent) == 1
    assert fake.sent[0]["topic"] == "checkin.events"
    assert fake.sent[0]["key"] == b"evt-1"
    assert fake.sent[0]["value"] == {
        "action": "checkin.processed",
        "data": {"owner": "Ivan"},
    }


def test_send_event_raises_after_max_attempts(monkeypatch):
    fake = FakeProducer(failures=10)
    monkeypatch.setattr(producer, "_producer", fake)
    monkeypatch.setattr(producer, "PRODUCER_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(producer, "PRODUCER_RETRY_BACKOFF_S", 0)

    with pytest.raises(RuntimeError, match="broker unavailable"):
        asyncio.run(
            producer.send_event(
                "checkin.events",
                "evt-1",
                {"action": "checkin.processed", "data": {"owner": "Ivan"}},
            )
        )

    assert fake.failures == 8
    assert fake.sent == []


def test_send_event_requires_started_producer(monkeypatch):
    monkeypatch.setattr(producer, "start_producer", AsyncMock(return_value=None))

    with pytest.raises(RuntimeError, match="Producer не запущен"):
        asyncio.run(
            producer.send_event(
                "checkin.events",
                "evt-1",
                {"action": "checkin.processed", "data": {"owner": "Ivan"}},
            )
        )


def test_send_event_lazy_starts_producer(monkeypatch):
    fake = FakeProducer(failures=0)
    start_calls: list[int] = []

    async def fake_start():
        start_calls.append(1)
        monkeypatch.setattr(producer, "_producer", fake)

    monkeypatch.setattr(producer, "start_producer", fake_start)
    monkeypatch.setattr(producer, "PRODUCER_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(producer, "PRODUCER_RETRY_BACKOFF_S", 0)

    asyncio.run(
        producer.send_event(
            "checkin.events",
            "evt-1",
            {"action": "checkin.processed", "data": {"owner": "Ivan"}},
        )
    )

    assert start_calls == [1]
    assert len(fake.sent) == 1


def test_start_producer_retries_then_succeeds(monkeypatch):
    fake = FakeStartupProducer(failures=2)
    monkeypatch.setattr(producer, "_new_producer", lambda: fake)

    asyncio.run(producer.start_producer())

    assert fake.start_calls == 3
    assert fake.stop_calls == 2
    assert producer._producer is fake


def test_start_producer_failure_does_not_raise(monkeypatch):
    fake = FakeStartupProducer(failures=10)
    monkeypatch.setattr(producer, "_new_producer", lambda: fake)

    asyncio.run(producer.start_producer())

    assert fake.start_calls == 3
    assert producer._producer is None
