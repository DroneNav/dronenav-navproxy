"""Regression tests for peripheral operation messages."""

import json
import unittest

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.navproxy.peripheral.message_handler import (
    parse_operation_request,
)


class PeripheralMessageRegressionTests(unittest.TestCase):

    def setUp(self):
        self.flight_execution_id = str(uuid4())
        self.operation_id = str(uuid4())
        self.peripheral_id = str(uuid4())

        now = datetime.now(timezone.utc)

        self.message = {
            "message_type": "peripheral.operation.request",
            "flight_execution_id": self.flight_execution_id,
            "payload": {
                "operation_id": self.operation_id,
                "aircraft_peripheral_id": self.peripheral_id,
                "operation_name": "activate",
                "operation_parameters": {},
                "requested_at": now.isoformat(),
                "expires_at": (
                    now + timedelta(seconds=60)
                ).isoformat(),
            },
        }


    def parse(self):
        return parse_operation_request(
            json.dumps(self.message).encode("utf-8"),
            self.flight_execution_id,
        )


    def test_valid_request(self):
        request = self.parse()

        self.assertEqual(
            request["operation_id"],
            self.operation_id,
        )

        self.assertEqual(
            request["aircraft_peripheral_id"],
            self.peripheral_id,
        )

        self.assertEqual(
            request["operation_name"],
            "activate",
        )

        self.assertEqual(
            request["operation_parameters"],
            {},
        )


    def test_invalid_message_type(self):
        self.message["message_type"] = "invalid"

        with self.assertRaises(ValueError):
            self.parse()


    def test_wrong_flight_execution(self):
        self.message["flight_execution_id"] = str(uuid4())

        with self.assertRaises(ValueError):
            self.parse()


    def test_invalid_operation_id(self):
        self.message["payload"]["operation_id"] = "invalid"

        with self.assertRaises(ValueError):
            self.parse()


    def test_invalid_peripheral_id(self):
        self.message["payload"][
            "aircraft_peripheral_id"
        ] = "invalid"

        with self.assertRaises(ValueError):
            self.parse()


    def test_invalid_operation_name(self):
        self.message["payload"]["operation_name"] = ""

        with self.assertRaises(ValueError):
            self.parse()


    def test_invalid_operation_parameters(self):
        self.message["payload"]["operation_parameters"] = []

        with self.assertRaises(ValueError):
            self.parse()


    def test_expired_request(self):
        now = datetime.now(timezone.utc)

        self.message["payload"]["requested_at"] = (
            now - timedelta(seconds=120)
        ).isoformat()

        self.message["payload"]["expires_at"] = (
            now - timedelta(seconds=60)
        ).isoformat()

        with self.assertRaisesRegex(ValueError, "expired"):
            self.parse()


    def test_invalid_expiration(self):
        self.message["payload"]["expires_at"] = (
            self.message["payload"]["requested_at"]
        )

        with self.assertRaises(ValueError):
            self.parse()


    def test_timestamp_without_timezone(self):
        self.message["payload"]["requested_at"] = (
            datetime.now().isoformat()
        )

        with self.assertRaises(ValueError):
            self.parse()


    def test_invalid_json(self):
        with self.assertRaises(ValueError):
            parse_operation_request(
                b"invalid JSON",
                self.flight_execution_id,
            )


    def test_missing_required_fields(self):
        payload = self.message["payload"]

        for field in tuple(payload):
            with self.subTest(field=field):
                original = payload.pop(field)

                try:
                    with self.assertRaises(ValueError):
                        self.parse()
                finally:
                    payload[field] = original


    def test_invalid_uuid_types(self):
        payload = self.message["payload"]

        for field in (
            "operation_id",
            "aircraft_peripheral_id",
        ):
            original = payload[field]

            try:
                for value in (None, 123, [], {}):
                    with self.subTest(
                        field=field,
                        value=value,
                    ):
                        payload[field] = value

                        with self.assertRaises(ValueError):
                            self.parse()
            finally:
                payload[field] = original

