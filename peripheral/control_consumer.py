"""Independent RabbitMQ consumer for peripheral control messages."""

from __future__ import annotations

import ssl

import pika

import json

from app.navproxy.telemetry.telemetry_publisher import (
    RABBITMQ_HOST,
    RABBITMQ_PORT,
    RABBITMQ_VHOST,
    get_rabbitmq_credentials,
    TELEMETRY_EXCHANGE,
)

from app.navproxy.control_consumer import CONTROL_EXCHANGE


class PeripheralControlConsumer:
    """Receive peripheral requests for one Flight Execution."""

    def __init__(self, flight_execution_id: str) -> None:
        self.flight_execution_id = str(flight_execution_id)

        self.routing_key = (
            f"peripheral.{self.flight_execution_id}"
        )

        self.result_routing_key = (
            f"peripheral.result.{self.flight_execution_id}"
        )

        self.queue_name = (
            f"dronenav.peripheral.{self.flight_execution_id}"
        )

        self._connection = None
        self._channel = None


    def connect(self) -> None:
        """Establish the independent RabbitMQ connection."""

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
        )

        self._connection = pika.BlockingConnection(parameters)

        try:
            self._channel = self._connection.channel()

            self._channel.queue_declare(
                queue=self.queue_name,
                durable=True,
                arguments={
                    "x-expires": 86400000,
                },
            )

            self._channel.queue_bind(
                exchange=CONTROL_EXCHANGE,
                queue=self.queue_name,
                routing_key=self.routing_key,
            )

        except Exception:
            self.close()
            raise


    def receive(self):
        """Retrieve one pending peripheral control message."""

        self._connection.process_data_events(time_limit=0)

        return self._channel.basic_get(
            queue=self.queue_name,
            auto_ack=False,
        )


    def acknowledge(self, delivery_tag: int) -> None:
        """Acknowledge a processed request."""

        self._channel.basic_ack(
            delivery_tag=delivery_tag,
        )


    def reject(
        self,
        delivery_tag: int,
        requeue: bool = False,
    ) -> None:
        """Reject a peripheral control message."""

        self._channel.basic_reject(
            delivery_tag=delivery_tag,
            requeue=requeue,
        )


    def publish_result(
        self,
        message: dict,
    ) -> None:
        """Publish a peripheral operation result."""

        self._channel.basic_publish(
            exchange=TELEMETRY_EXCHANGE,
            routing_key=self.result_routing_key,
            body=json.dumps(message).encode("utf-8"),
            properties=pika.BasicProperties(
                content_type="application/json",
                delivery_mode=2,
            ),
        )


    def close(self) -> None:
        """Close the independent RabbitMQ connection."""

        try:
            if (
                self._connection is not None
                and self._connection.is_open
            ):
                self._connection.close()

        finally:
            self._channel = None
            self._connection = None


