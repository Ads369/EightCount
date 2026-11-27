from unittest.mock import AsyncMock, patch

import psycopg2
import pytest
from fastapi.testclient import TestClient

from exceptions import DbError
from main import app

client = TestClient(app)


@pytest.mark.parametrize(
    "method, path, payload, topic, action, data",
    [
        (
            "post",
            "/students",
            {"name": "Ivan"},
            "student.events",
            "student.created",
            {"name": "Ivan"},
        ),
        (
            "post",
            "/subscriptions",
            {"owner": "Ivan", "total_visits": 3},
            "subscription.events",
            "subscription.created",
            {"owner": "Ivan", "total_visits": 3},
        ),
        (
            "post",
            "/check-in",
            {"owner": "Ivan"},
            "checkin.events",
            "checkin.processed",
            {"owner": "Ivan"},
        ),
        (
            "delete",
            "/students/Ivan",
            None,
            "student.events",
            "student.deleted",
            {"name": "Ivan"},
        ),
        (
            "delete",
            "/subscription/Ivan",
            None,
            "subscription.events",
            "subscription.deleted",
            {"owner": "Ivan"},
        ),
    ],
)
def test_mutating_routes_publish_event(method, path, payload, topic, action, data):
    with patch("routes.send_event", new_callable=AsyncMock) as send_event:
        if payload is None:
            response = getattr(client, method)(path)
        else:
            response = getattr(client, method)(path, json=payload)

    assert response.status_code == 200
    assert response.json() == {"status": "queued"}
    send_event.assert_awaited_once()

    args, kwargs = send_event.call_args
    assert args[0] == topic
    assert kwargs["value"] == {"action": action, "data": data}
    assert kwargs["headers"] == [("topic", topic.encode("utf-8"))]
    assert isinstance(kwargs["key"], str)
    assert kwargs["key"]


@pytest.mark.parametrize(
    "method, path, payload",
    [
        ("post", "/students", {"name": "Ivan"}),
        ("post", "/subscriptions", {"owner": "Ivan", "total_visits": 3}),
        ("post", "/check-in", {"owner": "Ivan"}),
        ("delete", "/students/Ivan", None),
        ("delete", "/subscription/Ivan", None),
    ],
)
def test_mutating_routes_return_502_when_kafka_unavailable(method, path, payload):
    with patch("routes.send_event", new_callable=AsyncMock) as send_event:
        send_event.side_effect = RuntimeError("kafka down")
        if payload is None:
            response = getattr(client, method)(path)
        else:
            response = getattr(client, method)(path, json=payload)

    assert response.status_code == 502
    assert "Kafka" in response.json()["detail"]


def test_show_students_db_error_returns_500():
    with patch("routes.service.get_all_students", side_effect=DbError("db down")):
        response = client.get("/students")

    assert response.status_code == 500


def test_show_students_operational_error_returns_503():
    with patch(
        "routes.service.get_all_students",
        side_effect=psycopg2.OperationalError("db down"),
    ):
        response = client.get("/students")

    assert response.status_code == 503


def test_show_subscriptions_db_error_returns_500():
    with patch(
        "routes.service.get_all_subscription",
        side_effect=DbError("db down"),
    ):
        response = client.get("/subscriptions")

    assert response.status_code == 500
