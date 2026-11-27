from contextlib import contextmanager

import psycopg2
from psycopg2.extras import RealDictCursor

import logging
import os

from domain import Student, Subscription
from exceptions import DbError
from kafka_integration.config import PROCESSED_EVENTS_TTL_DAYS


logger = logging.getLogger(__name__)

EVENT_PROCESSED = "processed"
EVENT_DUPLICATE = "duplicate"
EVENT_ALREADY_EXISTS = "already_exists"
EVENT_NOT_FOUND = "not_found"
EVENT_STUDENT_NOT_FOUND = "student_not_found"
EVENT_SUBSCRIPTION_NOT_FOUND = "subscription_not_found"
EVENT_NO_LESSONS = "no_lessons"


class _RollbackEvent(Exception):
    def __init__(self, status: str):
        super().__init__(status)
        self.status = status


class PostgresRepository:
    def __init__(self, dsn: str | None = None):
        self.dsn = dsn or os.environ.get(
            "DATABASE_URL",
            "postgresql://appuser:apppassword@postgres:5432/appdb",
        )
        self.init_db()

    def _get_connection(self):
        """Соединение с PostgreSQL. Курсор создаётся отдельно в каждом методе."""
        try:
            return psycopg2.connect(self.dsn, connect_timeout=3)
        except psycopg2.Error as e:
            logger.error(f"Не удалось подключиться к БД: {e}")
            raise DbError(f"Ошибка подключения к БД: {e}") from e

    @contextmanager
    def _transaction(self):
        """Транзакция: commit при успехе, rollback при исключении."""
        conn = self._get_connection()
        try:
            with conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    yield cur
        except psycopg2.Error as e:
            logger.error(f"Ошибка БД: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

    def _claim_event_cur(self, cur, event_id: str) -> bool:
        """Атомарно захватывает event_id. False, если событие уже обработано."""
        cur.execute(
            "INSERT INTO processed_events (event_id) VALUES (%s) "
            "ON CONFLICT (event_id) DO NOTHING "
            "RETURNING event_id",
            (event_id,),
        )
        return cur.fetchone() is not None

    def _get_student_row_cur(self, cur, name: str):
        cur.execute("SELECT id, name FROM students WHERE name = %s", (name,))
        return cur.fetchone()

    def _get_subscription_row_cur(self, cur, student_id: int):
        cur.execute(
            "SELECT id, total_visits FROM subscriptions WHERE student_id = %s",
            (student_id,),
        )
        return cur.fetchone()

    def init_db(self):
        """Создаёт БД"""
        ddl = (
            """
            CREATE TABLE IF NOT EXISTS students (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL UNIQUE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS subscriptions (
                id SERIAL PRIMARY KEY,
                student_id INTEGER NOT NULL UNIQUE
                    REFERENCES students(id) ON DELETE CASCADE,
                total_visits INTEGER NOT NULL DEFAULT 0
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS processed_events (
                event_id TEXT PRIMARY KEY,
                processed_at TIMESTAMP DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS dead_letter_events (
                event_id TEXT PRIMARY KEY,
                topic TEXT NOT NULL,
                payload TEXT NOT NULL,
                error TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT NOW()
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_processed_events_processed_at
            ON processed_events (processed_at)
            """,
        )
        conn = self._get_connection()
        try:
            with conn:
                with conn.cursor() as cur:
                    for statement in ddl:
                        cur.execute(statement)
        except psycopg2.Error as e:
            logger.error(f"Ошибка инициализации БД: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

    def insert_student(self, name: str) -> int:
        """Добавляет ученика и возвращает его id."""
        conn = self._get_connection()
        try:
            with conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute(
                        "INSERT INTO students (name) VALUES (%s) RETURNING id",
                        (name,),
                    )
                    return cur.fetchone()["id"]
        except psycopg2.Error as e:
            logger.error(f"Не получилось добавить ученика: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

    def get_student_by_name(self, name: str):
        """Получить ученика по имени"""
        logger.info(f"Поиск студента в БД: {name}")
        conn = self._get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT id, name FROM students WHERE name = %s", (name,)
                )
                row = cur.fetchone()
        except psycopg2.Error as e:
            logger.error(f"Ошибка БД: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

        if row is None:
            logger.error(f"Ученик не найден в БД: {name}")
            return None

        logger.info(f"Ученик найден: id = {row['id']}, name = {row['name']}")
        return Student(id=row["id"], name=row["name"])

    def add_visits_to_subscription(self, student_id: int, visits: int):
        """Создаёт подписку или прибавляет занятия"""
        conn = self._get_connection()
        try:
            with conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute(
                        "SELECT id, total_visits FROM subscriptions "
                        "WHERE student_id = %s FOR UPDATE",
                        (student_id,),
                    )
                    row = cur.fetchone()

                    if row is None:
                        cur.execute(
                            "INSERT INTO subscriptions (student_id, total_visits) "
                            "VALUES (%s, %s) "
                            "ON CONFLICT (student_id) DO UPDATE "
                            "SET total_visits = subscriptions.total_visits + EXCLUDED.total_visits "
                            "RETURNING id",
                            (student_id, visits),
                        )
                        sub_id = cur.fetchone()["id"]
                        logger.info(f"Создана/обновлена подписка для student_id = {student_id}")
                        return sub_id

                    new_total = row["total_visits"] + visits
                    cur.execute(
                        "UPDATE subscriptions SET total_visits = %s WHERE id = %s",
                        (new_total, row["id"]),
                    )
                    logger.info(f"Баланс подписок обновлён, новый баланс = {new_total}")
                    return row["id"]

        except psycopg2.Error as e:
            logger.error(f"Ошибка БД: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

    def get_subscription_by_student_name(self, name: str):
        """Ишет подписку по имени"""
        logger.info(f"Поиск подписки для: {name}")
        conn = self._get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT s.id AS sub_id, s.total_visits,
                           st.id AS student_id, st.name
                    FROM subscriptions s
                    JOIN students st ON st.id = s.student_id
                    WHERE st.name = %s
                    LIMIT 1
                    """,
                    (name,),
                )
                row = cur.fetchone()
        except psycopg2.Error as e:
            logger.error(f"Ошибка БД: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

        if row is None:
            logger.error(f"Подписка не найдена для {name}")
            return None

        student = Student(id=row["student_id"], name=row["name"])
        return Subscription(
            owner=student,
            total_visits=row["total_visits"],
            id=row["sub_id"],
        )


    def try_spend_visit(self, sub_id: int) -> int | None:
        """Атомарно списывает одно занятие.

        Проверка «хватает ли занятий» и вычитание — одной SQL-командой,
        поэтому параллельные запросы не спишут дважды. Возвращает остаток
        или None, если занятий нет.
        """
        if not isinstance(sub_id, int) or sub_id <= 0:
            raise ValueError(f"sub_id должен быть положительным целым числом, получено: {sub_id!r}")

        conn = self._get_connection()
        try:
            with conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute(
                        "UPDATE subscriptions SET total_visits = total_visits - 1 "
                        "WHERE id = %s AND total_visits > 0 "
                        "RETURNING total_visits",
                        (sub_id,),
                    )
                    row = cur.fetchone()
                    if row is None:
                        return None
                    return row["total_visits"]
        except psycopg2.Error as e:
            logger.error(f"Ошибка БД: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

    def apply_student_created_event(self, event_id: str, name: str) -> tuple[str, int | None]:
        """Создаёт ученика ровно один раз для данного event_id."""
        with self._transaction() as cur:
            if not self._claim_event_cur(cur, event_id):
                return EVENT_DUPLICATE, None

            cur.execute(
                "INSERT INTO students (name) VALUES (%s) "
                "ON CONFLICT (name) DO NOTHING "
                "RETURNING id",
                (name,),
            )
            row = cur.fetchone()
            if row is None:
                return EVENT_ALREADY_EXISTS, None
            return EVENT_PROCESSED, row["id"]

    def apply_student_deleted_event(self, event_id: str, name: str) -> tuple[str, None]:
        """Удаляет ученика; повторное удаление считается успешным."""
        with self._transaction() as cur:
            if not self._claim_event_cur(cur, event_id):
                return EVENT_DUPLICATE, None

            cur.execute("DELETE FROM students WHERE name = %s", (name,))
            if cur.rowcount == 0:
                return EVENT_NOT_FOUND, None
            return EVENT_PROCESSED, None

    def apply_subscription_created_event(
        self, event_id: str, owner: str, total_visits: int
    ) -> tuple[str, int | None]:
        """Создаёт или пополняет подписку ровно один раз для данного event_id."""
        try:
            with self._transaction() as cur:
                if not self._claim_event_cur(cur, event_id):
                    return EVENT_DUPLICATE, None

                student = self._get_student_row_cur(cur, owner)
                if student is None:
                    raise _RollbackEvent(EVENT_STUDENT_NOT_FOUND)

                cur.execute(
                    "INSERT INTO subscriptions (student_id, total_visits) "
                    "VALUES (%s, %s) "
                    "ON CONFLICT (student_id) DO UPDATE "
                    "SET total_visits = subscriptions.total_visits + EXCLUDED.total_visits "
                    "RETURNING id, total_visits",
                    (student["id"], total_visits),
                )
                row = cur.fetchone()
                return EVENT_PROCESSED, row["id"]
        except _RollbackEvent as e:
            return e.status, None

    def apply_subscription_deleted_event(self, event_id: str, owner: str) -> tuple[str, None]:
        """Удаляет подписку; повторное удаление считается успешным."""
        with self._transaction() as cur:
            if not self._claim_event_cur(cur, event_id):
                return EVENT_DUPLICATE, None

            student = self._get_student_row_cur(cur, owner)
            if student is None:
                return EVENT_NOT_FOUND, None

            cur.execute(
                "DELETE FROM subscriptions WHERE student_id = %s",
                (student["id"],),
            )
            if cur.rowcount == 0:
                return EVENT_NOT_FOUND, None
            return EVENT_PROCESSED, None

    def apply_checkin_event(self, event_id: str, owner: str) -> tuple[str, int | None]:
        """Списывает занятие ровно один раз для данного event_id."""
        try:
            with self._transaction() as cur:
                if not self._claim_event_cur(cur, event_id):
                    return EVENT_DUPLICATE, None

                student = self._get_student_row_cur(cur, owner)
                if student is None:
                    raise _RollbackEvent(EVENT_STUDENT_NOT_FOUND)

                subscription = self._get_subscription_row_cur(cur, student["id"])
                if subscription is None:
                    raise _RollbackEvent(EVENT_SUBSCRIPTION_NOT_FOUND)

                cur.execute(
                    "UPDATE subscriptions SET total_visits = total_visits - 1 "
                    "WHERE id = %s AND total_visits > 0 "
                    "RETURNING total_visits",
                    (subscription["id"],),
                )
                row = cur.fetchone()
                if row is None:
                    return EVENT_NO_LESSONS, None
                return EVENT_PROCESSED, row["total_visits"]
        except _RollbackEvent as e:
            return e.status, None

    def get_all_students(self) -> list[Student]:
        """Дай студентов"""
        conn = self._get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT id, name FROM students")
                rows = cur.fetchall()
        except psycopg2.Error as e:
            logger.error(f"Ошибка БД: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

        return [Student(id=r["id"], name=r["name"]) for r in rows]


    def get_all_subscriptions(self):
        """Дай подписку"""
        conn = self._get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT s.id AS sub_id, s.total_visits,
                           st.id AS student_id, st.name
                    FROM subscriptions s
                    JOIN students st ON st.id = s.student_id
                    """
                )
                rows = cur.fetchall()
        except psycopg2.Error as e:
            logger.error(f"Ошибка БД: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

        result = []
        for r in rows:
            student = Student(id=r["student_id"], name=r["name"])
            result.append(
                Subscription(
                    owner=student,
                    total_visits=r["total_visits"],
                    id=r["sub_id"],
                )
            )
        return result

    def delete_subscriptions_by_student(self, student_id: int):
        """Удали подписку по имени студента"""
        conn = self._get_connection()
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM subscriptions WHERE student_id = %s",
                        (student_id,),
                    )
        except psycopg2.Error as e:
            logger.error(f"Ошибка БД: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

    def delete_student(self, student_id: int):
        """Удаляй студента"""
        conn = self._get_connection()
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM students WHERE id = %s", (student_id,)
                    )
        except psycopg2.Error as e:
            logger.error(f"Ошибка БД: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

    def is_event_processed(self, event_id: str) -> bool:
        """Проверяет, обрабатывалось ли событие ранее."""
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM processed_events WHERE event_id = %s",
                    (event_id,),
                )
                return cur.fetchone() is not None
        except psycopg2.Error as e:
            logger.error(f"Ошибка БД: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

    def mark_event_processed(self, event_id: str) -> None:
        """Помечает событие как обработанное."""
        conn = self._get_connection()
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO processed_events (event_id) VALUES (%s) ON CONFLICT (event_id) DO NOTHING",
                        (event_id,),
                    )
        except psycopg2.Error as e:
            logger.error(f"Ошибка БД: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

    def store_dead_letter(self, event_id: str, topic: str, payload: str, error: str) -> None:
        """Сохраняет событие, которое не удалось обработать, в DLQ-таблицу."""
        conn = self._get_connection()
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO dead_letter_events (event_id, topic, payload, error) "
                        "VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT (event_id) DO UPDATE "
                        "SET topic = EXCLUDED.topic, "
                        "payload = EXCLUDED.payload, "
                        "error = EXCLUDED.error, "
                        "created_at = NOW()",
                        (event_id, topic, payload, error),
                    )
        except psycopg2.Error as e:
            logger.error(f"Ошибка записи в DLQ: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

    def get_dead_letters(self, limit: int = 100) -> list[dict]:
        """Возвращает последние записи DLQ."""
        conn = self._get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT event_id, topic, payload, error, created_at "
                    "FROM dead_letter_events "
                    "ORDER BY created_at DESC "
                    "LIMIT %s",
                    (limit,),
                )
                return [dict(row) for row in cur.fetchall()]
        except psycopg2.Error as e:
            logger.error(f"Ошибка чтения DLQ: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()

    def cleanup_processed_events(self, ttl_days: int | None = None) -> int:
        """Удаляет старые event_id. Возвращает количество удалённых строк."""
        ttl = PROCESSED_EVENTS_TTL_DAYS if ttl_days is None else ttl_days
        conn = self._get_connection()
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM processed_events "
                        "WHERE processed_at < NOW() - (%s * INTERVAL '1 day')",
                        (ttl,),
                    )
                    return cur.rowcount
        except psycopg2.Error as e:
            logger.error(f"Ошибка очистки processed_events: {e}")
            raise DbError(f"Ошибка БД: {e}") from e
        finally:
            conn.close()
