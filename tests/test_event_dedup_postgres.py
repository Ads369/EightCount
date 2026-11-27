"""Интеграционные тесты at-least-once + атомарного dedup на реальной PostgreSQL.

Главная проверка: повторная доставка одного и того же ``event_id`` не должна
применять побочный эффект второй раз. Дополнительно проверяем, что при
retryable-ошибке (например, ``student_not_found``) claim откатывается и событие
можно обработать позже, когда ученик появится.

Запуск::

    DATABASE_URL=postgresql://appuser:apppassword@localhost:5432/appdb \
        pytest tests/test_event_dedup_postgres.py -v
"""

import os
import threading
import uuid

import psycopg2
import pytest

from exceptions import DbError
from postgres_repository import (
    EVENT_ALREADY_EXISTS,
    EVENT_DUPLICATE,
    EVENT_NO_LESSONS,
    EVENT_NOT_FOUND,
    EVENT_PROCESSED,
    EVENT_STUDENT_NOT_FOUND,
    EVENT_SUBSCRIPTION_NOT_FOUND,
    PostgresRepository,
)

DEFAULT_DSN = "postgresql://appuser:apppassword@localhost:5432/appdb"


@pytest.fixture(scope="module")
def dsn() -> str:
    return os.environ.get("DATABASE_URL", DEFAULT_DSN)


@pytest.fixture(scope="module")
def repo(dsn: str) -> PostgresRepository:
    try:
        return PostgresRepository(dsn=dsn)
    except DbError as exc:
        pytest.skip(f"PostgreSQL недоступен по DSN {dsn!r}: {exc}")


@pytest.fixture
def event_cleanup(dsn: str):
    event_ids: list[str] = []

    def register(event_id: str) -> None:
        event_ids.append(event_id)

    yield register

    if not event_ids:
        return

    conn = psycopg2.connect(dsn, connect_timeout=3)
    try:
        with conn:
            with conn.cursor() as cur:
                for event_id in event_ids:
                    cur.execute(
                        "DELETE FROM processed_events WHERE event_id = %s",
                        (event_id,),
                    )
                    cur.execute(
                        "DELETE FROM dead_letter_events WHERE event_id = %s",
                        (event_id,),
                    )
    finally:
        conn.close()


def unique_name(prefix: str = "event-student") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def new_event_id(prefix: str = "event") -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def make_student_with_visits(
    repo: PostgresRepository, pg_cleanup, visits: int = 3
) -> tuple[str, int]:
    name = unique_name()
    student_id = repo.insert_student(name)
    pg_cleanup(student_id=student_id, name=name)
    repo.add_visits_to_subscription(student_id, visits)
    return name, student_id


def run_concurrently(worker, attempts: int, timeout: float = 30.0):
    barrier = threading.Barrier(attempts)
    results: list = []
    errors: list = []

    def target(index: int) -> None:
        try:
            barrier.wait(timeout=timeout)
            results.append(worker(index))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=target, args=(index,), name=f"worker-{index}")
        for index in range(attempts)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=timeout)

    alive = [thread.name for thread in threads if thread.is_alive()]
    assert not alive, f"Потоки зависли и не завершились: {alive}"
    return results, errors


def processed_event_exists(dsn: str, event_id: str) -> bool:
    conn = psycopg2.connect(dsn, connect_timeout=3)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM processed_events WHERE event_id = %s",
                (event_id,),
            )
            return cur.fetchone() is not None
    finally:
        conn.close()


def test_student_created_is_applied_once(
    repo: PostgresRepository, pg_cleanup, event_cleanup
) -> None:
    name = unique_name()
    pg_cleanup(name=name)
    event_id = new_event_id()
    event_cleanup(event_id)

    status, student_id = repo.apply_student_created_event(event_id, name)
    assert status == EVENT_PROCESSED
    assert student_id is not None

    status, value = repo.apply_student_created_event(event_id, name)
    assert (status, value) == (EVENT_DUPLICATE, None)

    matches = [item for item in repo.get_all_students() if item.name == name]
    assert len(matches) == 1
    assert matches[0].id == student_id


def test_existing_student_event_is_claimed_and_not_reapplied(
    repo: PostgresRepository, pg_cleanup, event_cleanup
) -> None:
    name = unique_name()
    pg_cleanup(name=name)
    existing_id = repo.insert_student(name)
    event_id = new_event_id()
    event_cleanup(event_id)

    status, value = repo.apply_student_created_event(event_id, name)
    assert (status, value) == (EVENT_ALREADY_EXISTS, None)

    status, value = repo.apply_student_created_event(event_id, name)
    assert (status, value) == (EVENT_DUPLICATE, None)

    found = repo.get_student_by_name(name)
    assert found is not None
    assert found.id == existing_id


def test_checkin_event_spends_exactly_once(
    repo: PostgresRepository, pg_cleanup, event_cleanup
) -> None:
    name, _ = make_student_with_visits(repo, pg_cleanup, visits=3)
    event_id = new_event_id()
    event_cleanup(event_id)

    status, remaining = repo.apply_checkin_event(event_id, name)
    assert (status, remaining) == (EVENT_PROCESSED, 2)

    status, value = repo.apply_checkin_event(event_id, name)
    assert (status, value) == (EVENT_DUPLICATE, None)

    subscription = repo.get_subscription_by_student_name(name)
    assert subscription is not None
    assert subscription.total_visits == 2


def test_checkin_without_lessons_is_terminal(
    repo: PostgresRepository, pg_cleanup, event_cleanup
) -> None:
    name = unique_name()
    pg_cleanup(name=name)
    student_id = repo.insert_student(name)
    repo.add_visits_to_subscription(student_id, 0)
    event_id = new_event_id()
    event_cleanup(event_id)

    status, value = repo.apply_checkin_event(event_id, name)
    assert (status, value) == (EVENT_NO_LESSONS, None)

    repo.add_visits_to_subscription(student_id, 1)
    status, value = repo.apply_checkin_event(event_id, name)
    assert (status, value) == (EVENT_DUPLICATE, None)

    subscription = repo.get_subscription_by_student_name(name)
    assert subscription is not None
    assert subscription.total_visits == 1


def test_checkin_unknown_student_rolls_back_claim_and_can_be_retried(
    repo: PostgresRepository, pg_cleanup, event_cleanup, dsn
) -> None:
    name = unique_name()
    pg_cleanup(name=name)
    event_id = new_event_id()
    event_cleanup(event_id)

    status, value = repo.apply_checkin_event(event_id, name)
    assert (status, value) == (EVENT_STUDENT_NOT_FOUND, None)
    assert processed_event_exists(dsn, event_id) is False

    student_id = repo.insert_student(name)
    repo.add_visits_to_subscription(student_id, 1)

    status, remaining = repo.apply_checkin_event(event_id, name)
    assert (status, remaining) == (EVENT_PROCESSED, 0)

    subscription = repo.get_subscription_by_student_name(name)
    assert subscription is not None
    assert subscription.total_visits == 0


def test_checkin_unknown_subscription_rolls_back_claim_and_can_be_retried(
    repo: PostgresRepository, pg_cleanup, event_cleanup, dsn
) -> None:
    name = unique_name()
    pg_cleanup(name=name)
    student_id = repo.insert_student(name)
    event_id = new_event_id()
    event_cleanup(event_id)

    status, value = repo.apply_checkin_event(event_id, name)
    assert (status, value) == (EVENT_SUBSCRIPTION_NOT_FOUND, None)
    assert processed_event_exists(dsn, event_id) is False

    repo.add_visits_to_subscription(student_id, 2)

    status, remaining = repo.apply_checkin_event(event_id, name)
    assert (status, remaining) == (EVENT_PROCESSED, 1)


def test_subscription_created_is_applied_once(
    repo: PostgresRepository, pg_cleanup, event_cleanup
) -> None:
    name = unique_name()
    pg_cleanup(name=name)
    repo.insert_student(name)
    event_id = new_event_id()
    event_cleanup(event_id)

    status, sub_id = repo.apply_subscription_created_event(event_id, name, 3)
    assert status == EVENT_PROCESSED
    assert sub_id is not None

    status, value = repo.apply_subscription_created_event(event_id, name, 3)
    assert (status, value) == (EVENT_DUPLICATE, None)

    subscription = repo.get_subscription_by_student_name(name)
    assert subscription is not None
    assert subscription.total_visits == 3


def test_subscription_created_unknown_student_rolls_back_claim(
    repo: PostgresRepository, pg_cleanup, event_cleanup, dsn
) -> None:
    name = unique_name()
    pg_cleanup(name=name)
    event_id = new_event_id()
    event_cleanup(event_id)

    status, value = repo.apply_subscription_created_event(event_id, name, 4)
    assert (status, value) == (EVENT_STUDENT_NOT_FOUND, None)
    assert processed_event_exists(dsn, event_id) is False

    repo.insert_student(name)
    status, sub_id = repo.apply_subscription_created_event(event_id, name, 4)
    assert status == EVENT_PROCESSED
    assert sub_id is not None

    subscription = repo.get_subscription_by_student_name(name)
    assert subscription is not None
    assert subscription.total_visits == 4


def test_subscription_deleted_is_applied_once(
    repo: PostgresRepository, pg_cleanup, event_cleanup
) -> None:
    name, _ = make_student_with_visits(repo, pg_cleanup, visits=2)
    event_id = new_event_id()
    event_cleanup(event_id)

    status, value = repo.apply_subscription_deleted_event(event_id, name)
    assert (status, value) == (EVENT_PROCESSED, None)

    status, value = repo.apply_subscription_deleted_event(event_id, name)
    assert (status, value) == (EVENT_DUPLICATE, None)

    assert repo.get_subscription_by_student_name(name) is None

    missing_event_id = new_event_id()
    event_cleanup(missing_event_id)
    status, value = repo.apply_subscription_deleted_event(missing_event_id, name)
    assert (status, value) == (EVENT_NOT_FOUND, None)


def test_concurrent_duplicate_checkin_spends_once(
    repo: PostgresRepository, pg_cleanup, event_cleanup
) -> None:
    name, _ = make_student_with_visits(repo, pg_cleanup, visits=5)
    event_id = new_event_id()
    event_cleanup(event_id)

    results, errors = run_concurrently(
        lambda _: repo.apply_checkin_event(event_id, name), attempts=12
    )

    assert errors == [], f"Ошибки конкурентной обработки: {errors!r}"
    statuses = [status for status, _ in results]
    assert statuses.count(EVENT_PROCESSED) == 1
    assert statuses.count(EVENT_DUPLICATE) == 11

    subscription = repo.get_subscription_by_student_name(name)
    assert subscription is not None
    assert subscription.total_visits == 4


def test_concurrent_duplicate_subscription_created_adds_visits_once(
    repo: PostgresRepository, pg_cleanup, event_cleanup
) -> None:
    name = unique_name()
    pg_cleanup(name=name)
    repo.insert_student(name)
    event_id = new_event_id()
    event_cleanup(event_id)

    results, errors = run_concurrently(
        lambda _: repo.apply_subscription_created_event(event_id, name, 5),
        attempts=8,
    )

    assert errors == [], f"Ошибки конкурентной обработки: {errors!r}"
    statuses = [status for status, _ in results]
    assert statuses.count(EVENT_PROCESSED) == 1
    assert statuses.count(EVENT_DUPLICATE) == 7

    subscription = repo.get_subscription_by_student_name(name)
    assert subscription is not None
    assert subscription.total_visits == 5


def test_dead_letter_upsert_keeps_one_row(
    repo: PostgresRepository, event_cleanup
) -> None:
    event_id = new_event_id("dlq")
    event_cleanup(event_id)

    repo.store_dead_letter(event_id, "checkin.events", '{"step": 1}', "first")
    repo.store_dead_letter(event_id, "checkin.events", '{"step": 2}', "second")

    records = [row for row in repo.get_dead_letters(limit=1000) if row["event_id"] == event_id]
    assert len(records) == 1
    assert records[0]["topic"] == "checkin.events"
    assert records[0]["payload"] == '{"step": 2}'
    assert records[0]["error"] == "second"


def test_cleanup_processed_events_removes_only_expired(
    repo: PostgresRepository, pg_cleanup, event_cleanup, dsn
) -> None:
    old_name = unique_name()
    new_name = unique_name()
    pg_cleanup(name=old_name)
    pg_cleanup(name=new_name)
    old_event_id = new_event_id("old")
    new_event_id_ = new_event_id("new")
    event_cleanup(old_event_id)
    event_cleanup(new_event_id_)

    assert repo.apply_student_created_event(old_event_id, old_name)[0] == EVENT_PROCESSED
    assert repo.apply_student_created_event(new_event_id_, new_name)[0] == EVENT_PROCESSED

    conn = psycopg2.connect(dsn, connect_timeout=3)
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE processed_events "
                    "SET processed_at = NOW() - INTERVAL '10 days' "
                    "WHERE event_id = %s",
                    (old_event_id,),
                )
    finally:
        conn.close()

    repo.cleanup_processed_events(ttl_days=7)

    assert processed_event_exists(dsn, old_event_id) is False
    assert processed_event_exists(dsn, new_event_id_) is True
