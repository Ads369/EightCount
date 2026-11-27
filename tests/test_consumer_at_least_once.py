"""Unit-тесты consumer-а: at-least-once + dedup без Kafka и PostgreSQL.

Модуль ``kafka_integration.consumer`` создаёт ``Application`` при импорте,
поэтому ``app.Application`` подменяется до импорта. Сами зависимости
(``service`` и ``repo``) заменяются моками в фикстуре.
"""

import importlib
import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from kafka.structs import TopicPartition

from exceptions import DbError
from postgres_repository import (
    EVENT_DUPLICATE,
    EVENT_PROCESSED,
    EVENT_STUDENT_NOT_FOUND,
)

with patch("app.Application") as app_cls:
    app_instance = MagicMock()
    app_instance.service = MagicMock()
    app_instance.service.repo = MagicMock()
    app_cls.return_value = app_instance
    if "kafka_integration.consumer" in sys.modules:
        consumer = importlib.reload(sys.modules["kafka_integration.consumer"])
    else:
        consumer = importlib.import_module("kafka_integration.consumer")


@pytest.fixture
def event_consumer(monkeypatch):
    service = MagicMock()
    repo = MagicMock()
    monkeypatch.setattr(consumer, "service", service)
    monkeypatch.setattr(consumer, "repo", repo)
    monkeypatch.setattr(consumer, "CONSUMER_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(consumer, "CONSUMER_RETRY_BACKOFF_S", 0)
    monkeypatch.setattr(consumer, "time", SimpleNamespace(sleep=lambda _: None))
    return consumer, service, repo


def make_message(
    event_id: str | None = "evt-1",
    topic: str = "checkin.events",
    action: str = "checkin.processed",
    data: dict | None = None,
    raw_value: str | None = None,
    offset: int = 41,
    partition: int = 0,
    headers: list[tuple[str, bytes]] | None = None,
):
    if data is None:
        data = {"owner": "Ivan"}
    if raw_value is None:
        raw_value = json.dumps({"action": action, "data": data}, ensure_ascii=False)
    if headers is None:
        headers = [("topic", topic.encode("utf-8"))]
    return SimpleNamespace(
        topic=topic,
        partition=partition,
        offset=offset,
        key=event_id.encode("utf-8") if event_id else None,
        value=raw_value.encode("utf-8"),
        headers=headers,
    )


def assert_committed(fake_consumer: MagicMock, offset: int, topic: str, partition: int = 0):
    fake_consumer.commit.assert_called_once()
    offsets = fake_consumer.commit.call_args.args[0]
    tp, metadata = next(iter(offsets.items()))
    assert tp == TopicPartition(topic, partition)
    assert metadata.offset == offset


def test_duplicate_delivery_is_committed_without_second_effect(event_consumer):
    module, service, repo = event_consumer
    service.process_checkin_event.return_value = (EVENT_DUPLICATE, None)
    fake_consumer = MagicMock()

    module.handle_message(fake_consumer, make_message(offset=10))

    service.process_checkin_event.assert_called_once_with("evt-1", "Ivan")
    assert_committed(fake_consumer, 11, "checkin.events")
    fake_consumer.seek.assert_not_called()
    repo.store_dead_letter.assert_not_called()


def test_retryable_error_seeks_and_retries_then_commits(event_consumer):
    module, service, repo = event_consumer
    service.process_checkin_event.side_effect = [
        (EVENT_STUDENT_NOT_FOUND, None),
        (EVENT_PROCESSED, 2),
    ]
    fake_consumer = MagicMock()

    module.handle_message(fake_consumer, make_message(offset=7))

    assert service.process_checkin_event.call_count == 2
    fake_consumer.seek.assert_called_once_with(TopicPartition("checkin.events", 0), 7)
    assert_committed(fake_consumer, 8, "checkin.events")
    repo.store_dead_letter.assert_not_called()


def test_retryable_error_goes_to_dlq_after_max_attempts(event_consumer):
    module, service, repo = event_consumer
    service.process_checkin_event.return_value = (EVENT_STUDENT_NOT_FOUND, None)
    fake_consumer = MagicMock()

    module.handle_message(fake_consumer, make_message(offset=3))

    assert service.process_checkin_event.call_count == 3
    repo.store_dead_letter.assert_called_once()
    assert_committed(fake_consumer, 4, "checkin.events")
    assert fake_consumer.seek.call_count == 2


def test_permanent_validation_error_goes_to_dlq(event_consumer):
    module, service, repo = event_consumer
    service.process_checkin_event.side_effect = ValueError("bad owner")
    fake_consumer = MagicMock()

    module.handle_message(fake_consumer, make_message(offset=5))

    service.process_checkin_event.assert_called_once()
    repo.store_dead_letter.assert_called_once()
    assert_committed(fake_consumer, 6, "checkin.events")
    fake_consumer.seek.assert_not_called()


def test_invalid_json_goes_to_dlq(event_consumer):
    module, service, repo = event_consumer
    fake_consumer = MagicMock()

    module.handle_message(fake_consumer, make_message(raw_value="not-json", offset=1))

    service.process_checkin_event.assert_not_called()
    repo.store_dead_letter.assert_called_once()
    assert_committed(fake_consumer, 2, "checkin.events")


def test_message_without_key_goes_to_dlq(event_consumer):
    module, service, repo = event_consumer
    fake_consumer = MagicMock()

    module.handle_message(fake_consumer, make_message(event_id=None, offset=9))

    service.process_checkin_event.assert_not_called()
    repo.store_dead_letter.assert_called_once()
    assert_committed(fake_consumer, 10, "checkin.events")


def test_db_error_is_retried_before_success(event_consumer):
    module, service, repo = event_consumer
    service.process_checkin_event.side_effect = [
        DbError("db down"),
        (EVENT_PROCESSED, 4),
    ]
    fake_consumer = MagicMock()

    module.handle_message(fake_consumer, make_message(offset=2))

    assert service.process_checkin_event.call_count == 2
    fake_consumer.seek.assert_called_once_with(TopicPartition("checkin.events", 0), 2)
    assert_committed(fake_consumer, 3, "checkin.events")
    repo.store_dead_letter.assert_not_called()


def test_unexpected_error_is_retried_before_success(event_consumer):
    module, service, repo = event_consumer
    service.process_checkin_event.side_effect = [
        RuntimeError("boom"),
        (EVENT_PROCESSED, 4),
    ]
    fake_consumer = MagicMock()

    module.handle_message(fake_consumer, make_message(offset=2))

    assert service.process_checkin_event.call_count == 2
    fake_consumer.seek.assert_called_once_with(TopicPartition("checkin.events", 0), 2)
    assert_committed(fake_consumer, 3, "checkin.events")
    repo.store_dead_letter.assert_not_called()


def test_commit_failure_reprocesses_and_dedup_prevents_double_effect(event_consumer):
    module, service, repo = event_consumer
    service.process_checkin_event.side_effect = [
        (EVENT_PROCESSED, 4),
        (EVENT_DUPLICATE, None),
    ]
    fake_consumer = MagicMock()
    fake_consumer.commit.side_effect = [RuntimeError("commit failed"), None]

    module.handle_message(fake_consumer, make_message(offset=10))

    assert service.process_checkin_event.call_count == 2
    assert fake_consumer.commit.call_count == 2
    fake_consumer.seek.assert_called_once_with(TopicPartition("checkin.events", 0), 10)
    repo.store_dead_letter.assert_not_called()


@pytest.mark.parametrize(
    "topic, action, data, method_name, expected_args",
    [
        (
            "student.events",
            "student.created",
            {"name": "Ivan"},
            "process_student_created_event",
            ("evt-1", "Ivan"),
        ),
        (
            "student.events",
            "student.deleted",
            {"name": "Ivan"},
            "process_student_deleted_event",
            ("evt-1", "Ivan"),
        ),
        (
            "subscription.events",
            "subscription.created",
            {"owner": "Ivan", "total_visits": 3},
            "process_subscription_created_event",
            ("evt-1", "Ivan", 3),
        ),
        (
            "subscription.events",
            "subscription.deleted",
            {"owner": "Ivan"},
            "process_subscription_deleted_event",
            ("evt-1", "Ivan"),
        ),
        (
            "checkin.events",
            "checkin.processed",
            {"owner": "Ivan"},
            "process_checkin_event",
            ("evt-1", "Ivan"),
        ),
    ],
)
def test_process_event_routes_by_topic_and_action(
    event_consumer, topic, action, data, method_name, expected_args
):
    module, service, _ = event_consumer
    method = getattr(service, method_name)
    method.return_value = (EVENT_PROCESSED, 1)
    raw_value = json.dumps({"action": action, "data": data}, ensure_ascii=False)

    result = module.process_event(raw_value, "evt-1", topic)

    assert result == "processed: 1"
    method.assert_called_once_with(*expected_args)


def test_process_event_unknown_topic_is_permanent(event_consumer):
    module, _, _ = event_consumer

    with pytest.raises(module.PermanentEventError):
        module.process_event(
            json.dumps({"action": "checkin.processed", "data": {"owner": "Ivan"}}),
            "evt-1",
            "unknown.events",
        )


def test_process_event_unknown_action_is_permanent(event_consumer):
    module, _, _ = event_consumer

    with pytest.raises(module.PermanentEventError):
        module.process_event(
            json.dumps({"action": "checkin.created", "data": {"owner": "Ivan"}}),
            "evt-1",
            "checkin.events",
        )


def test_process_event_non_object_payload_is_permanent(event_consumer):
    module, _, _ = event_consumer

    with pytest.raises(module.PermanentEventError):
        module.process_event("[]", "evt-1", "checkin.events")
