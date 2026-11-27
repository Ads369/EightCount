import asyncio
import json
import logging

from aiokafka import AIOKafkaProducer

from kafka_integration.config import (
    KAFKA_BOOTSTRAP_SERVERS,
    KAFKA_CLIENT_ID,
    PRODUCER_MAX_ATTEMPTS,
    PRODUCER_RETRY_BACKOFF_S,
    PRODUCER_STARTUP_BACKOFF_S,
    PRODUCER_STARTUP_MAX_ATTEMPTS,
)

logger = logging.getLogger(__name__)

_producer: AIOKafkaProducer | None = None
_start_lock = asyncio.Lock()


def _new_producer() -> AIOKafkaProducer:
    return AIOKafkaProducer(
        bootstrap_servers=KAFKA_BOOTSTRAP_SERVERS,
        client_id=KAFKA_CLIENT_ID,
        value_serializer=lambda v: json.dumps(v, ensure_ascii=False).encode("utf-8"),
        acks="all",
        enable_idempotence=True,
        retry_backoff_ms=200,
        request_timeout_ms=15000,
    )


async def start_producer() -> None:
    """
    Запускает producer с повторами.

    При недоступности Kafka не поднимает исключение: API остаётся рабочим,
    а отправка событий вернёт 502 до тех пор, пока брокер не появится.
    """
    global _producer
    async with _start_lock:
        if _producer is not None:
            return

        attempts = max(1, PRODUCER_STARTUP_MAX_ATTEMPTS)
        for attempt in range(1, attempts + 1):
            candidate = _new_producer()
            try:
                await candidate.start()
            except Exception as e:
                logger.warning(
                    "Не удалось запустить Kafka producer (%s/%s): %s",
                    attempt,
                    attempts,
                    e,
                )
                try:
                    await candidate.stop()
                except Exception:
                    logger.debug(
                        "Не удалось закрыть producer после ошибки старта",
                        exc_info=True,
                    )
                if attempt < attempts:
                    await asyncio.sleep(PRODUCER_STARTUP_BACKOFF_S)
                continue

            _producer = candidate
            logger.info(
                "Kafka producer запущен: bootstrap=%s, client_id=%s",
                KAFKA_BOOTSTRAP_SERVERS,
                KAFKA_CLIENT_ID,
            )
            return

        logger.error(
            "Kafka producer не запущен после %s попыток; API остаётся доступным, "
            "отправка событий вернёт 502",
            attempts,
        )


async def ensure_producer() -> bool:
    """Гарантирует запуск producer, в том числе с задержкой относительно старта API."""
    if _producer is not None:
        return True
    await start_producer()
    return _producer is not None


async def stop_producer() -> None:
    """Останавливает producer при выключении приложения."""
    global _producer
    async with _start_lock:
        producer = _producer
        _producer = None

    if producer is None:
        return
    try:
        await producer.stop()
    except Exception as e:
        logger.warning("Ошибка остановки Kafka producer: %s", e)
    finally:
        logger.info("Kafka producer остановлен")


async def send_event(
    topic: str,
    key: str,
    value: dict,
    headers: list[tuple[str, bytes]] | None = None,
) -> None:
    """
    Отправляет событие в Kafka и ждёт подтверждения от брокера.

    At-least-once: при ошибке отправка повторяется до PRODUCER_MAX_ATTEMPTS.
    Перед отправкой producer запускается повторно, если он не был готов на старте.
    Бросает RuntimeError, если запустить producer так и не удалось.
    Бросает последнее исключение Kafka, если все попытки исчерпаны.
    """
    if not await ensure_producer():
        raise RuntimeError("Producer не запущен")

    attempts = max(1, PRODUCER_MAX_ATTEMPTS)
    last_exc: Exception | None = None

    for attempt in range(1, attempts + 1):
        try:
            await _producer.send_and_wait(
                topic,
                key=key.encode("utf-8"),
                value=value,
                headers=headers,
            )
            logger.debug("Событие отправлено (topic=%s, attempt=%s)", topic, attempt)
            return
        except Exception as e:
            last_exc = e
            logger.warning(
                "Ошибка отправки в Kafka (topic=%s, attempt=%s/%s): %s",
                topic,
                attempt,
                attempts,
                e,
            )
            if attempt < attempts:
                await asyncio.sleep(PRODUCER_RETRY_BACKOFF_S * attempt)

    logger.error("Не удалось отправить событие в Kafka (topic=%s): %s", topic, last_exc)
    if last_exc is None:
        raise RuntimeError("Не удалось отправить событие в Kafka")
    raise last_exc
