from __future__ import annotations

import json
import os
import ssl
from datetime import datetime, timezone
from typing import Any

import pika

import logging

from app.navproxy.simulator import TelemetryReading

LOGGER = logging.getLogger(__name__)

RABBITMQ_HOST = "rabbitmq.dronenav.org"
RABBITMQ_PORT = 5671
RABBITMQ_VHOST = "prototype"

TELEMETRY_EXCHANGE = "dronenav.telemetry"
TELEMETRY_ROUTING_KEY = "telemetry.raw"
TURN_OBSERVATION_ROUTING_KEY = "turn.observation"

RMS_EXCHANGE = "dronenav.rms"
RMS_ROUTING_KEY = "navproxy.runtime"


def get_rabbitmq_credentials() -> tuple[str, str]:
    username = os.environ.get("TELEMETRY_USER")
    password = os.environ.get("TELEMETRY_PASSWORD")

    if not username:
        raise RuntimeError("TELEMETRY_USER environment variable is not set")

    if not password:
        raise RuntimeError("TELEMETRY_PASSWORD environment variable is not set")

    return username, password


def build_telemetry_message(
    *,
    flight_execution_id: str,
    flight_id: str,
    telemetry: TelemetryReading,
    active_operational_element: str,
    active_route_segment_index: int,
) -> dict[str, Any]:
    """Build one scheduled-flight telemetry message."""

    return {
        "flight_execution_id": flight_execution_id,
        "flight_id": flight_id,
        "observed_at": telemetry.observed_at.isoformat(),
        "latitude": telemetry.latitude,
        "longitude": telemetry.longitude,
        "relative_altitude_ft": telemetry.relative_altitude_ft,
        "absolute_altitude_ft": telemetry.absolute_altitude_ft,
        "ground_speed_ft_s": telemetry.ground_speed_ft_s,
        "roll_degrees": telemetry.roll_degrees,
        "pitch_degrees": telemetry.pitch_degrees,
        "yaw_degrees": telemetry.yaw_degrees,
        "armed": telemetry.armed,
        "heartbeat_active": telemetry.heartbeat_active,
        "mission_sequence": telemetry.mission_sequence,
        "active_operational_element": active_operational_element,
        "active_route_segment_index": active_route_segment_index,
        "battery_percent": telemetry.battery_percent,
        "energy_health": telemetry.energy_health,
        "navigation_health": telemetry.navigation_health,
        "vehicle_health": telemetry.vehicle_health,
    }


def build_turn_observation_message(
    *,
    flight_execution_id: str,
    observation: dict[str, Any],
) -> dict[str, Any]:
    """Build one turn observation message."""

    return {
        **observation,
        "flight_execution_id": flight_execution_id,
        "observed_at": observation["observed_at"].isoformat(),
    }


def build_runtime_message(
    *,
    flight_execution_id: str,
    flight_id: str,
    navproxy_stage: str,
    event_type: str,
    event_status: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one NAVProxy runtime event message."""

    return {
        "flight_execution_id": flight_execution_id,
        "flight_id": flight_id,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "navproxy_stage": navproxy_stage,
        "event_type": event_type,
        "event_status": event_status,
        "message": message,
        "details": details if details is not None else {},
    }


class TelemetryPublisher:
    """Publish telemetry and runtime events over one RabbitMQ connection."""

    def __init__(self) -> None:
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

        self._connection = pika.BlockingConnection(parameters)
        self._channel = self._connection.channel()
        self._aviator_id: str | None = None
        self._identity_resolved = False
        self._pending_runtime_messages: list[dict[str, Any]] = []


    def set_aviator_identity(
        self,
        aviator_id: str | None,
    ) -> None:
        """Establish Aviator identity and flush pending runtime events."""

        if self._identity_resolved:
            return

        if isinstance(aviator_id, str) and aviator_id.strip():
            self._aviator_id = aviator_id
        else:
            LOGGER.warning(
                "RMS Aviator identity unavailable; "
                "messages restricted to installation monitoring."
            )

        self._identity_resolved = True

        pending_messages = self._pending_runtime_messages
        self._pending_runtime_messages = []

        for runtime_message in pending_messages:
            self._publish_runtime_message(runtime_message)


    def publish(
        self,
        *,
        flight_execution_id: str,
        flight_id: str,
        telemetry: TelemetryReading,
        active_operational_element: str,
        active_route_segment_index: int,
    ) -> None:
        """Publish one telemetry reading."""

        message = build_telemetry_message(
            flight_execution_id=flight_execution_id,
            flight_id=flight_id,
            telemetry=telemetry,
            active_operational_element=active_operational_element,
            active_route_segment_index=active_route_segment_index,
        )

        headers = {}

        if self._aviator_id is not None:
            message["aviator_id"] = self._aviator_id
            headers["x-stream-filter-value"] = self._aviator_id

        self._channel.basic_publish(
            exchange=TELEMETRY_EXCHANGE,
            routing_key=TELEMETRY_ROUTING_KEY,
            body=json.dumps(message).encode("utf-8"),
            properties=pika.BasicProperties(
                content_type="application/json",
                delivery_mode=2,
                headers=headers,
            ),
        )

    def publish_turn_observation(
        self,
        *,
        flight_execution_id: str,
        observation: dict[str, Any],
    ) -> None:
        """Publish one turn observation."""

        message = build_turn_observation_message(
            flight_execution_id=flight_execution_id,
            observation=observation,
        )

        self._channel.basic_publish(
            exchange=TELEMETRY_EXCHANGE,
            routing_key=TURN_OBSERVATION_ROUTING_KEY,
            body=json.dumps(message).encode("utf-8"),
            properties=pika.BasicProperties(
                content_type="application/json",
                delivery_mode=2,
            ),
        )

    def publish_runtime(
        self,
        *,
        flight_execution_id: str,
        flight_id: str,
        navproxy_stage: str,
        event_type: str,
        event_status: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Publish or buffer one NAVProxy runtime event."""

        try:
            runtime_message = build_runtime_message(
                flight_execution_id=flight_execution_id,
                flight_id=flight_id,
                navproxy_stage=navproxy_stage,
                event_type=event_type,
                event_status=event_status,
                message=message,
                details=details,
            )

            if not self._identity_resolved:
                self._pending_runtime_messages.append(
                    runtime_message
                )
                return

            self._publish_runtime_message(runtime_message)

        except Exception:
            LOGGER.exception(
                "RMS runtime message preparation failed: "
                "execution=%s event=%s status=%s",
                flight_execution_id,
                event_type,
                event_status,
            )

    def _publish_runtime_message(
        self,
        runtime_message: dict[str, Any],
    ) -> None:
        """Publish a prepared NAVProxy runtime event."""

        try:
            headers = {}

            if self._aviator_id is not None:
                runtime_message["aviator_id"] = self._aviator_id
                headers["x-stream-filter-value"] = self._aviator_id

            self._channel.basic_publish(
                exchange=RMS_EXCHANGE,
                routing_key=RMS_ROUTING_KEY,
                body=json.dumps(runtime_message).encode("utf-8"),
                properties=pika.BasicProperties(
                    content_type="application/json",
                    delivery_mode=1,
                    headers=headers,
                ),
            )

        except Exception:
            LOGGER.exception(
                "RMS publishing failed: execution=%s event=%s status=%s",
                runtime_message.get("flight_execution_id"),
                runtime_message.get("event_type"),
                runtime_message.get("event_status"),
            )

    def close(self) -> None:
        """Flush unresolved runtime events and close RabbitMQ."""

        try:
            if not self._identity_resolved:
                self.set_aviator_identity(None)
        finally:
            if self._connection.is_open:
                self._connection.close()
