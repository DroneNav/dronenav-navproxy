"""Regression tests for the Peripheral Manager."""

import unittest
from unittest.mock import patch

from time import monotonic, sleep

from app.navproxy.peripheral.manager import PeripheralManager
from app.navproxy.peripheral.peripheral_constants import (
    ManagerState,
    CommunicationState,
    ConfigurationStatus,
    AvailabilityStatus,
    VerificationStatus,
    OperationStatus,
)

from app.navproxy.peripheral.configuration_loader import (
    build_registry_entry,
    thaw_configuration,
)


class PeripheralManagerRegressionTests(unittest.TestCase):

    def setUp(self):
        configuration_patcher = patch(
            "app.navproxy.peripheral.configuration_loader."
            "get_aircraft_peripherals_by_aircraft",
            return_value=[],
        )

        self.mock_get_peripherals = (
            configuration_patcher.start()
        )

        self.addCleanup(configuration_patcher.stop)

        self.manager = PeripheralManager(
            aircraft_id="test-aircraft"
        )

        self.addCleanup(self.manager.stop)

    def build_installation_record(
        self,
        peripheral_id="test-peripheral",
        peripheral_name="Test Relay",
        profile_id="generic_relay",
        profile_version="1.0.0",
        relay_number=0,
        operational_status="active",
        safety_critical=False,
    ):
        return {
            "aircraft_peripheral_id": peripheral_id,
            "aircraft_id": "test-aircraft",
            "peripheral_name": peripheral_name,
            "profile_id": profile_id,
            "profile_version": profile_version,
            "installation_parameters": {
                "relay_number": relay_number,
            },
            "safety_critical": safety_critical,
            "operational_status": operational_status,
        }

    def wait_for_manager_state(
        self,
        expected_state,
        timeout=2.0,
    ):
        deadline = monotonic() + timeout

        while monotonic() < deadline:
            status = self.manager.get_status()

            if status.manager_state == expected_state:
                return status

            sleep(0.01)

        self.fail(
            f"Expected manager state {expected_state}, "
            f"received {self.manager.get_status().manager_state}"
        )

    def test_initial_manager_state(self):
        status = self.manager.get_status()

        self.assertEqual(
            status.manager_state,
            ManagerState.INITIALIZED,
        )

        self.assertEqual(
            status.communication_state,
            CommunicationState.DISCONNECTED,
        )

        self.assertIsNone(status.started_at)
        self.assertIsNone(status.stopped_at)

    def test_start_manager(self):
        self.manager.start()

        status = self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        self.assertIsNotNone(status.started_at)
        self.assertIsNone(status.stopped_at)

    def test_stop_manager(self):
        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        self.manager.stop()

        status = self.manager.get_status()

        self.assertEqual(
            status.manager_state,
            ManagerState.STOPPED,
        )

        self.assertIsNotNone(status.stopped_at)


    def test_unexpected_shutdown_failure(self):
        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        with patch.object(
            self.manager,
            "_shutdown_communication",
            side_effect=RuntimeError(
                "Simulated unexpected shutdown failure."
            ),
        ) as mock_shutdown:
            with self.assertLogs(
                "app.navproxy.peripheral.manager",
                level="ERROR",
            ) as captured:
                self.manager.stop()

        self.assertIn(
            "Peripheral Manager cleanup failed",
            captured.output[0],
        )

        status = self.manager.get_status()

        self.assertEqual(
            status.manager_state,
            ManagerState.FAILED,
        )

        self.assertIsNotNone(status.started_at)
        self.assertIsNotNone(status.stopped_at)

        self.assertEqual(
            status.diagnostic_message,
            "Peripheral Manager cleanup error: "
            "RuntimeError: Simulated unexpected shutdown failure.",
        )

        mock_shutdown.assert_called_once()


    def test_worker_failure_with_shutdown_failure(self):
        with patch.object(
            self.manager,
            "_process_communication",
            side_effect=RuntimeError(
                "Simulated worker failure."
            ),
        ), patch.object(
            self.manager,
            "_shutdown_communication",
            side_effect=RuntimeError(
                "Simulated secondary shutdown failure."
            ),
        ) as mock_shutdown:
            with self.assertLogs(
                "app.navproxy.peripheral.manager",
                level="ERROR",
            ) as captured:
                self.manager.start()

                self.wait_for_manager_state(
                    ManagerState.FAILED
                )

                self.manager.stop()

        self.assertEqual(len(captured.records), 2)

        self.assertIn(
            "Peripheral Manager worker failed",
            captured.output[0],
        )

        self.assertIn(
            "Peripheral Manager cleanup failed",
            captured.output[1],
        )

        status = self.manager.get_status()

        self.assertEqual(
            status.manager_state,
            ManagerState.FAILED,
        )

        self.assertIsNotNone(status.started_at)
        self.assertIsNotNone(status.stopped_at)

        self.assertEqual(
            status.diagnostic_message,
            "Simulated worker failure.",
        )

        mock_shutdown.assert_called_once()


    def test_stop_before_start(self):
        self.manager.stop()

        status = self.manager.get_status()

        self.assertEqual(
            status.manager_state,
            ManagerState.STOPPED,
        )

        self.assertIsNone(status.started_at)
        self.assertIsNotNone(status.stopped_at)

    def test_duplicate_start_rejected(self):
        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        with self.assertRaises(RuntimeError):
            self.manager.start()

        self.assertEqual(
            self.manager.get_status().manager_state,
            ManagerState.RUNNING,
        )

    def test_restart_after_stop_rejected(self):
        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        self.manager.stop()

        with self.assertRaises(RuntimeError):
            self.manager.start()

        self.assertEqual(
            self.manager.get_status().manager_state,
            ManagerState.STOPPED,
        )

    def test_repeated_stop(self):
        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        self.manager.stop()

        original_status = self.manager.get_status()

        self.manager.stop()

        current_status = self.manager.get_status()

        self.assertEqual(
            current_status.manager_state,
            ManagerState.STOPPED,
        )

        self.assertEqual(
            current_status.stopped_at,
            original_status.stopped_at,
        )

    def test_thread_start_failure(self):
        with patch(
            "app.navproxy.peripheral.manager.Thread.start",
            side_effect=RuntimeError("Simulated startup failure"),
        ):
            with self.assertRaises(RuntimeError):
                self.manager.start()

        status = self.manager.get_status()

        self.assertEqual(
            status.manager_state,
            ManagerState.FAILED,
        )

        self.assertEqual(
            status.diagnostic_message,
            "Simulated startup failure",
        )

        self.assertIsNotNone(status.stopped_at)

        self.manager.stop()

        self.assertEqual(
            self.manager.get_status().manager_state,
            ManagerState.FAILED,
        )

    def test_restart_after_failure_rejected(self):
        with patch(
            "app.navproxy.peripheral.manager.Thread.start",
            side_effect=RuntimeError("Simulated startup failure"),
        ):
            with self.assertRaises(RuntimeError):
                self.manager.start()

        with self.assertRaises(RuntimeError):
            self.manager.start()

    def test_manager_status_snapshot_isolation(self):
        snapshot = self.manager.get_status()

        snapshot.manager_state = ManagerState.FAILED
        snapshot.diagnostic_message = "External modification"

        current_status = self.manager.get_status()

        self.assertEqual(
            current_status.manager_state,
            ManagerState.INITIALIZED,
        )

        self.assertIsNone(
            current_status.diagnostic_message
        )

    def test_initial_peripheral_registry_empty(self):
        self.assertEqual(
            self.manager.get_peripherals(),
            {},
        )

    def test_unknown_peripheral_status(self):
        self.assertIsNone(
            self.manager.get_peripheral_status(
                "unknown-peripheral"
            )
        )

    def test_unknown_operation_status(self):
        self.assertIsNone(
            self.manager.get_operation_status(
                "unknown-operation"
            )
        )

    def test_submission_before_start_rejected(self):
        with self.assertRaises(RuntimeError):
            self.manager.submit_operation(
                aircraft_peripheral_id="test-peripheral",
                operation_name="activate",
                operation_parameters={},
            )

    def test_submission_after_stop_rejected(self):
        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        self.manager.stop()

        with self.assertRaises(RuntimeError):
            self.manager.submit_operation(
                aircraft_peripheral_id="test-peripheral",
                operation_name="activate",
                operation_parameters={},
            )

    def test_operation_submission(self):
        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        record = self.manager.get_operation_status(
            operation_id
        )

        self.assertIsNotNone(record)

        self.assertEqual(
            record.request.operation_id,
            operation_id,
        )

        self.assertEqual(
            record.request.aircraft_peripheral_id,
            "test-peripheral",
        )

        self.assertEqual(
            record.request.operation_name,
            "activate",
        )

        self.assertIn(
            record.status,
            {
                OperationStatus.REQUESTED,
                OperationStatus.REJECTED,
            },
        )

        self.assertIsNotNone(record.request.requested_at)
        self.assertEqual(record.attempt_count, 0)
        self.assertIsNone(record.transmitted_at)

    def test_unique_operation_identifiers(self):
        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        first_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        second_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        self.assertNotEqual(first_id, second_id)

    def test_submitted_parameters_isolation(self):
        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        parameters = {"value": 1}

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters=parameters,
        )

        parameters["value"] = 2

        record = self.manager.get_operation_status(
            operation_id
        )

        self.assertEqual(
            record.request.operation_parameters["value"],
            1,
        )

    def test_operation_status_snapshot_isolation(self):
        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        operation_id = self.manager.submit_operation(
            aircraft_peripheral_id="test-peripheral",
            operation_name="activate",
            operation_parameters={"value": 1},
        )

        snapshot = self.manager.get_operation_status(
            operation_id
        )

        snapshot.status = OperationStatus.COMPLETED
        snapshot.attempt_count = 99
        snapshot.request.operation_parameters["value"] = 2

        current_record = self.manager.get_operation_status(
            operation_id
        )

        self.assertIn(
            current_record.status,
            {
                OperationStatus.REQUESTED,
                OperationStatus.REJECTED,
            },
        )

        self.assertEqual(
            current_record.attempt_count,
            0,
        )

        self.assertEqual(
            current_record.request.operation_parameters["value"],
            1,
        )

    def test_configuration_loaded_at_startup(self):
        self.mock_get_peripherals.assert_not_called()

        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        self.mock_get_peripherals.assert_called_once_with(
            "test-aircraft"
        )

    def test_configuration_loaded_only_once(self):
        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        self.manager.stop()

        self.mock_get_peripherals.assert_called_once_with(
            "test-aircraft"
        )

    def test_empty_registry_communication_not_required(self):
        self.manager.start()

        status = self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        self.assertEqual(
            status.communication_state,
            CommunicationState.NOT_REQUIRED,
        )

        self.assertEqual(
            self.manager.get_peripherals(),
            {},
        )


    def test_configuration_retrieval_failure(self):
        self.mock_get_peripherals.side_effect = RuntimeError(
            "Simulated configuration retrieval failure"
        )

        with self.assertLogs(
            "app.navproxy.peripheral.manager",
            level="ERROR",
        ) as captured:
            self.manager.start()

            status = self.wait_for_manager_state(
                ManagerState.FAILED
            )

            self.manager.stop()

        self.assertEqual(len(captured.records), 1)

        self.assertIn(
            "Peripheral Manager worker failed",
            captured.output[0],
        )

        self.assertEqual(
            status.diagnostic_message,
            "Simulated configuration retrieval failure",
        )

        self.assertEqual(
            self.manager.get_peripherals(),
            {},
        )


    def test_active_peripheral_configuration(self):
        self.mock_get_peripherals.return_value = [
            self.build_installation_record()
        ]

        self.manager.start()

        status = self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        peripheral_status = self.manager.get_peripheral_status(
            "test-peripheral"
        )

        self.assertIsNotNone(peripheral_status)

        self.assertEqual(
            peripheral_status.configuration_status,
            ConfigurationStatus.CONFIGURED,
        )

        self.assertEqual(
            peripheral_status.availability_status,
            AvailabilityStatus.UNKNOWN,
        )

        self.assertEqual(
            peripheral_status.verification_status,
            VerificationStatus.NOT_SUPPORTED,
        )

        self.assertEqual(
            status.communication_state,
            CommunicationState.DISCONNECTED,
        )

        self.assertIsNone(
            peripheral_status.diagnostic_message
        )

    def test_inactive_peripheral_configuration(self):
        self.mock_get_peripherals.return_value = [
            self.build_installation_record(
                operational_status="inactive"
            )
        ]

        self.manager.start()

        status = self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        peripheral_status = self.manager.get_peripheral_status(
            "test-peripheral"
        )

        self.assertIsNotNone(peripheral_status)

        self.assertEqual(
            peripheral_status.configuration_status,
            ConfigurationStatus.CONFIGURED,
        )

        self.assertEqual(
            peripheral_status.availability_status,
            AvailabilityStatus.NOT_APPLICABLE,
        )

        self.assertEqual(
            peripheral_status.verification_status,
            VerificationStatus.NOT_APPLICABLE,
        )

        self.assertEqual(
            status.communication_state,
            CommunicationState.NOT_REQUIRED,
        )

    def test_multiple_installations_same_profile(self):
        self.mock_get_peripherals.return_value = [
            self.build_installation_record(
                peripheral_id="relay-one",
                peripheral_name="Relay One",
                relay_number=0,
            ),
            self.build_installation_record(
                peripheral_id="relay-two",
                peripheral_name="Relay Two",
                relay_number=1,
            ),
        ]

        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        peripherals = self.manager.get_peripherals()

        self.assertEqual(
            set(peripherals),
            {"relay-one", "relay-two"},
        )

        for peripheral_status in peripherals.values():
            self.assertEqual(
                peripheral_status.configuration_status,
                ConfigurationStatus.CONFIGURED,
            )

    def test_unknown_peripheral_profile(self):
        self.mock_get_peripherals.return_value = [
            self.build_installation_record(
                profile_id="unknown-profile"
            )
        ]

        self.manager.start()

        status = self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        peripheral_status = self.manager.get_peripheral_status(
            "test-peripheral"
        )

        self.assertEqual(
            peripheral_status.configuration_status,
            ConfigurationStatus.INVALID,
        )

        self.assertEqual(
            peripheral_status.availability_status,
            AvailabilityStatus.NOT_APPLICABLE,
        )

        self.assertEqual(
            peripheral_status.verification_status,
            VerificationStatus.NOT_APPLICABLE,
        )

        self.assertIsNotNone(
            peripheral_status.diagnostic_message
        )

        self.assertEqual(
            status.communication_state,
            CommunicationState.NOT_REQUIRED,
        )

    def test_unknown_peripheral_profile_version(self):
        self.mock_get_peripherals.return_value = [
            self.build_installation_record(
                profile_version="99.0.0"
            )
        ]

        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        peripheral_status = self.manager.get_peripheral_status(
            "test-peripheral"
        )

        self.assertEqual(
            peripheral_status.configuration_status,
            ConfigurationStatus.INVALID,
        )

        self.assertIsNotNone(
            peripheral_status.diagnostic_message
        )

    def test_invalid_installation_parameters(self):
        self.mock_get_peripherals.return_value = [
            self.build_installation_record(
                relay_number=-1
            )
        ]

        self.manager.start()

        status = self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        peripheral_status = self.manager.get_peripheral_status(
            "test-peripheral"
        )

        self.assertEqual(
            peripheral_status.configuration_status,
            ConfigurationStatus.INVALID,
        )

        self.assertIsNotNone(
            peripheral_status.diagnostic_message
        )

        self.assertEqual(
            status.communication_state,
            CommunicationState.NOT_REQUIRED,
        )

    def test_installation_failure_isolation(self):
        self.mock_get_peripherals.return_value = [
            self.build_installation_record(
                peripheral_id="invalid-relay",
                relay_number=-1,
            ),
            self.build_installation_record(
                peripheral_id="valid-relay",
                relay_number=1,
            ),
        ]

        self.manager.start()

        status = self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        peripherals = self.manager.get_peripherals()

        self.assertEqual(len(peripherals), 2)

        self.assertEqual(
            peripherals["invalid-relay"].configuration_status,
            ConfigurationStatus.INVALID,
        )

        self.assertEqual(
            peripherals["valid-relay"].configuration_status,
            ConfigurationStatus.CONFIGURED,
        )

        self.assertEqual(
            status.communication_state,
            CommunicationState.DISCONNECTED,
        )

        self.assertIsNone(status.diagnostic_message)

    def test_non_safety_critical_designation(self):
        entry = build_registry_entry(
            self.build_installation_record()
        )

        self.assertIs(
            entry.installation.safety_critical,
            False,
        )

        self.assertEqual(
            entry.runtime_status.configuration_status,
            ConfigurationStatus.CONFIGURED,
        )


    def test_safety_critical_designation(self):
        entry = build_registry_entry(
            self.build_installation_record(
                safety_critical=True,
            )
        )

        self.assertIs(
            entry.installation.safety_critical,
            True,
        )

        self.assertEqual(
            entry.runtime_status.configuration_status,
            ConfigurationStatus.CONFIGURED,
        )


    def test_missing_safety_critical_designation(self):
        record = self.build_installation_record()

        del record["safety_critical"]

        entry = build_registry_entry(record)

        self.assertEqual(
            entry.runtime_status.configuration_status,
            ConfigurationStatus.INVALID,
        )

        self.assertIs(
            entry.installation.safety_critical,
            True,
        )

        self.assertIn(
            "safety_critical must be a boolean",
            entry.runtime_status.diagnostic_message,
        )


    def test_invalid_safety_critical_designation(self):
        for value in ("true", "false", 1, 0, None):
            with self.subTest(value=value):
                entry = build_registry_entry(
                    self.build_installation_record(
                        safety_critical=value,
                    )
                )

                self.assertEqual(
                    entry.runtime_status.configuration_status,
                    ConfigurationStatus.INVALID,
                )

                self.assertEqual(
                    entry.runtime_status.availability_status,
                    AvailabilityStatus.NOT_APPLICABLE,
                )

                self.assertEqual(
                    entry.runtime_status.verification_status,
                    VerificationStatus.NOT_APPLICABLE,
                )

                self.assertIs(
                    entry.installation.safety_critical,
                    True,
                )

                self.assertIn(
                    "safety_critical must be a boolean",
                    entry.runtime_status.diagnostic_message,
                )


    def test_safety_critical_configuration_failure_isolation(self):
        self.mock_get_peripherals.return_value = [
            self.build_installation_record(
                peripheral_id="invalid-relay",
                safety_critical="true",
            ),
            self.build_installation_record(
                peripheral_id="valid-relay",
                relay_number=1,
                safety_critical=True,
            ),
        ]

        self.manager.start()

        status = self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        peripherals = self.manager.get_peripherals()

        self.assertEqual(len(peripherals), 2)

        self.assertEqual(
            peripherals["invalid-relay"].configuration_status,
            ConfigurationStatus.INVALID,
        )

        self.assertEqual(
            peripherals["valid-relay"].configuration_status,
            ConfigurationStatus.CONFIGURED,
        )

        self.assertIsNone(status.diagnostic_message)


    def test_safety_critical_designation_immutable(self):
        record = self.build_installation_record(
            safety_critical=True,
        )

        entry = build_registry_entry(record)

        with self.assertRaises(AttributeError):
            entry.installation.safety_critical = False

        record["safety_critical"] = False

        self.assertIs(
            entry.installation.safety_critical,
            True,
        )


    def test_installation_parameters_immutable(self):
        record = self.build_installation_record(
            relay_number=1
        )

        entry = build_registry_entry(record)

        parameters = entry.installation.installation_parameters

        self.assertEqual(parameters["relay_number"], 1)

        with self.assertRaises(TypeError):
            parameters["relay_number"] = 2

        record["installation_parameters"]["relay_number"] = 3

        self.assertEqual(parameters["relay_number"], 1)

    def test_profile_configuration_immutable(self):
        entry = build_registry_entry(
            self.build_installation_record()
        )

        profile = entry.installation.profile

        with self.assertRaises(TypeError):
            profile["profile_id"] = "modified"

        with self.assertRaises(TypeError):
            profile["operations"]["activate"]["parameters"] = {}

        mechanisms = (
            profile["operations"]["activate"]
            ["execution_mechanisms"]
        )

        self.assertIsInstance(mechanisms, tuple)

    def test_mutable_configuration_copy(self):
        entry = build_registry_entry(
            self.build_installation_record()
        )

        profile = thaw_configuration(
            entry.installation.profile
        )

        self.assertIsInstance(profile, dict)

        mechanisms = (
            profile["operations"]["activate"]
            ["execution_mechanisms"]
        )

        self.assertIsInstance(mechanisms, list)

        mechanisms.clear()

        original_mechanisms = (
            entry.installation.profile["operations"]["activate"]
            ["execution_mechanisms"]
        )

        self.assertEqual(
            original_mechanisms,
            ("MISSION_ITEM_INT", "COMMAND_LONG"),
        )

    def test_peripheral_status_snapshot_isolation(self):
        self.mock_get_peripherals.return_value = [
            self.build_installation_record()
        ]

        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        snapshot = self.manager.get_peripheral_status(
            "test-peripheral"
        )

        snapshot.configuration_status = ConfigurationStatus.INVALID
        snapshot.availability_status = AvailabilityStatus.AVAILABLE
        snapshot.verification_status = VerificationStatus.VERIFIED
        snapshot.diagnostic_message = "External modification"

        current_status = self.manager.get_peripheral_status(
            "test-peripheral"
        )

        self.assertEqual(
            current_status.configuration_status,
            ConfigurationStatus.CONFIGURED,
        )

        self.assertEqual(
            current_status.availability_status,
            AvailabilityStatus.UNKNOWN,
        )

        self.assertEqual(
            current_status.verification_status,
            VerificationStatus.NOT_SUPPORTED,
        )

        self.assertIsNone(current_status.diagnostic_message)

    def test_peripheral_registry_snapshot_isolation(self):
        self.mock_get_peripherals.return_value = [
            self.build_installation_record()
        ]

        self.manager.start()

        self.wait_for_manager_state(
            ManagerState.RUNNING
        )

        snapshot = self.manager.get_peripherals()

        snapshot["test-peripheral"].configuration_status = (
            ConfigurationStatus.INVALID
        )

        snapshot.clear()

        current_registry = self.manager.get_peripherals()

        self.assertEqual(
            set(current_registry),
            {"test-peripheral"},
        )

        self.assertEqual(
            current_registry["test-peripheral"].configuration_status,
            ConfigurationStatus.CONFIGURED,
        )




if __name__ == "__main__":
    unittest.main()


