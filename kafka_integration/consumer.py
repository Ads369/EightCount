import json
import logging
import time

from kafka import KafkaConsumer
from kafka.structs import OffsetAndMetadata, TopicPartition

from app import Application
from exceptions import DbError
from kafka_integration.config import (
    ALL_TOPICS,
    CONSUMER_MAX_ATTEMPTS,
    CONSUMER_RETRY_BACKOFF_S,
    KAFKA_AUTO_OFFSET_RESET,
    KAFKA_BOOTSTRAP_SERVERS,
    KAFKA_CONSUMER_GROUP,
)
from postgres_repository import (
    EVENT_ALREADY_EXISTS,
    EVENT_DUPLICATE,
    EVENT_NO_LESSONS,
    EVENT_NOT_FOUND,
    EVENT_PROCESSED,
    EVENT_STUDENT_NOT_FOUND,
    EVENT_SUBSCRIPTION_NOT_FOUND,
)
from service import SubscriptionService

logger = logging.getLogger(__name__)

application = Application()
service: SubscriptionService = application.service
repo = service.repo


class RetryableEventError(Exception):
    """Событие можно обработать позже: временная ошибка или порядок событий."""


class PermanentEventError(Exception):
    """Событие не станет валидным при повторе: его место в DLQ."""


def _commit(consumer: KafkaConsumer, tp: TopicPartition, message) -> None:
    consumer.commit({tp: OffsetAndMetadata(message.offset + 1, None)})


def _send_to_dlq_and_commit(
    consumer: KafkaConsumer,
    tp: TopicPartition,
    message,
    event_id: str,
    topic: str,
    raw_value: str,
    error: str,
) -> None:
    repo.store_dead_letter(event_id, topic, raw_value, error)
    _commit(consumer, tp, message)
    logger.error("Событие %s отправлено в DLQ: %s", event_id, error)


def process_event(raw_message: str, event_id: str, topic: str) -> str:
    """Разбирает событие и применяет его ровно один раз для event_id."""
    try:
        event = json.loads(raw_message)
    except json.JSONDecodeError as e:
        raise PermanentEventError(f"Ошибка парсинга JSON: {e}") from e

    if not isinstance(event, dict):
        raise PermanentEventError("Событие должно быть JSON-объектом")

    action = event.get("action")
    data = event.get("data", {})
    if not isinstance(data, dict):
        raise PermanentEventError("Поле data должно быть объектом")

    if "student" in topic:
        if action == "student.created":
            status, value = service.process_student_created_event(
                event_id, data.get("name")
            )
        elif action == "student.deleted":
            status, value = service.process_student_deleted_event(
                event_id, data.get("name")
            )
        else:
            raise PermanentEventError(f"Неизвестное действие для студента: {action}")
    elif "subscription" in topic:
        if action == "subscription.created":
            status, value = service.process_subscription_created_event(
                event_id, data.get("owner"), data.get("total_visits")
            )
        elif action == "subscription.deleted":
            status, value = service.process_subscription_deleted_event(
                event_id, data.get("owner")
            )
        else:
            raise PermanentEventError(f"Неизвестное действие для подписки: {action}")
    elif "checkin" in topic:
        if action != "checkin.processed":
            raise PermanentEventError(f"Неизвестное действие для check-in: {action}")
        status, value = service.process_checkin_event(event_id, data.get("owner"))
    else:
        raise PermanentEventError(f"Неизвестный топик: {topic}")

    if status in (EVENT_STUDENT_NOT_FOUND, EVENT_SUBSCRIPTION_NOT_FOUND):
        raise RetryableEventError(f"{status}: {value}")

    if status in (
        EVENT_PROCESSED,
        EVENT_DUPLICATE,
        EVENT_ALREADY_EXISTS,
        EVENT_NOT_FOUND,
        EVENT_NO_LESSONS,
    ):
        return f"{status}: {value}"

    raise PermanentEventError(f"Неизвестный статус обработки: {status}")


def handle_message(consumer: KafkaConsumer, message) -> None:
    tp = TopicPartition(message.topic, message.partition)
    raw_value = message.value.decode("utf-8", errors="replace") if message.value else ""
    event_id = message.key.decode("utf-8", errors="replace") if message.key else None
    headers = dict(message.headers or [])
    topic_header = headers.get("topic", b"").decode("utf-8", errors="replace")
    topic = topic_header if topic_header in ALL_TOPICS else message.topic

    logger.debug(
        "Получено из %s: key=%s, headers=%s, value=%s",
        message.topic,
        event_id,
        headers,
        raw_value,
    )

    if not event_id:
        event_id = f"no-key-{message.topic}-{message.partition}-{message.offset}"
        _send_to_dlq_and_commit(
            consumer,
            tp,
            message,
            event_id,
            topic,
            raw_value,
            "Сообщение без key (event_id)",
        )
        return

    attempts = max(1, CONSUMER_MAX_ATTEMPTS)

    for attempt in range(1, attempts + 1):
        try:
            result = process_event(raw_value, event_id, topic)
        except (RetryableEventError, DbError) as e:
            if attempt >= attempts:
                _send_to_dlq_and_commit(
                    consumer,
                    tp,
                    message,
                    event_id,
                    topic,
                    raw_value,
                    str(e),
                )
                return
            logger.warning(
                "Повтор события %s (%s/%s): %s",
                event_id,
                attempt,
                attempts,
                e,
            )
            consumer.seek(tp, message.offset)
            time.sleep(CONSUMER_RETRY_BACKOFF_S * attempt)
            continue
        except (ValueError, PermanentEventError) as e:
            _send_to_dlq_and_commit(
                consumer,
                tp,
                message,
                event_id,
                topic,
                raw_value,
                str(e),
            )
            return
        except Exception as e:
            if attempt >= attempts:
                _send_to_dlq_and_commit(
                    consumer,
                    tp,
                    message,
                    event_id,
                    topic,
                    raw_value,
                    f"Неожиданная ошибка: {e}",
                )
                return
            logger.exception(
                "Неожиданная ошибка при обработке %s (%s/%s): %s",
                event_id,
                attempt,
                attempts,
                e,
            )
            consumer.seek(tp, message.offset)
            time.sleep(CONSUMER_RETRY_BACKOFF_S * attempt)
            continue

        try:
            _commit(consumer, tp, message)
            status, _, value = result.partition(": ")
            if status == "duplicate":
                logger.info("Событие %s уже обрабатывалось, пропускаем", event_id)
            elif status == "processed":
                logger.info("Событие %s обработано, id=%s", event_id, value)
            else:
                logger.info("Событие %s обработано: %s", event_id, status)
            return
        except Exception as e:
            logger.exception(
                "Не удалось закоммитить offset для %s (%s/%s): %s",
                event_id,
                attempt,
                attempts,
                e,
            )
            consumer.seek(tp, message.offset)
            time.sleep(CONSUMER_RETRY_BACKOFF_S * attempt)

    logger.error(
        "Не удалось обработать или закоммитить событие %s после %s попыток",
        event_id,
        attempts,
    )
    consumer.seek(tp, message.offset)


def start_consumer() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)-8s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    consumer = KafkaConsumer(
        bootstrap_servers=KAFKA_BOOTSTRAP_SERVERS,
        group_id=KAFKA_CONSUMER_GROUP,
        auto_offset_reset=KAFKA_AUTO_OFFSET_RESET,
        request_timeout_ms=5000,
        enable_auto_commit=False,
        max_poll_records=1,
    )
    consumer.subscribe(ALL_TOPICS)

    logger.info("Подписка на топики: %s", ALL_TOPICS)
    logger.info("Ожидание сообщений (Ctrl+C для остановки)")

    try:
        removed = service.cleanup_processed_events()
        logger.info("Очищено старых event_id: %s", removed)
    except Exception as e:
        logger.warning("Не удалось очистить processed_events: %s", e)

    try:
        while True:
            try:
                records = consumer.poll(timeout_ms=1000)
            except Exception as e:
                logger.exception("Ошибка poll: %s", e)
                time.sleep(CONSUMER_RETRY_BACKOFF_S)
                continue

            if not records:
                continue

            for tp, messages in records.items():
                for message in messages:
                    try:
                        handle_message(consumer, message)
                    except Exception as e:
                        logger.exception("Ошибка обработки сообщения: %s", e)
                        try:
                            consumer.seek(tp, message.offset)
                        except Exception as seek_error:
                            logger.error(
                                "Не удалось вернуться к offset: %s", seek_error
                            )
                        time.sleep(CONSUMER_RETRY_BACKOFF_S)
    except KeyboardInterrupt:
        logger.info("Остановка по запросу пользователя")
    finally:
        consumer.close()
        logger.info("Соединение закрыто")


if __name__ == "__main__":
    start_consumer()
