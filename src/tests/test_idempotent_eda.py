from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

import pytest

from src.eda.broker_worker import (
    DEFAULT_INVALID_QUEUE,
    DEFAULT_QUEUE,
    IdempotentEventConsumer,
    RabbitMQEventPublisher,
    build_application_submitted_event,
)
from src.eda.store import FaultInjectionError, IdempotentEventStore, TransientProcessingError


@dataclass
class FakeDeliver:
    delivery_tag: int


class FakeChannel:
    def __init__(self) -> None:
        self.acked: list[int] = []
        self.published: list[tuple[str, str]] = []

    def basic_ack(self, delivery_tag: int, multiple: bool = False) -> None:
        self.acked.append(delivery_tag)

    def basic_publish(
        self,
        exchange: str,
        routing_key: str,
        body: bytes,
        properties: Any = None,
        mandatory: bool = False,
    ) -> None:
        self.published.append((routing_key, body.decode("utf-8")))


def _make_event(
    *,
    event_id: str,
    application_id: str = "app-101",
    score: int = 85,
    version: int = 1,
) -> dict[str, Any]:
    return build_application_submitted_event(
        event_id=event_id,
        application_id=application_id,
        candidate_id="cand-1",
        vacancy_id="vac-42",
        score=score,
        version=version,
        occurred_at="2026-12-02T00:00:00Z",
    )


def test_five_required_idempotency_and_failure_scenarios(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eda_audit.db")
    store = IdempotentEventStore(db_path)

    # 1. Успішна обробка
    ch1 = FakeChannel()
    consumer1 = IdempotentEventConsumer(store=store)
    evt1 = _make_event(event_id="evt-1001", application_id="app-1", version=1)
    res1 = consumer1.handle_delivery(ch1, FakeDeliver(1), json.dumps(evt1).encode("utf-8"))
    assert res1 == "applied"
    assert ch1.acked == [1]
    assert store.count_processed_events("evt-1001") == 1
    proj1 = store.get_projection("app-1")
    assert proj1 is not None and proj1["status"] == "SUBMITTED" and proj1["last_event_id"] == "evt-1001"

    # 2. Дві публікації з однаковим event_id
    ch2 = FakeChannel()
    dup_evt = _make_event(event_id="evt-2002", application_id="app-2", version=1)
    raw_dup = json.dumps(dup_evt).encode("utf-8")
    assert consumer1.handle_delivery(ch2, FakeDeliver(2), raw_dup) == "applied"
    assert consumer1.handle_delivery(ch2, FakeDeliver(3), raw_dup) == "duplicate"
    assert ch2.acked == [2, 3]
    assert store.count_processed_events("evt-2002") == 1
    assert store.get_projection("app-2")["last_event_id"] == "evt-2002"

    # 3. Збій до commit з подальшим повтором
    ch3 = FakeChannel()
    crashing_before_commit = IdempotentEventConsumer(store=store, fail_before_commit=True)
    evt3 = _make_event(event_id="evt-3003", application_id="app-3", version=1)
    raw_evt3 = json.dumps(evt3).encode("utf-8")
    with pytest.raises(FaultInjectionError):
        crashing_before_commit.handle_delivery(ch3, FakeDeliver(4), raw_evt3)
    assert ch3.acked == []  # ACK не надіслано
    assert store.count_processed_events("evt-3003") == 0  # транзакція відкочена до commit
    assert store.get_projection("app-3") is None

    recovered_consumer = IdempotentEventConsumer(store=store, fail_before_commit=False)
    assert recovered_consumer.handle_delivery(ch3, FakeDeliver(4), raw_evt3) == "applied"
    assert ch3.acked == [4]
    assert store.count_processed_events("evt-3003") == 1
    assert store.get_projection("app-3") is not None

    # 4. Зупинка після commit до ACK з повторною доставкою після запуску
    ch4 = FakeChannel()
    stopped_after_commit = IdempotentEventConsumer(store=store, stop_after_commit_before_ack=True)
    evt4 = _make_event(event_id="evt-4004", application_id="app-4", version=1)
    raw_evt4 = json.dumps(evt4).encode("utf-8")
    with pytest.raises(FaultInjectionError):
        stopped_after_commit.handle_delivery(ch4, FakeDeliver(5), raw_evt4)
    assert ch4.acked == []  # зупинка до ACK
    assert store.count_processed_events("evt-4004") == 1  # у БД вже зафіксовано (COMMIT)
    assert store.get_projection("app-4") is not None

    # Новий споживач після перезапуску отримує повторну доставку того самого повідомлення
    restarted_store = IdempotentEventStore(db_path)
    restarted_consumer = IdempotentEventConsumer(store=restarted_store)
    assert restarted_consumer.handle_delivery(ch4, FakeDeliver(6), raw_evt4) == "duplicate"
    assert ch4.acked == [6]
    assert restarted_store.count_processed_events("evt-4004") == 1  # другого бізнес-результату немає

    # 5. Невалідне повідомлення в черзі помилок + обмежений повтор тимчасової помилки
    ch5 = FakeChannel()
    invalid_raw = b'{"event_id": "evt-bad-1", "event_type": "ApplicationSubmitted"}'
    assert restarted_consumer.handle_delivery(ch5, FakeDeliver(7), invalid_raw) == "invalid_routed"
    assert ch5.acked == [7]
    assert any(q == DEFAULT_INVALID_QUEUE for q, _ in ch5.published)
    failed = restarted_store.list_failed_messages()
    assert len(failed) == 1 and failed[0]["event_id"] == "evt-bad-1"

    # Перевірка обмежених ретраїв при тимчасовій помилці (2 збої, 3-тя спроба успішна)
    attempts_seen = {"count": 0}

    def _flaky_hook(_event: dict[str, Any], _attempt: int) -> None:
        attempts_seen["count"] += 1
        if attempts_seen["count"] <= 2:
            raise TransientProcessingError("Temporary DB lock")

    flaky_consumer = IdempotentEventConsumer(
        store=restarted_store,
        max_retries=3,
        retry_delay_s=0.01,
        transient_hook=_flaky_hook,
    )
    evt5 = _make_event(event_id="evt-5005", application_id="app-5", version=1)
    assert flaky_consumer.handle_delivery(ch5, FakeDeliver(8), json.dumps(evt5).encode("utf-8")) == "applied"
    assert attempts_seen["count"] == 3
    assert restarted_store.count_processed_events("evt-5005") == 1


@pytest.mark.integration
def test_rabbitmq_end_to_end_if_running(tmp_path: Path) -> None:
    """Інтеграційна перевірка з реальним RabbitMQ (якщо брокер запущено на localhost:5672)."""
    pika = pytest.importorskip("pika")
    try:
        conn = pika.BlockingConnection(pika.ConnectionParameters(host="localhost", port=5672, connection_attempts=1))
        conn.close()
    except Exception:
        pytest.skip("RabbitMQ is not running on localhost:5672")

    store = IdempotentEventStore(str(tmp_path / "mq_e2e.db"))
    pub = RabbitMQEventPublisher(queue_name=DEFAULT_QUEUE, invalid_queue_name=DEFAULT_INVALID_QUEUE)
    cons = IdempotentEventConsumer(store=store, queue_name=DEFAULT_QUEUE, invalid_queue_name=DEFAULT_INVALID_QUEUE)

    evt = _make_event(event_id="evt-mq-9001", application_id="app-mq-1", version=1)
    pub.publish_event(evt)
    pub.publish_event(evt)  # дублікат

    assert cons.consume_one(timeout_s=3.0) == "applied"
    assert cons.consume_one(timeout_s=3.0) == "duplicate"
    assert store.count_processed_events("evt-mq-9001") == 1