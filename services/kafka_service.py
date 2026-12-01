"""Confluent integration: event producer (Schema Registry JSON Schema) + Streaming Agent results.

Producing
    Scheduling activity is published to ``employee-scheduling-events``. When Schema Registry is
    configured, values are serialized with the JSON Schema in
    ``confluent/schemas/employee-scheduling-event.schema.json`` (subject
    ``employee-scheduling-events-value``), so Confluent Cloud for Apache Flink can read the topic as a
    table. Event types: schedule_inputs_loaded, change_request_received, change_request_parsed,
    schedule_generated, coverage_gap_detected, overtime_risk_detected, schedule_exported.

Consuming
    The Flink Streaming Agent in ``confluent/flink/03_streaming_agent.sql`` writes staffing
    recommendations for every open shift to ``staffing_recommendations``; ``fetch_recommendations``
    reads them back for the current scheduling run so the dashboard can show them.

Without Kafka credentials (or if the cluster is unreachable) everything runs in local mode: events
are kept in memory and the app keeps working.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from utils.config import get_setting

log = logging.getLogger(__name__)

DEFAULT_TOPIC = "employee-scheduling-events"
DEFAULT_RECOMMENDATIONS_TOPIC = "staffing_recommendations"
SCHEMA_PATH = Path(__file__).resolve().parents[1] / "confluent" / "schemas" / "employee-scheduling-event.schema.json"

EVENT_TYPES = (
    "schedule_inputs_loaded",
    "change_request_received",
    "change_request_parsed",
    "schedule_generated",
    "coverage_gap_detected",
    "overtime_risk_detected",
    "schedule_exported",
)


@dataclass
class EventRecord:
    event_id: str
    event_type: str
    run_id: str
    timestamp: str
    payload: Dict[str, Any]
    delivery: str = "local"  # local | pending | delivered | failed: <reason>

    def to_message(self) -> Dict[str, Any]:
        """Wire format (matches the registered JSON Schema; payload is a JSON string for Flink)."""
        return {"event_id": self.event_id, "event_type": self.event_type, "run_id": self.run_id,
                "event_time": self.timestamp, "source": "shiftwise-ai",
                "payload": json.dumps(self.payload, default=str)}


def kafka_config_from_settings() -> Optional[Dict[str, str]]:
    """Build a librdkafka config from settings, or ``None`` if Kafka isn't configured."""
    bootstrap = get_setting("CONFLUENT_BOOTSTRAP_SERVERS")
    if not bootstrap:
        return None
    conf = {
        "bootstrap.servers": bootstrap,
        "client.id": "shiftwise-ai",
        "acks": "all",
        "message.timeout.ms": "15000",
        "socket.timeout.ms": "10000",
    }
    api_key, api_secret = get_setting("CONFLUENT_API_KEY"), get_setting("CONFLUENT_API_SECRET")
    if api_key and api_secret:  # Confluent Cloud
        conf.update({
            "security.protocol": get_setting("KAFKA_SECURITY_PROTOCOL", "SASL_SSL"),
            "sasl.mechanisms": "PLAIN",
            "sasl.username": api_key,
            "sasl.password": api_secret,
        })
    else:  # e.g. local docker broker
        conf["security.protocol"] = get_setting("KAFKA_SECURITY_PROTOCOL", "PLAINTEXT")
    return conf


def schema_registry_config_from_settings() -> Optional[Dict[str, str]]:
    url = get_setting("SCHEMA_REGISTRY_URL")
    if not url:
        return None
    conf = {"url": url}
    key, secret = get_setting("SCHEMA_REGISTRY_API_KEY"), get_setting("SCHEMA_REGISTRY_API_SECRET")
    if key and secret:
        conf["basic.auth.user.info"] = f"{key}:{secret}"
    return conf


def decode_registry_json(value: Optional[bytes]) -> Optional[dict]:
    """Decode a json-registry value (magic byte 0 + 4-byte schema id + JSON) or plain JSON."""
    if not value:
        return None
    raw = value[5:] if value[:1] == b"\x00" and len(value) > 5 else value
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None


@dataclass
class EventPublisher:
    topic: str = DEFAULT_TOPIC
    mode: str = "local"            # "kafka" | "local"
    status_message: str = "Local mode: Kafka not configured. Events are kept in memory."
    schema_status: str = "Schema Registry not configured: events are sent as plain JSON."
    events: List[EventRecord] = field(default_factory=list)
    _producer: Any = None
    _serializer: Any = None
    _conf: Optional[Dict[str, str]] = None

    @classmethod
    def from_settings(cls) -> "EventPublisher":
        topic = get_setting("KAFKA_TOPIC", DEFAULT_TOPIC) or DEFAULT_TOPIC
        pub = cls(topic=topic)
        conf = kafka_config_from_settings()
        if conf is None:
            return pub
        try:
            from confluent_kafka import Producer

            producer = Producer(conf)
            # Fail fast if the cluster is unreachable or credentials are wrong.
            metadata = producer.list_topics(timeout=8)
            if topic not in metadata.topics:
                pub._try_create_topic(conf)
            pub._producer, pub._conf = producer, conf
            pub.mode = "kafka"
            pub.status_message = f"Connected to Confluent Kafka. Publishing to topic '{topic}'."
        except ImportError:
            pub.status_message = "Local mode: the 'confluent-kafka' package is not installed."
            return pub
        except Exception as exc:  # KafkaException, auth/network errors…
            log.warning("Kafka unavailable, falling back to local mode: %s", exc)
            pub.status_message = f"Local mode: could not connect to Kafka ({exc}). Events are kept in memory."
            return pub
        pub._init_schema_registry()
        return pub

    def _init_schema_registry(self) -> None:
        sr_conf = schema_registry_config_from_settings()
        if sr_conf is None:
            return
        try:
            from confluent_kafka.schema_registry import SchemaRegistryClient
            from confluent_kafka.schema_registry.json_schema import JSONSerializer

            self._serializer = JSONSerializer(SCHEMA_PATH.read_text(encoding="utf-8"), SchemaRegistryClient.new_client(sr_conf),
                                              conf={"auto.register.schemas": True})
            self.schema_status = f"Schema Registry: JSON Schema registered as '{self.topic}-value'."
        except Exception as exc:
            log.warning("Schema Registry unavailable, sending plain JSON: %s", exc)
            self.schema_status = f"Schema Registry unavailable ({exc}); sending plain JSON."

    def _try_create_topic(self, conf: Dict[str, str]) -> None:
        """Best-effort topic creation (Confluent Cloud usually needs it created in the UI/CLI)."""
        try:
            from confluent_kafka.admin import AdminClient, NewTopic

            admin_conf = {k: v for k, v in conf.items() if k not in ("acks", "message.timeout.ms")}
            futures = AdminClient(admin_conf).create_topics(
                [NewTopic(self.topic, num_partitions=int(get_setting("KAFKA_TOPIC_PARTITIONS", "3") or 3),
                          replication_factor=int(get_setting("KAFKA_REPLICATION_FACTOR", "3") or 3))])
            for f in futures.values():
                f.result(timeout=10)
        except Exception as exc:
            log.info("Topic auto-creation skipped: %s", exc)

    # -- publishing -------------------------------------------------------

    def new_run_id(self) -> str:
        return uuid.uuid4().hex[:12]

    def _serialize(self, message: Dict[str, Any]) -> bytes:
        if self._serializer is not None:
            from confluent_kafka.serialization import MessageField, SerializationContext

            return self._serializer(message, SerializationContext(self.topic, MessageField.VALUE))
        return json.dumps(message).encode()

    def publish(self, event_type: str, run_id: str, payload: Dict[str, Any]) -> EventRecord:
        if event_type not in EVENT_TYPES:
            raise ValueError(f"Unknown event type: {event_type}")
        rec = EventRecord(
            event_id=uuid.uuid4().hex,
            event_type=event_type,
            run_id=run_id,
            timestamp=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            payload=payload,
        )
        self.events.append(rec)
        if self.mode == "kafka" and self._producer is not None:
            rec.delivery = "pending"

            def _on_delivery(err, msg, rec=rec):
                rec.delivery = f"failed: {err}" if err else f"delivered (partition {msg.partition()}, offset {msg.offset()})"

            try:
                self._producer.produce(
                    self.topic,
                    key=run_id.encode(),
                    value=self._serialize(rec.to_message()),
                    headers={"event_type": event_type},
                    on_delivery=_on_delivery,
                )
                self._producer.poll(0)
            except Exception as exc:  # BufferError / KafkaException / SerializationError
                rec.delivery = f"failed: {exc}"
        return rec

    def flush(self, timeout: float = 10.0) -> None:
        if self.mode == "kafka" and self._producer is not None:
            remaining = self._producer.flush(timeout)
            if remaining:
                for rec in self.events:
                    if rec.delivery == "pending":
                        rec.delivery = "failed: delivery timed out"

    def events_for_run(self, run_id: str) -> List[EventRecord]:
        return [e for e in self.events if e.run_id == run_id]

    # -- Streaming Agent results ---------------------------------------------

    def fetch_recommendations(self, run_id: str, since_ms: int, timeout: float = 8.0) -> List[dict]:
        """Read the Flink Streaming Agent's output for ``run_id`` from the recommendations topic."""
        if self.mode != "kafka" or self._conf is None:
            return []
        from confluent_kafka import Consumer, TopicPartition

        topic = get_setting("RECOMMENDATIONS_TOPIC", DEFAULT_RECOMMENDATIONS_TOPIC) or DEFAULT_RECOMMENDATIONS_TOPIC
        conf = {k: v for k, v in self._conf.items() if k not in ("acks", "message.timeout.ms")}
        conf.update({"group.id": f"shiftwise-ui-{uuid.uuid4().hex[:8]}", "enable.auto.commit": False,
                     "auto.offset.reset": "earliest"})
        consumer = Consumer(conf)
        results: Dict[str, dict] = {}
        try:
            meta = consumer.list_topics(topic, timeout=5).topics.get(topic)
            if meta is None or meta.error is not None:
                return []
            # Start from the run's start time instead of replaying the whole topic.
            parts = [TopicPartition(topic, p, since_ms) for p in meta.partitions]
            consumer.assign(consumer.offsets_for_times(parts, timeout=5))
            deadline = time.time() + timeout
            while time.time() < deadline:
                msg = consumer.poll(0.5)
                if msg is None or msg.error():
                    continue
                row = decode_registry_json(msg.value())
                if row and row.get("run_id") == run_id:
                    results[str(row.get("alert_id") or len(results))] = row
        finally:
            consumer.close()
        return list(results.values())
