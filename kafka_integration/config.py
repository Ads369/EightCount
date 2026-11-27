import os
from pathlib import Path

_env_path = Path(__file__).parent.parent / ".env"
if _env_path.exists():
    for line in _env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())

KAFKA_BOOTSTRAP_SERVERS = os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "localhost:9093")

KAFKA_CLIENT_ID = "eightcount-producer"
KAFKA_CONSUMER_GROUP = os.environ.get("KAFKA_CONSUMER_GROUP", "eightcount-group-v3")
KAFKA_AUTO_OFFSET_RESET = "earliest"

CONSUMER_MAX_ATTEMPTS = int(os.environ.get("CONSUMER_MAX_ATTEMPTS", "5"))
CONSUMER_RETRY_BACKOFF_S = float(os.environ.get("CONSUMER_RETRY_BACKOFF_S", "1.0"))
PRODUCER_MAX_ATTEMPTS = int(os.environ.get("PRODUCER_MAX_ATTEMPTS", "3"))
PRODUCER_RETRY_BACKOFF_S = float(os.environ.get("PRODUCER_RETRY_BACKOFF_S", "0.5"))
PRODUCER_STARTUP_MAX_ATTEMPTS = int(
    os.environ.get("PRODUCER_STARTUP_MAX_ATTEMPTS", "10")
)
PRODUCER_STARTUP_BACKOFF_S = float(
    os.environ.get("PRODUCER_STARTUP_BACKOFF_S", "2.0")
)
PROCESSED_EVENTS_TTL_DAYS = int(os.environ.get("PROCESSED_EVENTS_TTL_DAYS", "30"))

TOPIC_STUDENT_EVENTS = "student.events"
TOPIC_SUBSCRIPTION_EVENTS = "subscription.events"
TOPIC_CHECKIN_EVENTS = "checkin.events"

ALL_TOPICS = [
    TOPIC_STUDENT_EVENTS,
    TOPIC_SUBSCRIPTION_EVENTS,
    TOPIC_CHECKIN_EVENTS,
]
