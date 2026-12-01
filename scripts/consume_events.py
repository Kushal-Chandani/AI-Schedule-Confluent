"""Tail the scheduling event topic to verify the Kafka integration.

    python scripts/consume_events.py            # read new events
    python scripts/consume_events.py --from-beginning
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.kafka_service import DEFAULT_TOPIC, decode_registry_json, kafka_config_from_settings  # noqa: E402
from utils.config import get_setting  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--from-beginning", action="store_true")
    args = parser.parse_args()

    conf = kafka_config_from_settings()
    if conf is None:
        sys.exit("Kafka is not configured. Set CONFLUENT_BOOTSTRAP_SERVERS (and API key/secret) in .env")
    from confluent_kafka import Consumer

    for k in ("acks", "message.timeout.ms"):
        conf.pop(k, None)
    conf.update({"group.id": f"shiftwise-cli-{uuid.uuid4().hex[:6]}",
                 "auto.offset.reset": "earliest" if args.from_beginning else "latest"})
    topic = get_setting("KAFKA_TOPIC", DEFAULT_TOPIC)
    consumer = Consumer(conf)
    consumer.subscribe([topic])
    print(f"Listening on '{topic}'… (Ctrl+C to stop)")
    try:
        while True:
            msg = consumer.poll(1.0)
            if msg is None:
                continue
            if msg.error():
                print("Error:", msg.error())
                continue
            event = decode_registry_json(msg.value()) or {}
            print(f"[{event.get('event_time')}] {event.get('event_type', '?'):<26} run={event.get('run_id')} "
                  f"{str(event.get('payload'))[:160]}")
    except KeyboardInterrupt:
        pass
    finally:
        consumer.close()


if __name__ == "__main__":
    main()
