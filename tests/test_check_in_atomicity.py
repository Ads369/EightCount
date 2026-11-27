import concurrent.futures
import os
import uuid

import pytest

from exceptions import DbError, NoLessionsLeftError
from postgres_repository import PostgresRepository
from service import SubscriptionService

DEFAULT_DSN = "postgresql://appuser:apppassword@localhost:5432/appdb"


def test_check_in_spends_exactly_once_under_concurrency(pg_cleanup, monkeypatch):
    """При балансе 1 из N одновременных списаний проходит ровно одно."""
    dsn = os.environ.get("DATABASE_URL", DEFAULT_DSN)
    try:
        repo = PostgresRepository(dsn=dsn)
    except DbError as exc:
        pytest.skip(f"PostgreSQL недоступен по DSN {dsn!r}: {exc}")

    monkeypatch.setenv("CHECK_IN_DELAY", "0.05")
    service = SubscriptionService(repo)

    name = f"Алексей {uuid.uuid4().hex[:8]}"
    pg_cleanup(name=name)
    service.add_student(name)
    service.add_subscription(name, 1)

    successes: list = []
    no_lessons: list = []
    unexpected: list = []

    def attempt():
        try:
            service.check_in(name)
            successes.append(1)
        except NoLessionsLeftError:
            no_lessons.append(1)
        except Exception as exc:  # noqa: BLE001
            unexpected.append(repr(exc))

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: attempt(), range(8)))

    assert len(successes) == 1, f"успешных списаний должно быть 1, а не {len(successes)}"
    assert len(no_lessons) == 7, f"отказов должно быть 7, а не {len(no_lessons)}"
    assert unexpected == [], f"неожиданные ошибки: {unexpected}"

    subscription = repo.get_subscription_by_student_name(name)
    assert subscription is not None
    assert subscription.total_visits == 0
