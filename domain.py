from typing import Protocol


class Student:
    """Это Ученик"""

    def __init__(self, name: str, id:int | None = None):
        self.id = id
        self.name = name

    def __repr__(self):
        return str(self.name)


class Subscription:
    """Это абонeмент"""

    def __init__(self, owner: Student, total_visits: int = 0, id:int | None = None):
        self.id = id
        self.owner: Student = owner
        self.total_visits: int = total_visits

    def payment(self):
        """Алгоритм списания"""
        if self.total_visits > 0:
            self.total_visits -= 1
            # return self.owner

    def __repr__(self):
        return f"Владелец: {self.owner} Посещений осталось: {self.total_visits}"


class StorageRepository(Protocol):
    def init_db(self):
        """Инициализировать базу данных"""

    def insert_student(self, name: str):
        """Добавить ученика"""

    def get_student_by_name(self, name:str):
        """Получить ученика по имени"""

    def get_subscription_by_student_name(self, name:str):
        """Получить подписку по имени ученика"""

    def try_spend_visit(self, sub_id: int) -> int | None:
        """Атомарно списать одно занятие; None, если занятий нет"""

    def get_all_students(self):
        """Все ученики из БД"""

    def get_all_subscriptions(self):
        """Все подписки"""

    def delete_subscriptions_by_student(self, student_id:int):
        """Удалить подписку у ученика"""

    def delete_student(self, student_id:int):
        """Удалить ученика"""
    
    def add_visits_to_subscription(self, student_id: int, visits: int) -> int:
        """Прибавляет занятия"""

    def apply_student_created_event(self, event_id: str, name: str) -> tuple[str, int | None]:
        """Создать ученика ровно один раз для event_id"""

    def apply_student_deleted_event(self, event_id: str, name: str) -> tuple[str, None]:
        """Удалить ученика ровно один раз для event_id"""

    def apply_subscription_created_event(
        self, event_id: str, owner: str, total_visits: int
    ) -> tuple[str, int | None]:
        """Создать или пополнить подписку ровно один раз для event_id"""

    def apply_subscription_deleted_event(self, event_id: str, owner: str) -> tuple[str, None]:
        """Удалить подписку ровно один раз для event_id"""

    def apply_checkin_event(self, event_id: str, owner: str) -> tuple[str, int | None]:
        """Списать занятие ровно один раз для event_id"""

    def store_dead_letter(self, event_id: str, topic: str, payload: str, error: str) -> None:
        """Сохранить событие в DLQ"""

    def cleanup_processed_events(self, ttl_days: int | None = None) -> int:
        """Удалить старые event_id"""