"""Regression tests for independent peripheral communications."""

import unittest
import socket

from unittest.mock import Mock, patch

from time import monotonic, sleep
from importlib import import_module

from pymavlink import mavutil

from app.navproxy.peripheral.manager import PeripheralManager

from app.navproxy.peripheral.transport_writer import (
    PeripheralTransportUnavailableError,
    PeripheralTransmissionUncertainError,
)

from app.navproxy.peripheral.communication import (
    PeripheralCommunication,
)

from app.navproxy.peripheral.models import (
    PeripheralCommunicationConfiguration,
)

from app.navproxy.peripheral.peripheral_constants import (
    ManagerState,
    CommunicationState,
)


class PeripheralCommunicationRegressionTests(unittest.TestCase):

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

        self.addCleanup(configuration_patcher.stop)

        self.connection = Mock()
        self.connection.port = None
        self.connection.recv_match.return_value = None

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
                heartbeat_timeout_seconds=0.5,
                reconnect_interval_seconds=0.2,
            )
        )

        self.manager = PeripheralManager(
            aircraft_id="test-aircraft",
            communication_configuration=self.configuration,
        )

        self.addCleanup(self.manager.stop)

    def wait_for_communication_state(
        self,
        expected_state,
        timeout=3.0,
    ):
        deadline = monotonic() + timeout

        while monotonic() < deadline:
            status = self.manager.get_status()

            if status.communication_state == expected_state:
                return status

            if status.manager_state == ManagerState.FAILED:
                self.fail(status.diagnostic_message)

            sleep(0.01)

        self.fail(
            f"Expected communication state {expected_state}, "
            f"received "
            f"{self.manager.get_status().communication_state}"
        )

    def build_heartbeat(
        self,
        source_system=1,
        source_component=1,
        autopilot=mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA,
    ):
        message = Mock()

        message.get_type.return_value = "HEARTBEAT"
        message.get_srcSystem.return_value = source_system
        message.get_srcComponent.return_value = source_component
        message.autopilot = autopilot

        return message

    def test_connection_establishment(self):
        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        status = self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.assertEqual(
            status.manager_state,
            ManagerState.RUNNING,
        )

        self.assertIsNotNone(status.last_connection_at)
        self.assertIsNotNone(status.last_heartbeat_at)
        self.assertIsNone(
            status.communication_diagnostic_message
        )


    def test_unexpected_communication_close_failure(self):
        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.connection.close.side_effect = RuntimeError(
            "Simulated communication close failure."
        )

        self.manager.stop()

        status = self.manager.get_status()

        self.assertEqual(
            status.manager_state,
            ManagerState.FAILED,
        )

        self.assertEqual(
            status.communication_state,
            CommunicationState.DISCONNECTED,
        )

        self.assertIsNotNone(status.started_at)
        self.assertIsNotNone(status.stopped_at)
        self.assertIsNotNone(status.last_disconnection_at)

        expected_diagnostic = (
            "Peripheral communication cleanup error: "
            "RuntimeError: Simulated communication close failure."
        )

        self.assertEqual(
            status.diagnostic_message,
            expected_diagnostic,
        )

        self.assertEqual(
            status.communication_diagnostic_message,
            expected_diagnostic,
        )

        self.assertIsNone(
            self.manager._connection_opened_at
        )

        self.assertIsNone(
            self.manager._last_heartbeat_monotonic
        )

        self.connection.close.assert_called_once()


    def test_connection_configuration(self):
        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.mock_connect.assert_called_once_with(
            "tcp:127.0.0.1:5763",
            source_system=255,
            source_component=191,
            autoreconnect=False,
            retries=1,
        )


    def test_mavlink2_protocol_isolation(self):
        original_dialect = mavutil.mavlink
        original_dialect_name = mavutil.current_dialect
        original_wire_version = (
            mavutil.mavlink.WIRE_PROTOCOL_VERSION
        )

        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.assertEqual(
            self.connection.WIRE_PROTOCOL_VERSION,
            "2.0",
        )

        self.assertEqual(
            self.connection.mav.srcSystem,
            255,
        )

        self.assertEqual(
            self.connection.mav.srcComponent,
            191,
        )

        self.assertFalse(
            self.connection.first_byte
        )

        self.assertEqual(
            type(self.connection.mav).__module__,
            f"pymavlink.dialects.v20.{original_dialect_name}",
        )

        self.assertIs(
            mavutil.mavlink,
            original_dialect,
        )

        self.assertEqual(
            mavutil.current_dialect,
            original_dialect_name,
        )

        self.assertEqual(
            mavutil.mavlink.WIRE_PROTOCOL_VERSION,
            original_wire_version,
        )


    def test_encoder_initialization_failure(self):
        communication = PeripheralCommunication(
            self.configuration
        )

        dialect = Mock()
        dialect.MAVLink.side_effect = RuntimeError(
            "Encoder initialization failed"
        )

        with patch(
            "app.navproxy.peripheral.communication.import_module",
            return_value=dialect,
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "Encoder initialization failed",
            ):
                communication.open()

        self.assertFalse(communication.is_open())
        self.connection.close.assert_called_once()


    def test_native_command_transmission(self):
        communication = PeripheralCommunication(
            self.configuration
        )

        self.addCleanup(communication.close)

        port = Mock(spec=socket.socket)
        port.type = socket.SOCK_STREAM
        port.fileno.return_value = 10
        port.gettimeout.return_value = 0.0
        port.send.side_effect = len

        self.connection.port = port

        communication.open()

        native_command = {
            "message": "COMMAND_LONG",
            "target_system": 1,
            "target_component": 1,
            "command": 181,
            "confirmation": 0,
            "param1": 2.0,
            "param2": 1.0,
            "param3": 0.0,
            "param4": 0.0,
            "param5": 0.0,
            "param6": 0.0,
            "param7": 0.0,
        }

        communication.transmit_command(native_command)

        port.send.assert_called_once()

        packet = port.send.call_args.args[0]

        self.assertEqual(packet[0], 0xFD)

        dialect = import_module(
            f"pymavlink.dialects.v20.{mavutil.current_dialect}"
        )

        decoder = dialect.MAVLink(None)
        message = decoder.parse_char(packet)

        self.assertIsNotNone(message)
        self.assertEqual(message.get_type(), "COMMAND_LONG")
        self.assertEqual(message.get_srcSystem(), 255)
        self.assertEqual(message.get_srcComponent(), 191)

        for field, value in native_command.items():
            if field != "message":
                self.assertEqual(
                    getattr(message, field),
                    value,
                )

        port.send.reset_mock()
        port.send.side_effect = OSError(
            "Simulated transmission failure"
        )

        with self.assertRaises(
            PeripheralTransmissionUncertainError
        ):
            communication.transmit_command(native_command)

        port.send.assert_called_once()

        port.send.reset_mock()
        port.send.side_effect = None

        self.connection.port = None

        with self.assertRaises(
            PeripheralTransportUnavailableError
        ):
            communication.transmit_command(native_command)

        port.send.assert_not_called()


    def test_connection_without_heartbeat(self):
        self.manager.start()

        status = self.wait_for_communication_state(
            CommunicationState.CONNECTING
        )

        self.assertIsNone(status.last_connection_at)
        self.assertIsNone(status.last_heartbeat_at)


    def test_initial_heartbeat_timeout(self):
        self.manager.start()

        status = self.wait_for_communication_state(
            CommunicationState.RECONNECTING
        )

        self.assertEqual(
            status.manager_state,
            ManagerState.RUNNING,
        )

        self.assertIsNone(status.last_connection_at)

        self.assertIn(
            "Timed out waiting for initial",
            status.communication_diagnostic_message,
        )

        self.connection.close.assert_called()


    def test_non_autopilot_heartbeat_ignored(self):
        self.connection.recv_match.return_value = (
            self.build_heartbeat(
                autopilot=mavutil.mavlink.MAV_AUTOPILOT_INVALID,
            )
        )

        self.manager.start()

        status = self.wait_for_communication_state(
            CommunicationState.RECONNECTING
        )

        self.assertIsNone(status.last_heartbeat_at)
        self.assertIsNone(status.last_connection_at)


    def test_non_autopilot_component_ignored(self):
        self.connection.recv_match.return_value = (
            self.build_heartbeat(
                source_component=190,
            )
        )

        self.manager.start()

        status = self.wait_for_communication_state(
            CommunicationState.RECONNECTING
        )

        self.assertIsNone(status.last_heartbeat_at)
        self.assertIsNone(status.last_connection_at)


    def test_different_flight_controller_ignored(self):
        self.connection.recv_match.return_value = (
            self.build_heartbeat(source_system=1)
        )

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.connection.recv_match.return_value = (
            self.build_heartbeat(source_system=2)
        )

        status = self.wait_for_communication_state(
            CommunicationState.RECONNECTING
        )

        self.assertEqual(
            status.manager_state,
            ManagerState.RUNNING,
        )

        self.assertIn(
            "Flight controller heartbeat lost",
            status.communication_diagnostic_message,
        )


    def test_connection_failure_recovery(self):
        self.mock_connect.side_effect = [
            ConnectionRefusedError("Connection refused"),
            self.connection,
        ]

        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        status = self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.assertEqual(
            status.manager_state,
            ManagerState.RUNNING,
        )

        self.assertEqual(self.mock_connect.call_count, 2)

        self.assertIsNone(
            status.communication_diagnostic_message
        )


    def test_heartbeat_loss_and_recovery(self):
        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        initial_status = self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.connection.recv_match.return_value = None

        disconnected_status = self.wait_for_communication_state(
            CommunicationState.RECONNECTING
        )

        self.assertIsNotNone(
            disconnected_status.last_disconnection_at
        )

        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        recovered_status = self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.assertGreater(
            recovered_status.last_connection_at,
            initial_status.last_connection_at,
        )

        self.assertIsNone(
            recovered_status.communication_diagnostic_message
        )

        self.assertEqual(self.mock_connect.call_count, 2)

        self.assertEqual(
            self.mock_connect.call_args_list[0],
            self.mock_connect.call_args_list[1],
        )


    def test_reception_error_recovery(self):
        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.connection.recv_match.side_effect = (
            ConnectionResetError("Connection reset")
        )

        status = self.wait_for_communication_state(
            CommunicationState.RECONNECTING
        )

        self.assertIn(
            "Connection reset",
            status.communication_diagnostic_message,
        )

        self.connection.recv_match.side_effect = None

        status = self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.assertEqual(
            status.manager_state,
            ManagerState.RUNNING,
        )

        self.assertIsNone(
            status.communication_diagnostic_message
        )


    def test_communication_shutdown(self):
        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.manager.stop()

        status = self.manager.get_status()

        self.assertEqual(
            status.manager_state,
            ManagerState.STOPPED,
        )

        self.assertEqual(
            status.communication_state,
            CommunicationState.DISCONNECTED,
        )

        self.assertIsNotNone(status.last_disconnection_at)

        self.connection.close.assert_called_once()


    def test_no_peripherals_no_connection(self):
        self.mock_get_peripherals.return_value = []

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.NOT_REQUIRED
        )

        self.manager.stop()

        self.mock_connect.assert_not_called()
        self.connection.close.assert_not_called()


    def test_configuration_not_reloaded_on_recovery(self):
        self.mock_connect.side_effect = [
            ConnectionRefusedError("Connection refused"),
            self.connection,
        ]

        self.connection.recv_match.return_value = (
            self.build_heartbeat()
        )

        self.manager.start()

        self.wait_for_communication_state(
            CommunicationState.CONNECTED
        )

        self.mock_get_peripherals.assert_called_once_with(
            "test-aircraft"
        )

        self.assertEqual(self.mock_connect.call_count, 2)


