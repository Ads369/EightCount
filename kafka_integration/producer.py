import asyncio
import json
import logging

from aiokafka import AIOKafkaProducer

from kafka_integration.config import (
    KAFKA_BOOTSTRAP_SERVERS,
    KAFKA_CLIENT_ID,
    PRODUCER_MAX_ATTEMPTS,
    PRODUCER_RETRY_BACKOFF_S,
)

logger = logging.getLogger(__name__)

_producer: AIOKafkaProducer | None = None


async def start_producer() -> None:
    """Запускает producer при старте приложения."""
    global _producer
    if _producer is not None:
        return

    _producer = AIOKafkaProducer(
        bootstrap_servers=KAFKA_BOOTSTRAP_SERVERS,
        client_id=KAFKA_CLIENT_ID,
        value_serializer=lambda v: json.dumps(v, ensure_ascii=False).encode("utf-8"),
        acks="all",
        enable_idempotence=True,
        retry_backoff_ms=200,
        request_timeout_ms=15000,
    )
    await _producer.start()
    logger.info(
        "Kafka producer запущен: bootstrap=%s, client_id=%s",
        KAFKA_BOOTSTRAP_SERVERS,
        KAFKA_CLIENT_ID,
    )


async def stop_producer() -> None:
    """Останавливает producer при выключении приложения."""
    global _producer
    if _producer is None:
        return
    try:
        await _producer.stop()
        logger.info("Kafka producer остановлен")
    finally:
        _producer = None


async def send_event(
    topic: str,
    key: str,
    value: dict,
    headers: list[tuple[str, bytes]] | None = None,
) -> None:
    """
    Отправляет событие в Kafka и ждёт подтверждения от брокера.

    At-least-once: при ошибке отправка повторяется до PRODUCER_MAX_ATTEMPTS.
    Бросает RuntimeError, если producer не запущен.
    Бросает последнее исключение Kafka, если все попытки исчерпаны.
    """
    if _producer is None:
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
