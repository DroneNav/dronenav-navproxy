"""Regression tests for asynchronous peripheral operations."""

import unittest
from unittest.mock import Mock, patch

from time import monotonic, sleep
from datetime import datetime, timezone
from pymavlink import mavutil

from app.navproxy.peripheral.manager import PeripheralManager

from app.navproxy.peripheral.acknowledgment import (
    AcknowledgmentCorrelationKey,
)

from app.navproxy.peripheral.models import (
    PeripheralCommunicationConfiguration,
    PeripheralOperationRequest,
    PeripheralOperationRecord,
)

from app.navproxy.peripheral.peripheral_constants import (
    ManagerState,
    CommunicationState,
    OperationStatus,
    AvailabilityStatus,
    VerificationStatus,
)

from app.navproxy.peripheral.profile_loader import (
    resolve_profile,
)


class PeripheralOperationRegressionTests(unittest.TestCase):

    def setUp(self):
        configuration_patcher = patch(
            "app.navproxy.peripheral.configuration_loader."
            "get_aircraft_peripherals_by_aircraft",
            return_value=[
                {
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
                },
            ],
        )

        self.mock_get_peripherals = (
            configuration_patcher.start()
        )

        transmission_patcher = patch(
            "app.navproxy.peripheral.communication."
            "PeripheralCommunication.transmit_command"
        )

        self.mock_transmit_command = (
            transmission_patcher.start()
        )

        self.addCleanup(transmission_patcher.stop)

        self.addCleanup(configuration_patcher.stop)

        self.connection = Mock()
        self.connection.port = None
        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        connection_patcher = patch(
            "app.navproxy.peripheral.communication."
            "mavutil.mavlink_connection",
            return_value=self.connection,
        )

        self.mock_connect = connection_patcher.start()

        self.addCleanup(connection_patcher.stop)

        self.configuration = (
            PeripheralCommunicationConfiguration(
                connection_string="tcp:127.0.0.1:5763",
                source_system=255,
                source_component=191,
                heartbeat_timeout_seconds=1.0,
                reconnect_interval_seconds=0.2,
            )
        )

        self.manager = PeripheralManager(
            aircraft_id="test-aircraft",
            communication_configuration=self.configuration,
        )

        self.addCleanup(self.manager.stop)


    def build_heartbeat(self):
        message = Mock()

        message.get_type.return_value = "HEARTBEAT"
        message.get_srcSystem.return_value = 1
        message.get_srcComponent.return_value = 1

        message.autopilot = (
            mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA
        )

        return message


    def wait_for_communication_state(
        self,
        expected_state,
        timeout=3.0,
    ):
        deadline = monotonic() + timeout

        while monotonic() < deadline:
            status = self.manager.get_status()

            if status.manager_state == ManagerState.FAILED:
                self.fail(status.diagnostic_message)

            if status.communication_state == expected_state:
                return status

            sleep(0.01)

        self.fail(
            f"Expected communication state {expected_state}, "
            f"received "
            f"{self.manager.get_status().communication_state}"
        )


    def wait_for_operation_processing(
        self,
        operation_id,
        timeout=3.0,
    ):
        deadline = monotonic() + timeout

        while monotonic() < deadline:
            status = self.manager.get_status()

            if status.manager_state == ManagerState.FAILED:
                self.fail(status.diagnostic_message)

            record = self.manager.get_operation_status(
                operation_id
            )

            if (
                record is not None
                and record.status not in {
                    OperationStatus.REQUESTED,
                    OperationStatus.QUEUED,
                }
            ):
                return record

            sleep(0.01)

        self.fail(
            f"Operation {operation_id} was not processed."
        )


    def start_connected_manager(self):
        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )


    def test_activate_operation(self):
        self.start_connected_manager()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.TRANSMITTED,
        )

        self.assertEqual(record.validated_parameters, {})
        self.assertIsNone(record.diagnostic_message)
        self.assertIsNotNone(record.transmitted_at)
        self.assertIsNone(record.acknowledged_at)
        self.assertIsNone(record.completed_at)
        self.assertIsNone(record.finished_at)
        self.assertEqual(record.attempt_count, 1)

        self.mock_transmit_command.assert_called_once()


    def test_deactivate_operation(self):
        self.start_connected_manager()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="deactivate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.TRANSMITTED,
        )

        self.assertEqual(record.validated_parameters, {})
        self.assertIsNone(record.diagnostic_message)


    def test_multiple_operation_requests(self):
        self.start_connected_manager()

        operation_ids = [
            self.manager.submit_operation(
                aircraft_peripheral_id="test-peripheral",
                operation_name="activate",
                operation_parameters={},
            )
            for _ in range(3)
        ]

        self.assertEqual(len(set(operation_ids)), 3)

        first_record = self.wait_for_operation_processing(
            operation_ids[0]
        )

        self.assertEqual(
            first_record.status,
            OperationStatus.TRANSMITTED,
        )

        self.assertIsNone(first_record.diagnostic_message)

        for operation_id in operation_ids[1:]:
            record = self.wait_for_operation_processing(
                operation_id
            )

            self.assertEqual(
                record.status,
                OperationStatus.REJECTED,
            )

            self.assertEqual(
                record.diagnostic_message,
                "Incompatible peripheral operation "
                "is outstanding.",
            )

            self.assertIsNotNone(record.finished_at)
            self.assertIsNone(record.transmitted_at)
            self.assertEqual(record.attempt_count, 0)


    def test_conflicting_operation_rejected(self):
        self.start_connected_manager()

        first_operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        first_record = self.wait_for_operation_processing(
            first_operation_id
        )

        self.assertEqual(
            first_record.status,
            OperationStatus.TRANSMITTED,
        )

        second_operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="deactivate",
            operation_parameters={},
        )

        second_record = self.wait_for_operation_processing(
            second_operation_id
        )

        self.assertEqual(
            second_record.status,
            OperationStatus.REJECTED,
        )

        self.assertEqual(
            second_record.diagnostic_message,
            "Incompatible peripheral operation "
            "is outstanding.",
        )

        self.assertIsNotNone(second_record.finished_at)
        self.assertIsNone(second_record.transmitted_at)
        self.assertEqual(second_record.attempt_count, 0)

        first_record = self.manager.get_operation_status(
            first_operation_id
        )

        self.assertEqual(
            first_record.status,
            OperationStatus.TRANSMITTED,
        )

        self.assertIsNone(first_record.diagnostic_message)


    def test_compatible_operations_accepted(self):
        profile = resolve_profile(
            "generic_relay",
            "1.0.0",
        )

        for operation in profile["operations"].values():
            operation["runtime"]["incompatible_operations"] = []

        profile_patcher = patch(
            "app.navproxy.peripheral.configuration_loader."
            "get_peripheral_profile",
            return_value=profile,
        )

        profile_patcher.start()
        self.addCleanup(profile_patcher.stop)

        self.start_connected_manager()

        operation_ids = [
            self.manager.submit_operation(
                aircraft_peripheral_id="test-peripheral",
                operation_name=operation_name,
                operation_parameters={},
            )
            for operation_name in (
                "activate",
                "deactivate",
                "activate",
            )
        ]

        self.assertEqual(len(set(operation_ids)), 3)

        first_record = self.wait_for_operation_processing(
            operation_ids[0]
        )

        self.assertEqual(
            first_record.status,
            OperationStatus.TRANSMITTED,
        )

        self.assertIsNone(first_record.diagnostic_message)
        self.assertIsNone(first_record.finished_at)
        self.assertIsNotNone(first_record.transmitted_at)
        self.assertEqual(first_record.attempt_count, 1)

        for operation_id in operation_ids[1:]:
            deadline = monotonic() + 3.0

            while monotonic() < deadline:
                record = self.manager.get_operation_status(
                    operation_id
                )

                if record.status != OperationStatus.REQUESTED:
                    break

                sleep(0.01)

            self.assertEqual(
                record.status,
                OperationStatus.QUEUED,
            )

            self.assertIsNone(record.diagnostic_message)
            self.assertIsNone(record.finished_at)
            self.assertIsNone(record.transmitted_at)
            self.assertEqual(record.attempt_count, 0)

        self.mock_transmit_command.assert_called_once()


    def test_asymmetric_incompatibility_rejected(self):
        profile = resolve_profile(
            "generic_relay",
            "1.0.0",
        )

        profile["operations"]["activate"]["runtime"][
            "incompatible_operations"
        ] = ["deactivate"]

        profile["operations"]["deactivate"]["runtime"][
            "incompatible_operations"
        ] = []

        profile_patcher = patch(
            "app.navproxy.peripheral.configuration_loader."
            "get_peripheral_profile",
            return_value=profile,
        )

        profile_patcher.start()
        self.addCleanup(profile_patcher.stop)

        self.start_connected_manager()

        first_operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        first_record = self.wait_for_operation_processing(
            first_operation_id
        )

        self.assertEqual(
            first_record.status,
            OperationStatus.TRANSMITTED,
        )

        second_operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="deactivate",
            operation_parameters={},
        )

        second_record = self.wait_for_operation_processing(
            second_operation_id
        )

        self.assertEqual(
            second_record.status,
            OperationStatus.REJECTED,
        )

        self.assertEqual(
            second_record.diagnostic_message,
            "Incompatible peripheral operation "
            "is outstanding.",
        )

        self.assertIsNone(second_record.transmitted_at)
        self.assertIsNotNone(second_record.finished_at)
        self.assertEqual(second_record.attempt_count, 0)


    def test_independent_peripheral_operations_accepted(self):
        installations = self.mock_get_peripherals.return_value

        second_installation = dict(installations[0])

        second_installation.update(
            aircraft_peripheral_id="second-peripheral",
            peripheral_name="Second Relay",
            installation_parameters={
                "relay_number": 1,
            },
        )

        installations.append(second_installation)

        self.start_connected_manager()

        operation_ids = [
            self.manager.submit_operation(
                aircraft_peripheral_id=peripheral_id,
                operation_name="activate",
                operation_parameters={},
            )
            for peripheral_id in (
                "test-peripheral",
                "second-peripheral",
            )
        ]

        first_record = self.wait_for_operation_processing(
            operation_ids[0]
        )

        self.assertEqual(
            first_record.status,
            OperationStatus.TRANSMITTED,
        )

        self.assertIsNone(first_record.diagnostic_message)
        self.assertIsNone(first_record.finished_at)
        self.assertIsNotNone(first_record.transmitted_at)
        self.assertEqual(first_record.attempt_count, 1)

        for operation_id in operation_ids[1:]:
            deadline = monotonic() + 3.0

            while monotonic() < deadline:
                record = self.manager.get_operation_status(
                    operation_id
                )

                if record.status != OperationStatus.REQUESTED:
                    break

                sleep(0.01)

            self.assertEqual(
                record.status,
                OperationStatus.QUEUED,
            )

            self.assertIsNone(record.diagnostic_message)
            self.assertIsNone(record.finished_at)
            self.assertIsNone(record.transmitted_at)
            self.assertEqual(record.attempt_count, 0)

        self.mock_transmit_command.assert_called_once()

        self.acknowledge_relay_operation()

        first_record = self.manager.get_operation_status(
            operation_ids[0]
        )

        self.assertEqual(
            first_record.status,
            OperationStatus.COMPLETED,
        )

        second_record = self.wait_for_operation_processing(
            operation_ids[1]
        )

        self.assertEqual(
            second_record.status,
            OperationStatus.TRANSMITTED,
        )

        self.assertEqual(second_record.attempt_count, 1)
        self.assertIsNotNone(second_record.transmitted_at)

        self.assertEqual(
            self.mock_transmit_command.call_count,
            2,
        )

        self.acknowledge_relay_operation()

        second_record = self.manager.get_operation_status(
            operation_ids[1]
        )

        self.assertEqual(
            second_record.status,
            OperationStatus.COMPLETED,
        )


    def test_quarantined_correlation_rejected(self):
        key = AcknowledgmentCorrelationKey(
            target_system=1,
            target_component=1,
            command_id=181,
        )

        registry = self.manager._acknowledgment_registry

        self.assertTrue(
            registry.acquire(key, "previous-operation")
        )

        self.assertTrue(
            registry.quarantine(key, "previous-operation")
        )

        self.start_connected_manager()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertEqual(
            record.diagnostic_message,
            "Command acknowledgment correlation "
            "is quarantined.",
        )

        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)
        self.assertEqual(record.attempt_count, 0)

        owner = registry.get_owner(key)

        self.assertEqual(
            owner.operation_id,
            "previous-operation",
        )

        self.assertTrue(owner.quarantined)


    def test_operation_transmits(self):
        self.start_connected_manager()

        with patch.object(
            self.manager._communication,
            "transmit_command",
        ) as transmit_command:

            operation_id = self.manager.submit_operation(
                aircraft_peripheral_id="test-peripheral",
                operation_name="activate",
                operation_parameters={},
            )

            record = self.wait_for_operation_processing(
                operation_id
            )

            self.assertEqual(
                record.status,
                OperationStatus.TRANSMITTED,
            )

            self.assertEqual(record.attempt_count, 1)
            self.assertIsNotNone(record.transmitted_at)
            self.assertIsNone(record.acknowledged_at)
            self.assertIsNone(record.completed_at)

            transmit_command.assert_called_once()
            self.connection.write.assert_not_called()


    def test_unknown_peripheral_rejected(self):
        self.start_connected_manager()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="unknown-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIn(
            "Unknown aircraft peripheral",
            record.diagnostic_message,
        )

        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)
        self.assertEqual(record.attempt_count, 0)


    def test_unknown_operation_rejected(self):
        self.start_connected_manager()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="unknown-operation",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIsNotNone(record.diagnostic_message)
        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)


    def test_unexpected_parameter_rejected(self):
        self.start_connected_manager()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={
                "unexpected_parameter": 123,
            },
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIsNotNone(record.diagnostic_message)
        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)


    def test_disconnected_operation_rejected(self):
        self.start_connected_manager()

        self.connection.recv_match.return_value = None

        self.wait_for_communication_state(
            CommunicationState.RECONNECTING
        )

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIn(
            "Peripheral communication is not connected",
            record.diagnostic_message,
        )

        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)

        self.assertEqual(
            self.manager.get_status().manager_state,
            ManagerState.RUNNING,
        )


    def test_unexpected_processing_failure(self):
        self.start_connected_manager()

        with patch(
            "app.navproxy.peripheral.manager.prepare_operation",
            side_effect=RuntimeError(
                "Simulated operation processing failure"
            ),
        ):
            operation_id = self.manager.submit_operation(
                aircraft_peripheral_id="test-peripheral",
                operation_name="activate",
                operation_parameters={},
            )

            record = self.wait_for_operation_processing(
                operation_id
            )

        self.assertEqual(
            record.status,
            OperationStatus.FAILED,
        )

        self.assertIn(
            "Simulated operation processing failure",
            record.diagnostic_message,
        )

        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)

        self.assertEqual(
            self.manager.get_status().manager_state,
            ManagerState.RUNNING,
        )

        subsequent_operation_id = (
            self.manager.submit_operation(
                aircraft_peripheral_id="test-peripheral",
                operation_name="deactivate",
                operation_parameters={},
            )
        )

        subsequent_record = (
            self.wait_for_operation_processing(
                subsequent_operation_id
            )
        )

        self.assertEqual(
            subsequent_record.status,
            OperationStatus.TRANSMITTED,
        )


    def test_rejected_operation_does_not_block_next_request(self):
        self.start_connected_manager()

        rejected_id = self.manager.submit_operation(
            aircraft_peripheral_id="unknown-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        valid_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        rejected_record = self.wait_for_operation_processing(
            rejected_id
        )

        valid_record = self.wait_for_operation_processing(
            valid_id
        )

        self.assertEqual(
            rejected_record.status,
            OperationStatus.REJECTED,
        )

        self.assertEqual(
            valid_record.status,
            OperationStatus.TRANSMITTED,
        )

        self.assertEqual(
            self.manager.get_status().manager_state,
            ManagerState.RUNNING,
        )


    def test_inactive_peripheral_rejected(self):
        inactive_installation = {
            **self.mock_get_peripherals.return_value[0],
            "aircraft_peripheral_id": "inactive-peripheral",
            "operational_status": "inactive",
        }

        self.mock_get_peripherals.return_value.append(
            inactive_installation
        )

        self.start_connected_manager()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="inactive-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIn(
            "Peripheral installation is not active",
            record.diagnostic_message,
        )

        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)


    def test_invalid_configuration_rejected(self):
        invalid_installation = {
            **self.mock_get_peripherals.return_value[0],
            "aircraft_peripheral_id": "invalid-peripheral",
            "installation_parameters": {
                "relay_number": -1,
            },
        }

        self.mock_get_peripherals.return_value.append(
            invalid_installation
        )

        self.start_connected_manager()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="invalid-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIn(
            "Peripheral installation is not configured",
            record.diagnostic_message,
        )

        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)


    def configure_message_profile(
        self,
        completion_mechanism="acknowledgment",
    ):
        profile = resolve_profile(
            "generic_relay",
            "1.0.0",
        )

        profile["discovery"] = {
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
        }

        profile["verification"] = {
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
        }

        if completion_mechanism != "acknowledgment":
            runtime = profile["operations"]["activate"]["runtime"]

            runtime["completion"] = {
                "mechanism": completion_mechanism,
                "evidence": {
                    "message_type": "TEST_COMPLETION",
                    "match": {
                        "instance": {
                            "source": "installation",
                            "parameter": "relay_number",
                        },
                        "state": {
                            "source": "constant",
                            "value": 1,
                        },
                    },
                },
            }

            runtime["completion_timeout_seconds"] = 15

        profile_patcher = patch(
            "app.navproxy.peripheral.configuration_loader."
            "get_peripheral_profile",
            return_value=profile,
        )

        profile_patcher.start()
        self.addCleanup(profile_patcher.stop)


    def build_message(
        self,
        message_type,
        **fields,
    ):
        message = Mock()

        message.get_type.return_value = message_type
        message.get_srcSystem.return_value = 1
        message.to_dict.return_value = fields

        return message


    def wait_until(self, predicate, timeout=3.0):
        deadline = monotonic() + timeout

        while monotonic() < deadline:
            status = self.manager.get_status()

            if status.manager_state == ManagerState.FAILED:
                self.fail(status.diagnostic_message)

            if predicate():
                return

            sleep(0.01)

        self.fail(
            "Timed out waiting for expected peripheral status."
        )


    def get_peripheral_status(self):
        return self.manager.get_peripheral_status(
            "test-peripheral"
        )

    def test_safety_critical_without_verification_rejected(self):
        self.mock_get_peripherals.return_value[0][
            "safety_critical"
        ] = True

        self.start_connected_manager()

        self.assertEqual(
            self.get_peripheral_status().verification_status,
            VerificationStatus.NOT_SUPPORTED,
        )

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIn(
            "Safety Critical peripheral requires positive verification",
            record.diagnostic_message,
        )

        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)
        self.assertEqual(record.attempt_count, 0)


    def test_safety_critical_unknown_verification_rejected(self):
        self.mock_get_peripherals.return_value[0][
            "safety_critical"
        ] = True

        self.configure_message_profile(
            completion_mechanism="reported_state",
        )

        self.start_connected_manager()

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
            self.build_heartbeat()
        )

        self.assertEqual(
            self.get_peripheral_status().verification_status,
            VerificationStatus.UNKNOWN,
        )

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIn(
            "Peripheral verification requirements are not satisfied",
            record.diagnostic_message,
        )

        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)
        self.assertEqual(record.attempt_count, 0)


    def test_unknown_availability_rejected(self):
        self.configure_message_profile()
        self.start_connected_manager()

        self.assertEqual(
            self.get_peripheral_status().availability_status,
            AvailabilityStatus.UNKNOWN,
        )

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIn(
            "Peripheral is not available",
            record.diagnostic_message,
        )


    def test_unverified_peripheral_rejected(self):
        self.configure_message_profile()
        self.start_connected_manager()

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
            self.build_heartbeat()
        )

        self.assertEqual(
            self.get_peripheral_status().verification_status,
            VerificationStatus.UNKNOWN,
        )

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIn(
            "Peripheral verification requirements are not satisfied",
            record.diagnostic_message,
        )


    def test_verified_peripheral_accepted(self):
        self.configure_message_profile()
        self.start_connected_manager()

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

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.TRANSMITTED,
        )

        self.assertIsNone(record.diagnostic_message)
        self.assertIsNotNone(record.transmitted_at)


    def verify_safety_critical_completion_policy(
        self,
        completion_mechanism,
        expected_status,
    ):
        self.mock_get_peripherals.return_value[0][
            "safety_critical"
        ] = True

        self.configure_message_profile(
            completion_mechanism=completion_mechanism,
        )

        self.start_connected_manager()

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

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            expected_status,
            record.diagnostic_message,
        )

        if expected_status == OperationStatus.REJECTED:
            self.assertIsNone(record.transmitted_at)
            self.assertEqual(record.attempt_count, 0)
            self.assertIn(
                "Safety Critical operation requires independent "
                "completion evidence",
                record.diagnostic_message,
            )

            self.assertIsNotNone(record.finished_at)

        else:
            self.assertIsNotNone(record.transmitted_at)
            self.assertEqual(record.attempt_count, 1)
            self.assertIsNone(record.diagnostic_message)
            self.assertIsNone(record.finished_at)

            self.acknowledge_relay_operation()

            record = self.manager.get_operation_status(
                operation_id
            )

            self.assertEqual(
                record.status,
                OperationStatus.ACKNOWLEDGED,
            )

            self.assertIsNotNone(record.acknowledged_at)
            self.assertIsNone(record.completed_at)
            self.assertIsNone(record.finished_at)

            # Evidence for a different peripheral.
            self.manager._process_completion_evidence(
                self.build_message(
                    "TEST_COMPLETION",
                    instance=1,
                    state=1,
                )
            )

            # Evidence reporting an incorrect state.
            self.manager._process_completion_evidence(
                self.build_message(
                    "TEST_COMPLETION",
                    instance=0,
                    state=0,
                )
            )

            record = self.manager.get_operation_status(
                operation_id
            )

            self.assertEqual(
                record.status,
                OperationStatus.ACKNOWLEDGED,
            )

            self.assertIsNone(record.completed_at)

            # Supply matching completion evidence.
            self.connection.recv_match.return_value = (
                self.build_message(
                    "TEST_COMPLETION",
                    instance=0,
                    state=1,
                )
            )

            self.wait_until(
                lambda: (
                    self.manager.get_operation_status(
                        operation_id
                    ).status == OperationStatus.COMPLETED
                )
            )

            record = self.manager.get_operation_status(
                operation_id
            )

            self.assertIsNotNone(record.completed_at)
            self.assertIsNotNone(record.finished_at)
            self.assertIsNone(record.diagnostic_message)
            self.assertEqual(record.attempt_count, 1)

            self.mock_transmit_command.assert_called_once()


    def test_safety_critical_unresolved_outcome_rejected(self):
        self.mock_get_peripherals.return_value[0][
            "safety_critical"
        ] = True

        self.configure_message_profile(
            completion_mechanism="reported_state",
        )

        previous_request = PeripheralOperationRequest(
            operation_id="previous-operation",
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
            requested_at=datetime.now(timezone.utc),
        )

        self.manager._operations["previous-operation"] = (
            PeripheralOperationRecord(
                request=previous_request,
                status=OperationStatus.INDETERMINATE,
                attempt_count=1,
                transmitted_at=datetime.now(timezone.utc),
                finished_at=datetime.now(timezone.utc),
            )
        )

        self.start_connected_manager()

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

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertEqual(
            record.diagnostic_message,
            "Safety Critical peripheral has an "
            "unresolved operation outcome.",
        )

        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)
        self.assertEqual(record.attempt_count, 0)

        previous_record = self.manager.get_operation_status(
            "previous-operation"
        )

        self.assertEqual(
            previous_record.status,
            OperationStatus.INDETERMINATE,
        )


    def test_safety_critical_acknowledgment_rejected(self):
        self.verify_safety_critical_completion_policy(
            "acknowledgment",
            OperationStatus.REJECTED,
        )


    def test_safety_critical_reported_state_accepted(self):
        self.verify_safety_critical_completion_policy(
            "reported_state",
            OperationStatus.TRANSMITTED,
        )


    def test_safety_critical_event_accepted(self):
        self.verify_safety_critical_completion_policy(
            "event",
            OperationStatus.TRANSMITTED,
        )


    def test_unavailable_peripheral_after_recovery(self):
        self.configure_message_profile()
        self.start_connected_manager()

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

        self.connection.recv_match.return_value = None

        self.wait_for_communication_state(
            CommunicationState.RECONNECTING
        )

        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.assertEqual(
            self.get_peripheral_status().availability_status,
            AvailabilityStatus.UNAVAILABLE,
        )

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIn(
            "Peripheral is not available",
            record.diagnostic_message,
        )


    def test_unverified_peripheral_after_recovery(self):
        self.mock_get_peripherals.return_value[0][
            "safety_critical"
        ] = True

        self.configure_message_profile(
            completion_mechanism="reported_state",
        )
        self.start_connected_manager()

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

        self.connection.recv_match.return_value = None

        self.wait_for_communication_state(
            CommunicationState.RECONNECTING
        )

        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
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
            self.build_heartbeat()
        )

        self.assertEqual(
            self.get_peripheral_status().verification_status,
            VerificationStatus.UNVERIFIED,
        )

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIn(
            "Peripheral verification requirements are not satisfied",
            record.diagnostic_message,
        )


    def acknowledge_relay_operation(self):
        message = Mock()

        message.get_type.return_value = "COMMAND_ACK"
        message.get_msgbuf.return_value = bytes([0xFD])
        message.get_srcSystem.return_value = 1
        message.get_srcComponent.return_value = 1

        message.target_system = 255
        message.target_component = 191
        message.command = 181
        message.result = mavutil.mavlink.MAV_RESULT_ACCEPTED

        self.manager._process_acknowledgment(message)


    def test_late_acknowledgment_preserves_quarantine(self):
        self.start_connected_manager()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.TRANSMITTED,
        )

        key = AcknowledgmentCorrelationKey(
            target_system=1,
            target_component=1,
            command_id=181,
        )

        with self.manager._state_lock:
            self.manager._acknowledgment_deadlines[
                key
            ] = monotonic() - 1.0

        deadline = monotonic() + 3.0

        while monotonic() < deadline:
            record = self.manager.get_operation_status(
                operation_id
            )

            if record.status == OperationStatus.INDETERMINATE:
                break

            sleep(0.01)

        self.assertEqual(
            record.status,
            OperationStatus.INDETERMINATE,
        )

        registry = self.manager._acknowledgment_registry

        self.assertTrue(registry.is_quarantined(key))

        self.acknowledge_relay_operation()

        record = self.manager.get_operation_status(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.COMPLETED,
        )

        self.assertTrue(registry.is_quarantined(key))

        second_operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="deactivate",
            operation_parameters={},
        )

        second_record = self.wait_for_operation_processing(
            second_operation_id
        )

        self.assertEqual(
            second_record.status,
            OperationStatus.REJECTED,
        )

        self.assertIn(
            "quarantined",
            second_record.diagnostic_message,
        )

        self.mock_transmit_command.assert_called_once()


    def test_prepared_command_contents(self):
        self.mock_get_peripherals.return_value[0][
            "installation_parameters"
        ]["relay_number"] = 2

        self.start_connected_manager()

        for operation_name, expected_state in (
            ("activate", 1),
            ("deactivate", 0),
        ):
            with self.subTest(operation=operation_name):
                operation_id = self.manager.submit_operation(
                    aircraft_peripheral_id="test-peripheral",
                    operation_name=operation_name,
                    operation_parameters={},
                )

                record = self.wait_for_operation_processing(
                    operation_id
                )

                self.assertEqual(
                    record.status,
                    OperationStatus.TRANSMITTED,
                )

                native_command = (
                    self.mock_transmit_command.call_args.args[0]
                )

                self.assertEqual(native_command["command"], 181)
                self.assertEqual(
                    native_command["message"],
                    "COMMAND_LONG",
                )

                self.assertEqual(native_command["target_system"], 1)
                self.assertEqual(native_command["target_component"], 1)
                self.assertEqual(native_command["param1"], 2.0)
                self.assertEqual(
                    native_command["param2"],
                    float(expected_state),
                )

                self.acknowledge_relay_operation()

                record = self.manager.get_operation_status(
                    operation_id
                )

                self.assertEqual(
                    record.status,
                    OperationStatus.COMPLETED,
                )

                self.assertIsNotNone(record.acknowledged_at)
                self.assertIsNotNone(record.completed_at)
                self.assertIsNotNone(record.finished_at)

        self.assertEqual(
            self.mock_transmit_command.call_count,
            2,
        )


    def test_missing_runtime_policy_rejected(self):
        profile = resolve_profile(
            "generic_relay",
            "1.0.0",
        )

        del profile["operations"]["activate"]["runtime"]

        with patch(
            "app.navproxy.peripheral.configuration_loader."
            "get_peripheral_profile",
            return_value=profile,
        ):
            self.start_connected_manager()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIn(
            "Peripheral operation has no runtime policy",
            record.diagnostic_message,
        )

        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)


    def test_unsupported_execution_mechanism_rejected(self):
        profile = resolve_profile(
            "generic_relay",
            "1.0.0",
        )

        profile["operations"]["activate"][
            "execution_mechanisms"
        ] = ["MISSION_ITEM_INT"]

        with patch(
            "app.navproxy.peripheral.configuration_loader."
            "get_peripheral_profile",
            return_value=profile,
        ):
            self.start_connected_manager()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIsNotNone(record.diagnostic_message)
        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)


    def configure_parameterized_operation(self):
        profile = resolve_profile(
            "generic_relay",
            "1.0.0",
        )

        operation = profile["operations"]["activate"]

        operation["parameters"] = {
            "state": {
                "type": "integer",
                "required": False,
                "minimum": 0,
                "maximum": 1,
                "default": 1,
            },
        }

        operation["command"]["parameters"]["relay_state"] = {
            "source": "operation",
            "parameter": "state",
        }

        with patch(
            "app.navproxy.peripheral.configuration_loader."
            "get_peripheral_profile",
            return_value=profile,
        ):
            self.start_connected_manager()


    def test_operation_parameter_mapping(self):
        self.configure_parameterized_operation()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={"state": 0},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.TRANSMITTED,
            record.diagnostic_message,
        )

        self.assertEqual(
            record.validated_parameters,
            {"state": 0},
        )

        native_command = (
            self.mock_transmit_command.call_args.args[0]
        )

        self.assertEqual(native_command["param2"], 0.0)


    def test_operation_parameter_default(self):
        self.configure_parameterized_operation()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.TRANSMITTED,
            record.diagnostic_message,
        )

        self.assertEqual(
            record.validated_parameters,
            {"state": 1},
        )

        native_command = (
            self.mock_transmit_command.call_args.args[0]
        )

        self.assertEqual(native_command["param2"], 1.0)


    def test_invalid_operation_parameter_rejected(self):
        self.configure_parameterized_operation()

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={"state": 2},
        )

        record = self.wait_for_operation_processing(
            operation_id
        )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIsNotNone(record.diagnostic_message)
        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)


    def test_command_validation_failure_rejected(self):
        from app.navproxy.tooling.compile_command import (
            CommandValidationError,
        )

        self.start_connected_manager()

        with patch(
            "app.navproxy.peripheral.operation_processor."
            "compile_command",
            side_effect=CommandValidationError(
                "Simulated command validation failure"
            ),
        ):
            operation_id = self.manager.submit_operation(
                aircraft_peripheral_id="test-peripheral",
                operation_name="activate",
                operation_parameters={},
            )

            record = self.wait_for_operation_processing(
                operation_id
            )

        self.assertEqual(
            record.status,
            OperationStatus.REJECTED,
        )

        self.assertIn(
            "Simulated command validation failure",
            record.diagnostic_message,
        )

        self.assertIsNotNone(record.finished_at)
        self.assertIsNone(record.transmitted_at)


    def test_command_metadata_loaded_once(self):
        from app.navproxy.tooling.compile_command import (
            load_yaml_file,
        )

        with patch(
            "app.navproxy.peripheral.manager.load_yaml_file",
            wraps=load_yaml_file,
        ) as mock_load_metadata:
            self.start_connected_manager()

            for operation_name in (
                "activate",
                "deactivate",
            ):
                operation_id = self.manager.submit_operation(
                    aircraft_peripheral_id="test-peripheral",
                    operation_name=operation_name,
                    operation_parameters={},
                )

                record = self.wait_for_operation_processing(
                    operation_id
                )

                self.assertEqual(
                    record.status,
                    OperationStatus.TRANSMITTED,
                )

                self.acknowledge_relay_operation()

                record = self.manager.get_operation_status(
                    operation_id
                )

                self.assertEqual(
                    record.status,
                    OperationStatus.COMPLETED,
                )

            mock_load_metadata.assert_called_once()

            self.assertEqual(
                self.mock_transmit_command.call_count,
                2,
            )


