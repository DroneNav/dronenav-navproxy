from __future__ import annotations

import json
import logging
import ssl
from collections.abc import Iterator
from typing import Any

import pika

from app.navproxy.telemetry.telemetry_publisher import (
  RABBITMQ_HOST,
  RABBITMQ_PORT,
  RABBITMQ_VHOST,
  get_rabbitmq_credentials,
)


subscriber_logger = logging.getLogger(
  "app.navproxy.rms.subscriber"
)

RMS_STREAM = "dronenav.rms.stream"


def subscribe(
  flight_execution_id: str,
) -> Iterator[dict[str, Any] | None]:
  """Yield retained and live messages for one Flight Execution."""

  if (
    not isinstance(flight_execution_id, str)
    or not flight_execution_id.strip()
  ):
    raise ValueError("RMS subscription requires flight_execution_id")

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
    heartbeat=60,
  )

  connection = pika.BlockingConnection(parameters)

  try:
    channel = connection.channel()
    channel.basic_qos(prefetch_count=10)

    subscriber_logger.info(
      "RMS subscription opened: flight_execution_id=%s",
      flight_execution_id,
    )

    try:
      for method, properties, body in channel.consume(
        queue=RMS_STREAM,
        auto_ack=False,
        inactivity_timeout=5.0,
        arguments={
          "x-stream-offset": "first",
          "x-stream-filter": flight_execution_id,
        },
      ):
        if method is None:
          yield None
          continue

        try:
          message = json.loads(body.decode("utf-8"))

          if not isinstance(message, dict):
            raise ValueError("RMS message must be a JSON object")

        except (ValueError, UnicodeError):
          subscriber_logger.warning(
            "Invalid RMS message received"
          )
          channel.basic_ack(method.delivery_tag)
          continue

        channel.basic_ack(method.delivery_tag)

        if message.get("flight_execution_id") != flight_execution_id:
          continue

        yield message

    finally:
      if channel.is_open:
        channel.cancel()

  finally:
    if connection.is_open:
      connection.close()

    subscriber_logger.info(
      "RMS subscription closed: flight_execution_id=%s",
      flight_execution_id,
    )
