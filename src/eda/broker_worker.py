from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import time
from typing import Any, Callable
import uuid

import pika

from src.eda.store import (
    FaultInjectionError,
    IdempotentEventStore,
    InvalidEventError,
    TransientProcessingError,
)

DEFAULT_QUEUE = "job_applications.submitted"
DEFAULT_INVALID_QUEUE = "job_applications.submitted.invalid"
DEFAULT_SCHEMA_PATH = Path("contracts/events/application_submitted.schema.json")

logger = logging.getLogger("career_bot.eda")


def build_application_submitted_event(
    *,
    application_id: str,
    candidate_id: str,
    vacancy_id: str,
    score: int,
    version: int = 1,
    event_id: str | None = None,
    occurred_at: str | None = None,
) -> dict[str, Any]:
    return {
        "event_id": event_id or str(uuid.uuid4()),
        "event_type": "ApplicationSubmitted",
        "schema_version": "1.0",
        "occurred_at": occurred_at or datetime.now(timezone.utc).isoformat(),
        "application_id": application_id,
        "data": {
            "candidate_id": candidate_id,
            "vacancy_id": vacancy_id,
            "score": int(score),
            "status": "SUBMITTED",
            "version": int(version),
        },
    }


def validate_application_submitted_event(
    payload: Any,
    schema_path: Path = DEFAULT_SCHEMA_PATH,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise InvalidEventError("Payload must be a JSON object")

    required_top = {"event_id", "event_type", "schema_version", "occurred_at", "application_id", "data"}
    missing_top = required_top - set(payload.keys())
    if missing_top:
        raise InvalidEventError(f"Missing top-level fields: {sorted(missing_top)}")

    if payload["event_type"] != "ApplicationSubmitted":
        raise InvalidEventError(f"Unexpected event_type: {payload['event_type']}")

    if payload["schema_version"] != "1.0":
        raise InvalidEventError(f"Unsupported schema_version: {payload['schema_version']}")

    if not isinstance(payload["event_id"], str) or not payload["event_id"].strip():
        raise InvalidEventError("event_id must be a non-empty string")

    if not isinstance(payload["application_id"], str) or not payload["application_id"].strip():
        raise InvalidEventError("application_id must be a non-empty string")

    data = payload["data"]
    if not isinstance(data, dict):
        raise InvalidEventError("data must be an object")

    required_data = {"candidate_id", "vacancy_id", "score", "status", "version"}
    missing_data = required_data - set(data.keys())
    if missing_data:
        raise InvalidEventError(f"Missing data fields: {sorted(missing_data)}")

    score = data["score"]
    if type(score) is not int or not (0 <= score <= 100):
        raise InvalidEventError("data.score must be an integer between 0 and 100")

    if data["status"] != "SUBMITTED":
        raise InvalidEventError(f"Invalid data.status: {data['status']}")

    version = data["version"]
    if type(version) is not int or version < 1:
        raise InvalidEventError("data.version must be an integer >= 1")

    if schema_path.exists():
        try:
            import jsonschema

            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            jsonschema.validate(instance=payload, schema=schema)
        except ImportError:
            pass
        except Exception as exc:
            raise InvalidEventError(f"Schema validation error: {exc}") from exc

    return payload


class RabbitMQEventPublisher:
    def __init__(
        self,
        amqp_url: str = "amqp://guest:guest@localhost:5672/",
        queue_name: str = DEFAULT_QUEUE,
        invalid_queue_name: str = DEFAULT_INVALID_QUEUE,
    ) -> None:
        self.amqp_url = amqp_url
        self.queue_name = queue_name
        self.invalid_queue_name = invalid_queue_name

    def _open_channel(self) -> tuple[pika.BlockingConnection, pika.adapters.blocking_connection.BlockingChannel]:
        params = pika.URLParameters(self.amqp_url)
        conn = pika.BlockingConnection(params)
        ch = conn.channel()
        ch.queue_declare(queue=self.queue_name, durable=True)
        ch.queue_declare(queue=self.invalid_queue_name, durable=True)
        ch.confirm_delivery()
        return conn, ch

    def publish_event(self, event: dict[str, Any]) -> None:
        validate_application_submitted_event(event)
        body = json.dumps(event, ensure_ascii=False).encode("utf-8")
        conn, ch = self._open_channel()
        try:
            confirmed = ch.basic_publish(
                exchange="",
                routing_key=self.queue_name,
                body=body,
                properties=pika.BasicProperties(
                    delivery_mode=2,
                    content_type="application/json",
                    message_id=event["event_id"],
                    headers={"schema_version": event["schema_version"]},
                ),
                mandatory=True,
            )
            if confirmed is False:
                raise RuntimeError(f"Broker did not confirm event {event['event_id']}")
            logger.info("Published event_id=%s application_id=%s", event["event_id"], event["application_id"])
        finally:
            conn.close()

    def publish_raw(self, raw_body: bytes | str, queue_name: str | None = None) -> None:
        target_queue = queue_name or self.queue_name
        payload_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
        conn, ch = self._open_channel()
        try:
            ch.basic_publish(
                exchange="",
                routing_key=target_queue,
                body=payload_bytes,
                properties=pika.BasicProperties(
                    delivery_mode=2,
                    content_type="application/json",
                ),
            )
        finally:
            conn.close()


class IdempotentEventConsumer:
    def __init__(
        self,
        store: IdempotentEventStore,
        amqp_url: str = "amqp://guest:guest@localhost:5672/",
        queue_name: str = DEFAULT_QUEUE,
        invalid_queue_name: str = DEFAULT_INVALID_QUEUE,
        max_retries: int = 3,
        retry_delay_s: float = 0.2,
        transient_hook: Callable[[dict[str, Any], int], None] | None = None,
        fail_before_commit: bool = False,
        stop_after_commit_before_ack: bool = False,
    ) -> None:
        self.store = store
        self.amqp_url = amqp_url
        self.queue_name = queue_name
        self.invalid_queue_name = invalid_queue_name
        self.max_retries = max_retries
        self.retry_delay_s = retry_delay_s
        self.transient_hook = transient_hook
        self.fail_before_commit = fail_before_commit
        self.stop_after_commit_before_ack = stop_after_commit_before_ack

    def _send_to_invalid_queue(
        self,
        ch: pika.adapters.blocking_connection.BlockingChannel,
        raw_text: str,
        reason: str,
        event_id: str | None = None,
    ) -> None:
        self.store.save_failed_message(raw_payload=raw_text, reason=reason, event_id=event_id)
        ch.basic_publish(
            exchange="",
            routing_key=self.invalid_queue_name,
            body=json.dumps(
                {"event_id": event_id, "reason": reason, "raw_payload": raw_text},
                ensure_ascii=False,
            ).encode("utf-8"),
            properties=pika.BasicProperties(
                delivery_mode=2,
                content_type="application/json",
            ),
        )
        logger.warning("Routed invalid message to %s: event_id=%s reason=%s", self.invalid_queue_name, event_id, reason)

    def handle_delivery(
        self,
        ch: pika.adapters.blocking_connection.BlockingChannel,
        method: pika.spec.Basic.Deliver,
        body: bytes,
    ) -> str:
        raw_text = body.decode("utf-8", errors="replace")
        event_id: str | None = None

        try:
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict) and isinstance(parsed.get("event_id"), str):
                event_id = parsed["event_id"]
            event = validate_application_submitted_event(parsed)
        except (json.JSONDecodeError, InvalidEventError) as exc:
            self._send_to_invalid_queue(ch, raw_text=raw_text, reason=str(exc), event_id=event_id)
            ch.basic_ack(delivery_tag=method.delivery_tag)
            return "invalid_routed"

        attempts = 0
        while True:
            try:
                if self.transient_hook is not None:
                    self.transient_hook(event, attempts)

                outcome = self.store.record_event_and_projection(
                    event,
                    fail_before_commit=self.fail_before_commit,
                    stop_after_commit_before_ack=self.stop_after_commit_before_ack,
                )
                ch.basic_ack(delivery_tag=method.delivery_tag)
                logger.info("Processed event_id=%s outcome=%s ACK sent", event_id, outcome)
                return outcome

            except TransientProcessingError as exc:
                attempts += 1
                logger.warning(
                    "Transient error on event_id=%s attempt=%d/%d: %s",
                    event_id,
                    attempts,
                    self.max_retries,
                    exc,
                )
                if attempts > self.max_retries:
                    self._send_to_invalid_queue(
                        ch,
                        raw_text=raw_text,
                        reason=f"Retries exhausted ({self.max_retries}): {exc}",
                        event_id=event_id,
                    )
                    ch.basic_ack(delivery_tag=method.delivery_tag)
                    return "retries_exhausted"
                time.sleep(self.retry_delay_s)

            except FaultInjectionError:
                logger.error("Fault injection triggered for event_id=%s (no ACK sent)", event_id)
                raise

    def consume_one(self, timeout_s: float = 5.0) -> str | None:
        params = pika.URLParameters(self.amqp_url)
        conn = pika.BlockingConnection(params)
        ch = conn.channel()
        ch.queue_declare(queue=self.queue_name, durable=True)
        ch.queue_declare(queue=self.invalid_queue_name, durable=True)
        ch.basic_qos(prefetch_count=1)

        deadline = time.monotonic() + timeout_s
        try:
            while time.monotonic() < deadline:
                method, _props, body = ch.basic_get(queue=self.queue_name, auto_ack=False)
                if method is None:
                    time.sleep(0.1)
                    continue
                try:
                    return self.handle_delivery(ch, method, body)
                except FaultInjectionError:
                    raise
            return None
        finally:
            if conn.is_open:
                conn.close()

    def run_forever(self) -> None:
        params = pika.URLParameters(self.amqp_url)
        conn = pika.BlockingConnection(params)
        ch = conn.channel()
        ch.queue_declare(queue=self.queue_name, durable=True)
        ch.queue_declare(queue=self.invalid_queue_name, durable=True)
        ch.basic_qos(prefetch_count=1)

        def _on_message(channel, method, _properties, body):
            self.handle_delivery(channel, method, body)

        ch.basic_consume(queue=self.queue_name, on_message_callback=_on_message, auto_ack=False)
        logger.info("Consuming from queue=%s...", self.queue_name)
        try:
            ch.start_consuming()
        finally:
            if conn.is_open:
                conn.close()