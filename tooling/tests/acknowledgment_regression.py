"""Regression tests for peripheral acknowledgment correlation."""

import unittest

from unittest.mock import Mock

from app.navproxy.peripheral.acknowledgment import (
    AcknowledgmentCorrelationKey,
    AcknowledgmentCorrelationRegistry,
    resolve_acknowledgment_key,
)


class AcknowledgmentCorrelationRegressionTests(unittest.TestCase):

    def setUp(self):
        self.registry = AcknowledgmentCorrelationRegistry()

        self.key = AcknowledgmentCorrelationKey(
            target_system=1,
            target_component=1,
            command_id=181,
        )

    def test_initially_unoccupied(self):
        self.assertIsNone(
            self.registry.get_owner(self.key)
        )

        self.assertFalse(
            self.registry.is_quarantined(self.key)
        )

    def test_acquire_ownership(self):
        self.assertTrue(
            self.registry.acquire(self.key, "operation-1")
        )

        owner = self.registry.get_owner(self.key)

        self.assertEqual(owner.operation_id, "operation-1")
        self.assertFalse(owner.quarantined)

    def test_duplicate_acquisition_rejected(self):
        self.assertTrue(
            self.registry.acquire(self.key, "operation-1")
        )

        self.assertFalse(
            self.registry.acquire(self.key, "operation-2")
        )

        self.assertEqual(
            self.registry.get_owner(self.key).operation_id,
            "operation-1",
        )

    def test_release_ownership(self):
        self.registry.acquire(self.key, "operation-1")

        self.assertTrue(
            self.registry.release(self.key, "operation-1")
        )

        self.assertIsNone(
            self.registry.get_owner(self.key)
        )

        self.assertTrue(
            self.registry.acquire(self.key, "operation-2")
        )

    def test_release_by_non_owner_rejected(self):
        self.registry.acquire(self.key, "operation-1")

        self.assertFalse(
            self.registry.release(self.key, "operation-2")
        )

        self.assertEqual(
            self.registry.get_owner(self.key).operation_id,
            "operation-1",
        )

    def test_release_unoccupied_key_rejected(self):
        self.assertFalse(
            self.registry.release(self.key, "operation-1")
        )

    def test_quarantine_retains_ownership(self):
        self.registry.acquire(self.key, "operation-1")

        self.assertTrue(
            self.registry.quarantine(self.key, "operation-1")
        )

        owner = self.registry.get_owner(self.key)

        self.assertEqual(owner.operation_id, "operation-1")
        self.assertTrue(owner.quarantined)

        self.assertTrue(
            self.registry.is_quarantined(self.key)
        )

    def test_quarantine_by_non_owner_rejected(self):
        self.registry.acquire(self.key, "operation-1")

        self.assertFalse(
            self.registry.quarantine(self.key, "operation-2")
        )

        self.assertFalse(
            self.registry.is_quarantined(self.key)
        )

    def test_quarantine_unoccupied_key_rejected(self):
        self.assertFalse(
            self.registry.quarantine(self.key, "operation-1")
        )

    def test_quarantined_key_cannot_be_released(self):
        self.registry.acquire(self.key, "operation-1")
        self.registry.quarantine(self.key, "operation-1")

        self.assertFalse(
            self.registry.release(self.key, "operation-1")
        )

        self.assertTrue(
            self.registry.is_quarantined(self.key)
        )

    def test_quarantined_key_cannot_be_acquired(self):
        self.registry.acquire(self.key, "operation-1")
        self.registry.quarantine(self.key, "operation-1")

        self.assertFalse(
            self.registry.acquire(self.key, "operation-2")
        )

    def test_independent_correlation_keys(self):
        self.registry.acquire(self.key, "operation-1")
        self.registry.quarantine(self.key, "operation-1")

        independent_keys = (
            AcknowledgmentCorrelationKey(2, 1, 181),
            AcknowledgmentCorrelationKey(1, 2, 181),
            AcknowledgmentCorrelationKey(1, 1, 182),
        )

        for index, key in enumerate(independent_keys):
            with self.subTest(key=key):
                operation_id = f"independent-{index}"

                self.assertTrue(
                    self.registry.acquire(key, operation_id)
                )

                self.assertFalse(
                    self.registry.is_quarantined(key)
                )

                self.assertTrue(
                    self.registry.release(key, operation_id)
                )

        self.assertTrue(
            self.registry.is_quarantined(self.key)
        )


class AcknowledgmentIdentityRegressionTests(unittest.TestCase):

    def test_mavlink1_acknowledgment_rejected(self):
        message = self.build_acknowledgment()

        message.get_msgbuf.return_value = bytes([0xFE])

        self.assertIsNone(
            resolve_acknowledgment_key(
                message,
                source_system=255,
                source_component=191,
            )
        )

    def test_empty_message_buffer_rejected(self):
        message = self.build_acknowledgment()

        message.get_msgbuf.return_value = b""

        self.assertIsNone(
            resolve_acknowledgment_key(
                message,
                source_system=255,
                source_component=191,
            )
        )

    def build_acknowledgment(self):
        message = Mock()

        message.get_type.return_value = "COMMAND_ACK"
        message.get_msgbuf.return_value = bytes([0xFD])
        message.get_srcSystem.return_value = 1
        message.get_srcComponent.return_value = 1

        message.target_system = 255
        message.target_component = 191
        message.command = 181

        return message

    def resolve_key(self, message):
        return resolve_acknowledgment_key(
            message,
            source_system=255,
            source_component=191,
        )

    def test_valid_acknowledgment(self):
        message = self.build_acknowledgment()

        self.assertEqual(
            self.resolve_key(message),
            AcknowledgmentCorrelationKey(1, 1, 181),
        )

    def test_non_acknowledgment_message_rejected(self):
        message = self.build_acknowledgment()
        message.get_type.return_value = "HEARTBEAT"

        self.assertIsNone(self.resolve_key(message))

    def test_incorrect_target_system_rejected(self):
        message = self.build_acknowledgment()
        message.target_system = 254

        self.assertIsNone(self.resolve_key(message))

    def test_incorrect_target_component_rejected(self):
        message = self.build_acknowledgment()
        message.target_component = 190

        self.assertIsNone(self.resolve_key(message))

    def test_zero_target_system_rejected(self):
        message = self.build_acknowledgment()
        message.target_system = 0

        self.assertIsNone(self.resolve_key(message))

    def test_zero_target_component_rejected(self):
        message = self.build_acknowledgment()
        message.target_component = 0

        self.assertIsNone(self.resolve_key(message))

    def test_missing_target_system_rejected(self):
        message = self.build_acknowledgment()
        del message.target_system

        self.assertIsNone(self.resolve_key(message))

    def test_missing_target_component_rejected(self):
        message = self.build_acknowledgment()
        del message.target_component

        self.assertIsNone(self.resolve_key(message))

    def test_zero_local_identity_rejected(self):
        for system, component in (
            (0, 191),
            (255, 0),
            (0, 0),
        ):
            with self.subTest(
                system=system,
                component=component,
            ):
                message = self.build_acknowledgment()
                message.target_system = system
                message.target_component = component

                self.assertIsNone(
                    resolve_acknowledgment_key(
                        message,
                        source_system=system,
                        source_component=component,
                    )
                )

    def test_incorrect_origin_has_no_owner(self):
        registry = AcknowledgmentCorrelationRegistry()

        registry.acquire(
            AcknowledgmentCorrelationKey(1, 1, 181),
            "operation-1",
        )

        for system, component, command in (
            (2, 1, 181),
            (1, 2, 181),
            (1, 1, 182),
        ):
            with self.subTest(
                system=system,
                component=component,
                command=command,
            ):
                message = self.build_acknowledgment()

                message.get_srcSystem.return_value = system
                message.get_srcComponent.return_value = component
                message.command = command

                key = self.resolve_key(message)

                self.assertIsNotNone(key)
                self.assertIsNone(registry.get_owner(key))

    def test_late_acknowledgment_retains_original_owner(self):
        registry = AcknowledgmentCorrelationRegistry()
        key = AcknowledgmentCorrelationKey(1, 1, 181)

        registry.acquire(key, "operation-1")
        registry.quarantine(key, "operation-1")

        message = self.build_acknowledgment()
        resolved_key = self.resolve_key(message)

        owner = registry.get_owner(resolved_key)

        self.assertEqual(owner.operation_id, "operation-1")
        self.assertTrue(owner.quarantined)

        self.assertFalse(
            registry.release(resolved_key, "operation-1")
        )

        self.assertFalse(
            registry.acquire(resolved_key, "operation-2")
        )


