"""Submit external peripheral operation requests."""

from __future__ import annotations

import argparse
import json
import ssl
import time

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pika

from app.navproxy.telemetry.telemetry_publisher import (
    RABBITMQ_HOST,
    RABBITMQ_PORT,
    RABBITMQ_VHOST,
    TELEMETRY_EXCHANGE,
    get_rabbitmq_credentials,
)

from app.navproxy.control_consumer import CONTROL_EXCHANGE


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Submit a peripheral operation request.",
    )

    parser.add_argument(
        "--flight-execution-id",
        required=True,
        type=UUID,
    )

    parser.add_argument(
        "--aircraft-peripheral-id",
        required=True,
        type=UUID,
    )

    parser.add_argument(
        "--operation",
        required=True,
    )

    return parser.parse_args()


def build_request(
    flight_execution_id: str,
    aircraft_peripheral_id: str,
    operation_name: str,
) -> dict:
    """Build an external peripheral operation request."""

    return {
        "message_type": "peripheral.operation.request",
        "flight_execution_id": flight_execution_id,
        "payload": {
            "operation_id": str(uuid4()),
            "aircraft_peripheral_id": aircraft_peripheral_id,
            "operation_name": operation_name,
            "operation_parameters": {},
            "requested_at": datetime.now(
                timezone.utc
            ).isoformat(),
        },
    }


def connect() -> pika.BlockingConnection:
    """Establish a RabbitMQ connection."""

    username, password = get_rabbitmq_credentials()

    credentials = pika.PlainCredentials(
        username,
        password,
    )

    ssl_context = ssl.create_default_context()

    parameters = pika.ConnectionParameters(
        host=RABBITMQ_HOST,
        port=RABBITMQ_PORT,
        virtual_host=RABBITMQ_VHOST,
        credentials=credentials,
        ssl_options=pika.SSLOptions(
            ssl_context,
            RABBITMQ_HOST,
        ),
        socket_timeout=5,
        blocked_connection_timeout=5,
    )

    return pika.BlockingConnection(parameters)


def create_result_queue(
    channel,
    flight_execution_id: str,
) -> str:
    """Create and bind a temporary operation result queue."""

    result = channel.queue_declare(
        queue="",
        exclusive=True,
        auto_delete=True,
    )

    queue_name = result.method.queue

    channel.queue_bind(
        exchange=TELEMETRY_EXCHANGE,
        queue=queue_name,
        routing_key=(
            f"peripheral.result.{flight_execution_id}"
        ),
    )

    return queue_name


def publish_request(
    channel,
    message: dict,
) -> None:
    """Publish a peripheral operation request."""

    channel.confirm_delivery()

    channel.basic_publish(
        exchange=CONTROL_EXCHANGE,
        routing_key=(
            f"peripheral.{message['flight_execution_id']}"
        ),
        body=json.dumps(message).encode("utf-8"),
        properties=pika.BasicProperties(
            content_type="application/json",
            delivery_mode=2,
        ),
        mandatory=True,
    )


def wait_for_result(
    channel,
    queue_name: str,
    operation_id: str,
) -> dict:
    """Wait for the corresponding operation result."""

    deadline = time.monotonic() + 60

    while time.monotonic() < deadline:
        method, properties, body = channel.basic_get(
            queue=queue_name,
            auto_ack=True,
        )

        if method is None:
            channel.connection.sleep(0.1)
            continue

        message = json.loads(body.decode("utf-8"))

        if (
            message.get("message_type")
            == "peripheral.operation.result"
            and message.get("payload", {}).get("operation_id")
            == operation_id
        ):
            return message

    raise TimeoutError(
        f"No result received for operation {operation_id}"
    )

def main() -> None:
    arguments = parse_arguments()

    flight_execution_id = str(
        arguments.flight_execution_id
    )

    message = build_request(
        flight_execution_id=flight_execution_id,
        aircraft_peripheral_id=str(
            arguments.aircraft_peripheral_id
        ),
        operation_name=arguments.operation,
    )

    connection = connect()

    try:
        channel = connection.channel()

        queue_name = create_result_queue(
            channel,
            flight_execution_id,
        )

        print("Submitting peripheral operation:")
        print(json.dumps(message, indent=4))

        publish_request(channel, message)

        result = wait_for_result(
            channel,
            queue_name,
            message["payload"]["operation_id"],
        )

        print("Peripheral operation result:")
        print(json.dumps(result, indent=4))

    finally:
        connection.close()


if __name__ == "__main__":
    main()


