"""Сквозной сценарий HTTP -> событие -> сервис -> PostgreSQL без Kafka.

Роуты теперь только публикуют событие и отвечают ``queued``. В тесте
``routes.send_event`` заменяется функцией, которая сразу применяет событие
через event-методы сервиса. Так проверяется вся цепочка, кроме брокера.
"""

import os
import uuid
from unittest.mock import patch

import psycopg2
import pytest
from fastapi.testclient import TestClient

from exceptions import DbError
from postgres_repository import (
    EVENT_DUPLICATE,
    EVENT_NO_LESSONS,
    EVENT_PROCESSED,
    PostgresRepository,
)

DEFAULT_DSN = "postgresql://appuser:apppassword@localhost:5432/appdb"


@pytest.fixture
def app_client():
    dsn = os.environ.get("DATABASE_URL", DEFAULT_DSN)
    try:
        PostgresRepository(dsn=dsn)
    except DbError as exc:
        pytest.skip(f"PostgreSQL недоступен по DSN {dsn!r}: {exc}")

    from main import app

    return TestClient(app)


def test_full_student_subscription_checkin_flow(app_client, pg_cleanup):
    owner = f"E2E Student {uuid.uuid4().hex[:8]}"
    pg_cleanup(name=owner)
    statuses: list[str] = []

    async def apply_event(topic, key, value, headers=None):
        from routes import service

        action = value["action"]
        data = value["data"]
        if action == "student.created":
            status, _ = service.process_student_created_event(key, data["name"])
        elif action == "student.deleted":
            status, _ = service.process_student_deleted_event(key, data["name"])
        elif action == "subscription.created":
            status, _ = service.process_subscription_created_event(
                key, data["owner"], data["total_visits"]
            )
        elif action == "subscription.deleted":
            status, _ = service.process_subscription_deleted_event(key, data["owner"])
        elif action == "checkin.processed":
            status, _ = service.process_checkin_event(key, data["owner"])
        else:
            raise AssertionError(f"Неизвестное действие: {action}")
        statuses.append(status)
        return status

    with patch("routes.send_event", new=apply_event):
        response = app_client.post("/students", json={"name": owner})
        assert response.status_code == 200
        assert response.json() == {"status": "queued"}
        assert statuses[-1] == EVENT_PROCESSED

        students = app_client.get("/students").json()
        assert any(item["name"] == owner for item in students)

        response = app_client.post(
            "/subscriptions", json={"owner": owner, "total_visits": 3}
        )
        assert response.status_code == 200
        assert statuses[-1] == EVENT_PROCESSED

        for _ in range(3):
            response = app_client.post("/check-in", json={"owner": owner})
            assert response.status_code == 200
            assert statuses[-1] == EVENT_PROCESSED

        response = app_client.post("/check-in", json={"owner": owner})
        assert response.status_code == 200
        assert statuses[-1] == EVENT_NO_LESSONS

    subscriptions = app_client.get("/subscriptions").json()
    target = [item for item in subscriptions if item["owner"] == owner][0]
    assert target["total_visits"] == 0


def test_same_idempotency_key_is_processed_once(app_client, pg_cleanup):
    name = f"Idem Student {uuid.uuid4().hex[:8]}"
    pg_cleanup(name=name)
    event_id = f"idem-{uuid.uuid4().hex}"
    statuses: list[str] = []

    async def apply_event(topic, key, value, headers=None):
        from routes import service

        status, _ = service.process_student_created_event(key, value["data"]["name"])
        statuses.append(status)
        return status

    try:
        with patch("routes.send_event", new=apply_event):
            for _ in range(2):
                response = app_client.post(
                    "/students",
                    json={"name": name},
                    headers={"Idempotency-Key": event_id},
                )
                assert response.status_code == 200
                assert response.json() == {"status": "queued"}

        assert statuses == [EVENT_PROCESSED, EVENT_DUPLICATE]
        students = app_client.get("/students").json()
        assert len([item for item in students if item["name"] == name]) == 1
    finally:
        dsn = os.environ.get("DATABASE_URL", DEFAULT_DSN)
        conn = psycopg2.connect(dsn, connect_timeout=3)
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM processed_events WHERE event_id = %s", (event_id,))
        finally:
            conn.close()
