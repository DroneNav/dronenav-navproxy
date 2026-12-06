"""Regression tests for peripheral discovery and verification."""

from __future__ import annotations

import unittest

from copy import deepcopy
from datetime import datetime, timezone, timedelta
from unittest.mock import Mock, patch
from time import monotonic, sleep

from pymavlink import mavutil

from app.navproxy.peripheral.configuration_loader import (
    build_registry_entry,
)

from app.navproxy.peripheral.discovery import (
    PeripheralEvidenceState,
    process_message_evidence,
    expire_message_evidence,
    process_communication_available,
    process_communication_unavailable,
)

from app.navproxy.peripheral.message_evidence import (
    matches_message_evidence,
)

from app.navproxy.peripheral.peripheral_constants import (
    ConfigurationStatus,
    AvailabilityStatus,
    VerificationStatus,
    ManagerState,
    CommunicationState,
)

from app.navproxy.peripheral.manager import (
    PeripheralManager,
)

from app.navproxy.peripheral.models import (
    PeripheralCommunicationConfiguration,
)


class MessageEvidenceRegressionTests(unittest.TestCase):

    def setUp(self):
        self.message = Mock()

        self.message.get_type.return_value = "TEST_STATUS"

        self.message.to_dict.return_value = {
            "instance": 2,
            "state": 1,
        }

        self.evidence = {
            "message_type": "TEST_STATUS",
            "match": {
                "instance": {
                    "source": "installation",
                    "parameter": "instance_number",
                },
                "state": {
                    "source": "constant",
                    "value": 1,
                },
            },
        }

        self.installation_parameters = {
            "instance_number": 2,
        }

    def matches(self):
        return matches_message_evidence(
            message=self.message,
            evidence=self.evidence,
            installation_parameters=self.installation_parameters,
        )

    def test_matching_evidence(self):
        self.assertTrue(self.matches())

    def test_incorrect_message_type(self):
        self.message.get_type.return_value = "OTHER_STATUS"

        self.assertFalse(self.matches())

    def test_incorrect_constant_value(self):
        self.message.to_dict.return_value["state"] = 0

        self.assertFalse(self.matches())

    def test_incorrect_installation_parameter(self):
        self.installation_parameters["instance_number"] = 3

        self.assertFalse(self.matches())

    def test_missing_message_field(self):
        del self.message.to_dict.return_value["state"]

        self.assertFalse(self.matches())

    def test_operation_parameter_matching(self):
        self.evidence["match"]["state"] = {
            "source": "operation",
            "parameter": "requested_state",
        }

        for requested_state, expected in (
            (1, True),
            (0, False),
        ):
            with self.subTest(requested_state=requested_state):
                self.assertEqual(
                    matches_message_evidence(
                        message=self.message,
                        evidence=self.evidence,
                        installation_parameters=(
                            self.installation_parameters
                        ),
                        operation_parameters={
                            "requested_state": requested_state,
                        },
                    ),
                    expected,
                )

    def test_missing_operation_parameters(self):
        self.evidence["match"]["state"] = {
            "source": "operation",
            "parameter": "requested_state",
        }

        self.assertFalse(self.matches())


class PeripheralDiscoveryRegressionTests(unittest.TestCase):

    def setUp(self):
        self.observed_at = datetime.now(timezone.utc)
        self.observed_monotonic = 100.0

        self.evidence_state = PeripheralEvidenceState()

        self.record = {
            "aircraft_peripheral_id": "test-peripheral",
            "aircraft_id": "test-aircraft",
            "peripheral_name": "Test Relay",
            "profile_id": "generic_relay",
            "profile_version": "1.0.0",
            "installation_parameters": {
                "relay_number": 0,
            },
            "safety_critical": False,
            "operational_status": "active",
        }

        self.profile = {
            "installation_parameters": {
                "relay_number": {
                    "type": "integer",
                    "required": True,
                    "minimum": 0,
                },
            },
            "discovery": {
                "mechanism": "message",
                "maximum_age_seconds": 10,
                "evidence": {
                    "message_type": "TEST_DISCOVERY",
                    "match": {
                        "instance": {
                            "source": "installation",
                            "parameter": "relay_number",
                        },
                    },
                },
            },
            "verification": {
                "mechanism": "message",
                "maximum_age_seconds": 5,
                "evidence": {
                    "message_type": "TEST_VERIFICATION",
                    "match": {
                        "instance": {
                            "source": "installation",
                            "parameter": "relay_number",
                        },
                        "verified": {
                            "source": "constant",
                            "value": 1,
                        },
                    },
                },
            },
        }

    def build_entry(self):
        with patch(
            "app.navproxy.peripheral.configuration_loader."
            "get_peripheral_profile",
            return_value=deepcopy(self.profile),
        ):
            return build_registry_entry(
                deepcopy(self.record)
            )

    def build_message(self, message_type, **fields):
        message = Mock()

        message.get_type.return_value = message_type
        message.to_dict.return_value = fields

        return message

    def observe(self, entry, message, elapsed=0):
        process_message_evidence(
            entry=entry,
            evidence_state=self.evidence_state,
            message=message,
            observed_monotonic=(
                self.observed_monotonic + elapsed
            ),
            observed_at=(
                self.observed_at
                + timedelta(seconds=elapsed)
            ),
        )

    def expire(self, entry, elapsed):
        expire_message_evidence(
            entry=entry,
            evidence_state=self.evidence_state,
            current_monotonic=(
                self.observed_monotonic + elapsed
            ),
            observed_at=(
                self.observed_at
                + timedelta(seconds=elapsed)
            ),
        )

    def test_initial_status(self):
        entry = self.build_entry()

        self.assertEqual(
            entry.runtime_status.configuration_status,
            ConfigurationStatus.CONFIGURED,
        )

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.UNKNOWN,
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.UNKNOWN,
        )

    def test_message_discovery(self):
        entry = self.build_entry()

        self.observe(
            entry,
            self.build_message(
                "TEST_DISCOVERY",
                instance=0,
            ),
        )

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.AVAILABLE,
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.UNKNOWN,
        )

        self.assertEqual(
            entry.runtime_status.last_discovery_evidence_at,
            self.observed_at,
        )

    def test_message_verification(self):
        entry = self.build_entry()

        self.observe(
            entry,
            self.build_message(
                "TEST_VERIFICATION",
                instance=0,
                verified=1,
            ),
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.VERIFIED,
        )

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.UNKNOWN,
        )

        self.assertEqual(
            entry.runtime_status.last_verification_evidence_at,
            self.observed_at,
        )

    def test_incorrect_installation_evidence(self):
        entry = self.build_entry()

        self.observe(
            entry,
            self.build_message(
                "TEST_DISCOVERY",
                instance=1,
            ),
        )

        self.observe(
            entry,
            self.build_message(
                "TEST_VERIFICATION",
                instance=1,
                verified=1,
            ),
        )

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.UNKNOWN,
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.UNKNOWN,
        )

        self.assertIsNone(
            entry.runtime_status.last_discovery_evidence_at
        )

        self.assertIsNone(
            entry.runtime_status.last_verification_evidence_at
        )

    def test_incorrect_verification_evidence(self):
        entry = self.build_entry()

        self.observe(
            entry,
            self.build_message(
                "TEST_VERIFICATION",
                instance=0,
                verified=0,
            ),
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.UNKNOWN,
        )

        self.assertIsNone(
            entry.runtime_status.last_verification_evidence_at
        )


    def test_no_initial_evidence_expiration(self):
        entry = self.build_entry()

        self.expire(entry, elapsed=100)

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.UNKNOWN,
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.UNKNOWN,
        )

    def test_independent_evidence_expiration(self):
        entry = self.build_entry()

        self.observe(
            entry,
            self.build_message(
                "TEST_DISCOVERY",
                instance=0,
            ),
        )

        self.observe(
            entry,
            self.build_message(
                "TEST_VERIFICATION",
                instance=0,
                verified=1,
            ),
        )

        self.expire(entry, elapsed=4.9)

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.AVAILABLE,
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.VERIFIED,
        )

        self.expire(entry, elapsed=5)

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.AVAILABLE,
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.UNVERIFIED,
        )

        self.expire(entry, elapsed=10)

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.UNAVAILABLE,
        )

        self.assertEqual(
            entry.runtime_status.last_discovery_evidence_at,
            self.observed_at,
        )

        self.assertEqual(
            entry.runtime_status.last_verification_evidence_at,
            self.observed_at,
        )

    def test_evidence_refresh(self):
        entry = self.build_entry()

        message = self.build_message(
            "TEST_DISCOVERY",
            instance=0,
        )

        self.observe(entry, message)

        initial_status_change = (
            entry.runtime_status.last_status_change_at
        )

        self.observe(entry, message, elapsed=8)

        self.assertEqual(
            entry.runtime_status.last_discovery_evidence_at,
            self.observed_at + timedelta(seconds=8),
        )

        self.assertEqual(
            entry.runtime_status.last_status_change_at,
            initial_status_change,
        )

        self.expire(entry, elapsed=10)

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.AVAILABLE,
        )

        self.expire(entry, elapsed=18)

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.UNAVAILABLE,
        )

    def test_expired_evidence_recovery(self):
        entry = self.build_entry()

        message = self.build_message(
            "TEST_VERIFICATION",
            instance=0,
            verified=1,
        )

        self.observe(entry, message)

        self.expire(entry, elapsed=5)

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.UNVERIFIED,
        )

        self.observe(entry, message, elapsed=6)

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.VERIFIED,
        )

        self.assertEqual(
            entry.runtime_status.last_status_change_at,
            self.observed_at + timedelta(seconds=6),
        )

    def test_repeated_expiration_preserves_status_timestamp(self):
        entry = self.build_entry()

        self.observe(
            entry,
            self.build_message(
                "TEST_DISCOVERY",
                instance=0,
            ),
        )

        self.expire(entry, elapsed=10)

        status_change = (
            entry.runtime_status.last_status_change_at
        )

        self.expire(entry, elapsed=20)

        self.assertEqual(
            entry.runtime_status.last_status_change_at,
            status_change,
        )


    def test_communication_interface_discovery(self):
        self.profile["discovery"] = {
            "mechanism": "communication_interface",
        }

        self.profile["verification"] = {
            "mechanism": "none",
        }

        entry = self.build_entry()

        process_communication_available(
            entry=entry,
            evidence_state=self.evidence_state,
            observed_monotonic=self.observed_monotonic,
            observed_at=self.observed_at,
        )

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.AVAILABLE,
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.NOT_SUPPORTED,
        )

        self.assertEqual(
            entry.runtime_status.last_discovery_evidence_at,
            self.observed_at,
        )

        self.expire(entry, elapsed=100)

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.AVAILABLE,
        )

    def test_communication_does_not_replace_message_evidence(self):
        entry = self.build_entry()

        process_communication_available(
            entry=entry,
            evidence_state=self.evidence_state,
            observed_monotonic=self.observed_monotonic,
            observed_at=self.observed_at,
        )

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.UNKNOWN,
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.UNKNOWN,
        )

    def test_communication_loss_invalidates_evidence(self):
        entry = self.build_entry()

        self.observe(
            entry,
            self.build_message(
                "TEST_DISCOVERY",
                instance=0,
            ),
        )

        self.observe(
            entry,
            self.build_message(
                "TEST_VERIFICATION",
                instance=0,
                verified=1,
            ),
        )

        loss_at = self.observed_at + timedelta(seconds=2)

        process_communication_unavailable(
            entry=entry,
            evidence_state=self.evidence_state,
            observed_at=loss_at,
        )

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.UNAVAILABLE,
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.UNVERIFIED,
        )

        self.assertIsNone(
            self.evidence_state.last_discovery_monotonic
        )

        self.assertIsNone(
            self.evidence_state.last_verification_monotonic
        )

        self.assertEqual(
            entry.runtime_status.last_discovery_evidence_at,
            self.observed_at,
        )

        self.assertEqual(
            entry.runtime_status.last_verification_evidence_at,
            self.observed_at,
        )

        self.assertEqual(
            entry.runtime_status.last_status_change_at,
            loss_at,
        )

    def test_interface_discovery_recovery(self):
        self.profile["discovery"] = {
            "mechanism": "communication_interface",
        }

        self.profile["verification"] = {
            "mechanism": "none",
        }

        entry = self.build_entry()

        process_communication_available(
            entry=entry,
            evidence_state=self.evidence_state,
            observed_monotonic=self.observed_monotonic,
            observed_at=self.observed_at,
        )

        process_communication_unavailable(
            entry=entry,
            evidence_state=self.evidence_state,
            observed_at=(
                self.observed_at + timedelta(seconds=2)
            ),
        )

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.UNAVAILABLE,
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.NOT_SUPPORTED,
        )

        process_communication_available(
            entry=entry,
            evidence_state=self.evidence_state,
            observed_monotonic=self.observed_monotonic + 4,
            observed_at=(
                self.observed_at + timedelta(seconds=4)
            ),
        )

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.AVAILABLE,
        )

    def test_message_discovery_requires_fresh_evidence(self):
        entry = self.build_entry()

        message = self.build_message(
            "TEST_DISCOVERY",
            instance=0,
        )

        self.observe(entry, message)

        process_communication_unavailable(
            entry=entry,
            evidence_state=self.evidence_state,
            observed_at=(
                self.observed_at + timedelta(seconds=2)
            ),
        )

        process_communication_available(
            entry=entry,
            evidence_state=self.evidence_state,
            observed_monotonic=self.observed_monotonic + 4,
            observed_at=(
                self.observed_at + timedelta(seconds=4)
            ),
        )

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.UNAVAILABLE,
        )

        self.observe(entry, message, elapsed=5)

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.AVAILABLE,
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.UNVERIFIED,
        )


    def assert_ineligible_installation(self, entry):
        self.observe(
            entry,
            self.build_message(
                "TEST_DISCOVERY",
                instance=0,
            ),
        )

        self.observe(
            entry,
            self.build_message(
                "TEST_VERIFICATION",
                instance=0,
                verified=1,
            ),
        )

        process_communication_available(
            entry=entry,
            evidence_state=self.evidence_state,
            observed_monotonic=self.observed_monotonic,
            observed_at=self.observed_at,
        )

        self.expire(entry, elapsed=100)

        process_communication_unavailable(
            entry=entry,
            evidence_state=self.evidence_state,
            observed_at=(
                self.observed_at + timedelta(seconds=101)
            ),
        )

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.NOT_APPLICABLE,
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.NOT_APPLICABLE,
        )

        self.assertIsNone(
            entry.runtime_status.last_discovery_evidence_at
        )

        self.assertIsNone(
            entry.runtime_status.last_verification_evidence_at
        )

        self.assertIsNone(
            self.evidence_state.last_discovery_monotonic
        )

        self.assertIsNone(
            self.evidence_state.last_verification_monotonic
        )

    def test_inactive_installation_isolation(self):
        self.record["operational_status"] = "inactive"

        entry = self.build_entry()

        self.assertEqual(
            entry.runtime_status.configuration_status,
            ConfigurationStatus.CONFIGURED,
        )

        self.assert_ineligible_installation(entry)

    def test_invalid_installation_isolation(self):
        self.record["installation_parameters"] = {
            "relay_number": -1,
        }

        entry = self.build_entry()

        self.assertEqual(
            entry.runtime_status.configuration_status,
            ConfigurationStatus.INVALID,
        )

        self.assert_ineligible_installation(entry)

    def test_undeclared_runtime_policies(self):
        del self.profile["discovery"]
        del self.profile["verification"]

        entry = self.build_entry()

        self.observe(
            entry,
            self.build_message(
                "TEST_DISCOVERY",
                instance=0,
            ),
        )

        process_communication_available(
            entry=entry,
            evidence_state=self.evidence_state,
            observed_monotonic=self.observed_monotonic,
            observed_at=self.observed_at,
        )

        self.expire(entry, elapsed=100)

        process_communication_unavailable(
            entry=entry,
            evidence_state=self.evidence_state,
            observed_at=(
                self.observed_at + timedelta(seconds=101)
            ),
        )

        self.assertEqual(
            entry.runtime_status.configuration_status,
            ConfigurationStatus.CONFIGURED,
        )

        self.assertEqual(
            entry.runtime_status.availability_status,
            AvailabilityStatus.UNKNOWN,
        )

        self.assertEqual(
            entry.runtime_status.verification_status,
            VerificationStatus.UNKNOWN,
        )


class PeripheralDiscoveryIntegrationTests(unittest.TestCase):

    def setUp(self):
        self.record = {
            "aircraft_peripheral_id": "test-peripheral",
            "aircraft_id": "test-aircraft",
            "peripheral_name": "Test Relay",
            "profile_id": "generic_relay",
            "profile_version": "1.0.0",
            "installation_parameters": {
                "relay_number": 0,
            },
            "safety_critical": False,
            "operational_status": "active",
        }

        configuration_patcher = patch(
            "app.navproxy.peripheral.configuration_loader."
            "get_aircraft_peripherals_by_aircraft",
            return_value=[self.record],
        )

        configuration_patcher.start()
        self.addCleanup(configuration_patcher.stop)

        self.connection = Mock()
        self.connection.port = None
        self.connection.recv_match.return_value = None

        connection_patcher = patch(
            "app.navproxy.peripheral.communication."
            "mavutil.mavlink_connection",
            return_value=self.connection,
        )

        connection_patcher.start()
        self.addCleanup(connection_patcher.stop)

        self.configuration = PeripheralCommunicationConfiguration(
            connection_string="tcp:127.0.0.1:5763",
            source_system=255,
            source_component=191,
            heartbeat_timeout_seconds=1.0,
            reconnect_interval_seconds=0.2,
        )

        self.manager = PeripheralManager(
            aircraft_id="test-aircraft",
            communication_configuration=self.configuration,
        )

        self.addCleanup(self.manager.stop)

    def build_heartbeat(self, source_system=1):
        message = Mock()

        message.get_type.return_value = "HEARTBEAT"
        message.get_srcSystem.return_value = source_system

        message.get_srcComponent.return_value = (
            mavutil.mavlink.MAV_COMP_ID_AUTOPILOT1
        )

        message.autopilot = (
            mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA
        )

        return message

    def build_message(
        self,
        message_type,
        source_system=1,
        **fields,
    ):
        message = Mock()

        message.get_type.return_value = message_type
        message.get_srcSystem.return_value = source_system
        message.to_dict.return_value = fields

        return message

    def wait_until(self, predicate, timeout=4.0):
        deadline = monotonic() + timeout

        while monotonic() < deadline:
            manager_status = self.manager.get_status()

            if manager_status.manager_state == ManagerState.FAILED:
                self.fail(manager_status.diagnostic_message)

            if predicate():
                return

            sleep(0.01)

        self.fail("Timed out waiting for expected runtime status.")

    def get_peripheral_status(self):
        return self.manager.get_peripheral_status(
            "test-peripheral"
        )

    def wait_for_communication_state(self, expected_state):
        self.wait_until(
            lambda: (
                self.manager.get_status().communication_state
                == expected_state
            )
        )

    def test_interface_discovery_on_connection(self):
        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        status = self.get_peripheral_status()

        self.assertEqual(
            status.availability_status,
            AvailabilityStatus.AVAILABLE,
        )

        self.assertEqual(
            status.verification_status,
            VerificationStatus.NOT_SUPPORTED,
        )

        self.assertIsNotNone(
            status.last_discovery_evidence_at
        )

    def test_interface_discovery_loss_and_recovery(self):
        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.connection.recv_match.return_value = None

        self.wait_for_communication_state(
            CommunicationState.RECONNECTING
        )

        status = self.get_peripheral_status()

        self.assertEqual(
            status.availability_status,
            AvailabilityStatus.UNAVAILABLE,
        )

        self.assertEqual(
            status.verification_status,
            VerificationStatus.NOT_SUPPORTED,
        )

        self.assertIsNotNone(
            status.last_discovery_evidence_at
        )

        last_evidence_at = (
            status.last_discovery_evidence_at
        )

        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        status = self.get_peripheral_status()

        self.assertEqual(
            status.availability_status,
            AvailabilityStatus.AVAILABLE,
        )

        self.assertGreater(
            status.last_discovery_evidence_at,
            last_evidence_at,
        )

    def test_interface_discovery_shutdown(self):
        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.manager.stop()

        status = self.get_peripheral_status()

        self.assertEqual(
            self.manager.get_status().manager_state,
            ManagerState.STOPPED,
        )

        self.assertEqual(
            status.availability_status,
            AvailabilityStatus.UNAVAILABLE,
        )

        self.assertEqual(
            status.verification_status,
            VerificationStatus.NOT_SUPPORTED,
        )

        self.assertIsNotNone(
            status.last_discovery_evidence_at
        )


    def configure_message_profile(self):
        profile = {
            "installation_parameters": {
                "relay_number": {
                    "type": "integer",
                    "required": True,
                    "minimum": 0,
                },
            },
            "discovery": {
                "mechanism": "message",
                "maximum_age_seconds": 10,
                "evidence": {
                    "message_type": "TEST_DISCOVERY",
                    "match": {
                        "instance": {
                            "source": "installation",
                            "parameter": "relay_number",
                        },
                    },
                },
            },
            "verification": {
                "mechanism": "message",
                "maximum_age_seconds": 10,
                "evidence": {
                    "message_type": "TEST_VERIFICATION",
                    "match": {
                        "instance": {
                            "source": "installation",
                            "parameter": "relay_number",
                        },
                        "verified": {
                            "source": "constant",
                            "value": 1,
                        },
                    },
                },
            },
        }

        profile_patcher = patch(
            "app.navproxy.peripheral.configuration_loader."
            "get_peripheral_profile",
            return_value=profile,
        )

        profile_patcher.start()
        self.addCleanup(profile_patcher.stop)


    def test_message_discovery_and_verification(self):
        self.configure_message_profile()

        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        status = self.get_peripheral_status()

        self.assertEqual(
            status.availability_status,
            AvailabilityStatus.UNKNOWN,
        )

        self.assertEqual(
            status.verification_status,
            VerificationStatus.UNKNOWN,
        )

        self.connection.recv_match.return_value = (
            self.build_message(
                "TEST_DISCOVERY",
                instance=0,
            )
        )

        self.wait_until(
            lambda: (
                self.get_peripheral_status().availability_status
                == AvailabilityStatus.AVAILABLE
            )
        )

        self.connection.recv_match.return_value = (
            self.build_message(
                "TEST_VERIFICATION",
                instance=0,
                verified=1,
            )
        )

        self.wait_until(
            lambda: (
                self.get_peripheral_status().verification_status
                == VerificationStatus.VERIFIED
            )
        )

        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        status = self.get_peripheral_status()

        self.assertEqual(
            status.availability_status,
            AvailabilityStatus.AVAILABLE,
        )

        self.assertEqual(
            status.verification_status,
            VerificationStatus.VERIFIED,
        )

        self.assertIsNotNone(
            status.last_discovery_evidence_at
        )

        self.assertIsNotNone(
            status.last_verification_evidence_at
        )

    def test_foreign_aircraft_evidence_rejected(self):
        self.configure_message_profile()

        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        foreign_discovery = self.build_message(
            "TEST_DISCOVERY",
            source_system=2,
            instance=0,
        )

        foreign_verification = self.build_message(
            "TEST_VERIFICATION",
            source_system=2,
            instance=0,
            verified=1,
        )

        heartbeat = self.build_heartbeat()

        messages = iter([
            foreign_discovery,
            foreign_verification,
        ])

        def receive_message(*args, **kwargs):
            return next(messages, heartbeat)

        self.connection.recv_match.side_effect = (
            receive_message
        )

        self.wait_until(
            lambda: (
                foreign_discovery.get_srcSystem.called
                and foreign_verification.get_srcSystem.called
            )
        )

        status = self.get_peripheral_status()

        self.assertEqual(
            status.availability_status,
            AvailabilityStatus.UNKNOWN,
        )

        self.assertEqual(
            status.verification_status,
            VerificationStatus.UNKNOWN,
        )

        self.assertIsNone(
            status.last_discovery_evidence_at
        )

        self.assertIsNone(
            status.last_verification_evidence_at
        )


    def test_message_evidence_recovery(self):
        self.configure_message_profile()

        heartbeat = self.build_heartbeat()

        discovery = self.build_message(
            "TEST_DISCOVERY",
            instance=0,
        )

        verification = self.build_message(
            "TEST_VERIFICATION",
            instance=0,
            verified=1,
        )

        self.connection.recv_match.return_value = heartbeat

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.connection.recv_match.return_value = discovery

        self.wait_until(
            lambda: (
                self.get_peripheral_status().availability_status
                == AvailabilityStatus.AVAILABLE
            )
        )

        self.connection.recv_match.return_value = verification

        self.wait_until(
            lambda: (
                self.get_peripheral_status().verification_status
                == VerificationStatus.VERIFIED
            )
        )

        self.connection.recv_match.return_value = None

        self.wait_for_communication_state(
            CommunicationState.RECONNECTING
        )

        status = self.get_peripheral_status()

        self.assertEqual(
            status.availability_status,
            AvailabilityStatus.UNAVAILABLE,
        )

        self.assertEqual(
            status.verification_status,
            VerificationStatus.UNVERIFIED,
        )

        last_discovery_at = (
            status.last_discovery_evidence_at
        )

        last_verification_at = (
            status.last_verification_evidence_at
        )

        self.connection.recv_match.return_value = heartbeat

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        status = self.get_peripheral_status()

        self.assertEqual(
            status.availability_status,
            AvailabilityStatus.UNAVAILABLE,
        )

        self.assertEqual(
            status.verification_status,
            VerificationStatus.UNVERIFIED,
        )

        self.connection.recv_match.return_value = discovery

        self.wait_until(
            lambda: (
                self.get_peripheral_status().availability_status
                == AvailabilityStatus.AVAILABLE
            )
        )

        self.connection.recv_match.return_value = verification

        self.wait_until(
            lambda: (
                self.get_peripheral_status().verification_status
                == VerificationStatus.VERIFIED
            )
        )

        self.connection.recv_match.return_value = heartbeat

        status = self.get_peripheral_status()

        self.assertGreater(
            status.last_discovery_evidence_at,
            last_discovery_at,
        )

        self.assertGreater(
            status.last_verification_evidence_at,
            last_verification_at,
        )


