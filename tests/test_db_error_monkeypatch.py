import psycopg2

from postgres_repository import PostgresRepository
from exceptions import DbError


def _boom_connect(*args, **kwargs):
    """Подмена psycopg2.connect, которая всегда выбрасывает OperationalError."""
    raise psycopg2.OperationalError("БД временно недоступна")


def test_repo_get_connection_raises_db_error(monkeypatch):
    """Если psycopg2.connect падает — _get_connection бросает DbError."""
    monkeypatch.setattr("psycopg2.connect", _boom_connect)

    repo = PostgresRepository.__new__(PostgresRepository)
    repo.dsn = "postgresql://user:pass@localhost:5432/db"

    try:
        repo._get_connection()
        assert False, "Ожидался DbError"
    except DbError:
        pass


def test_repo_init_db_raises_db_error(monkeypatch):
    """Если init_db не может подключиться — бросает DbError."""
    monkeypatch.setattr("psycopg2.connect", _boom_connect)

    repo = PostgresRepository.__new__(PostgresRepository)
    repo.dsn = "postgresql://user:pass@localhost:5432/db"

    try:
        repo.init_db()
        assert False, "Ожидался DbError"
    except DbError:
        pass


def test_repo_get_student_by_name_raises_db_error(monkeypatch):
    """Если запрос к БД падает — get_student_by_name бросает DbError."""
    monkeypatch.setattr("psycopg2.connect", _boom_connect)

    repo = PostgresRepository.__new__(PostgresRepository)
    repo.dsn = "postgresql://user:pass@localhost:5432/db"

    try:
        repo.get_student_by_name("Иван")
        assert False, "Ожидался DbError"
    except DbError:
        pass


def test_repo_try_spend_visit_raises_db_error(monkeypatch):
    """Если UPDATE падает — try_spend_visit бросает DbError."""
    monkeypatch.setattr("psycopg2.connect", _boom_connect)

    repo = PostgresRepository.__new__(PostgresRepository)
    repo.dsn = "postgresql://user:pass@localhost:5432/db"

    try:
        repo.try_spend_visit(1)
        assert False, "Ожидался DbError"
    except DbError:
        pass






