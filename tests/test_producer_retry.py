"""Unit-тесты at-least-once отправки: retry и явная ошибка после лимита."""

import asyncio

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
    monkeypatch.setattr(producer, "_producer", None)

    with pytest.raises(RuntimeError, match="Producer не запущен"):
        asyncio.run(
            producer.send_event(
                "checkin.events",
                "evt-1",
                {"action": "checkin.processed", "data": {"owner": "Ivan"}},
            )
        )
