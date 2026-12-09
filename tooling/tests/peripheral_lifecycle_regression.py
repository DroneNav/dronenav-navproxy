"""Regression tests for process-level Peripheral Manager integration."""

from __future__ import annotations

import unittest

from unittest.mock import Mock, patch

from app.navproxy import __main__ as launcher

from app.navproxy.exceptions import NavproxyShutdown
from app.navproxy.peripheral import lifecycle
from app.navproxy.peripheral.models import (
    PeripheralCommunicationConfiguration,
)

from app.navproxy import execution_service


class PeripheralInitializationTests(unittest.TestCase):

    def setUp(self) -> None:
        self.flight_id = "test-flight"
        self.aircraft_id = "test-aircraft"

        flight_patcher = patch.object(
            lifecycle,
            "get_flight_by_id",
        )

        manager_patcher = patch.object(
            lifecycle,
            "PeripheralManager",
        )

        self.get_flight = flight_patcher.start()
        self.manager = manager_patcher.start()

        self.addCleanup(flight_patcher.stop)
        self.addCleanup(manager_patcher.stop)

        self.get_flight.return_value = {
            "flight_id": self.flight_id,
            "aircraft_id": self.aircraft_id,
        }

    def test_initialize_with_communication(self) -> None:
        connection = "tcp:127.0.0.1:15763"

        with patch.object(
            lifecycle,
            "PERIPHERAL_CONNECTION",
            connection,
        ):
            result = lifecycle.initialize_peripheral_manager(
                self.flight_id
            )

        self.get_flight.assert_called_once_with(
            self.flight_id
        )

        self.manager.assert_called_once_with(
            aircraft_id=self.aircraft_id,
            communication_configuration=(
                PeripheralCommunicationConfiguration(
                    connection_string=connection,
                    source_system=lifecycle.PERIPHERAL_SOURCE_SYSTEM,
                    source_component=lifecycle.PERIPHERAL_SOURCE_COMPONENT,
                )
            ),
        )

        self.assertIs(
            result,
            self.manager.return_value,
        )

        result.start.assert_not_called()

    def test_initialize_without_communication(self) -> None:
        with patch.object(
            lifecycle,
            "PERIPHERAL_CONNECTION",
            None,
        ):
            result = lifecycle.initialize_peripheral_manager(
                self.flight_id
            )

        self.manager.assert_called_once_with(
            aircraft_id=self.aircraft_id,
            communication_configuration=None,
        )

        self.assertIs(
            result,
            self.manager.return_value,
        )

        result.start.assert_not_called()

    def test_missing_flight(self) -> None:
        self.get_flight.return_value = None

        with self.assertLogs(
            lifecycle.LOGGER,
            level="ERROR",
        ):
            result = lifecycle.initialize_peripheral_manager(
                self.flight_id
            )

        self.assertIsNone(result)
        self.manager.assert_not_called()

    def test_missing_aircraft_identity(self) -> None:
        self.get_flight.return_value = {
            "flight_id": self.flight_id,
        }

        with self.assertLogs(
            lifecycle.LOGGER,
            level="ERROR",
        ):
            result = lifecycle.initialize_peripheral_manager(
                self.flight_id
            )

        self.assertIsNone(result)
        self.manager.assert_not_called()

    def test_initialization_failure_isolated(self) -> None:
        self.get_flight.side_effect = RuntimeError(
            "Simulated Flight retrieval failure."
        )

        with self.assertLogs(
            lifecycle.LOGGER,
            level="ERROR",
        ):
            result = lifecycle.initialize_peripheral_manager(
                self.flight_id
            )

        self.assertIsNone(result)
        self.manager.assert_not_called()

    def test_shutdown_exception_propagated(self) -> None:
        self.get_flight.side_effect = NavproxyShutdown(
            "Simulated termination request."
        )

        with self.assertRaises(NavproxyShutdown):
            lifecycle.initialize_peripheral_manager(
                self.flight_id
            )

        self.manager.assert_not_called()


class PeripheralProcessLifecycleTests(unittest.TestCase):

    def setUp(self) -> None:
        self.manager = Mock()

        self.arguments = launcher.argparse.Namespace(
            flight_execution_id="test-execution",
            flight_id="test-flight",
            preflight_seconds=10,
            flight_seconds=60,
            connection="tcp:127.0.0.1:15762",
            execution_mode="scheduled",
        )

        dependencies = {
            "_parse_arguments": self.arguments,
            "initialize_peripheral_manager": self.manager,
            "run_navproxy_process": None,
            "run_reusable_navproxy_process": None,
        }

        for name, return_value in dependencies.items():
            patcher = patch.object(
                launcher,
                name,
                return_value=return_value,
            )

            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

        for name in ("signal", "pthread_sigmask"):
            patcher = patch.object(
                launcher.signal,
                name,
            )

            patcher.start()
            self.addCleanup(patcher.stop)

        logging_patcher = patch.object(
            launcher.logging,
            "basicConfig",
        )

        logging_patcher.start()
        self.addCleanup(logging_patcher.stop)

    def test_scheduled_execution(self) -> None:
        sequence = Mock()

        sequence.attach_mock(
            self.manager.start,
            "start",
        )

        sequence.attach_mock(
            self.run_navproxy_process,
            "execute",
        )

        sequence.attach_mock(
            self.manager.stop,
            "stop",
        )

        launcher.main()

        self.initialize_peripheral_manager.assert_called_once_with(
            flight_id="test-flight",
        )

        self.run_navproxy_process.assert_called_once_with(
            flight_execution_id="test-execution",
            flight_id="test-flight",
            preflight_seconds=10,
            flight_seconds=60,
            connection_string="tcp:127.0.0.1:15762",
            peripheral_manager=self.manager,
        )

        self.run_reusable_navproxy_process.assert_not_called()

        self.assertEqual(
            [entry[0] for entry in sequence.mock_calls],
            ["start", "execute", "stop"],
        )

    def test_reusable_execution(self) -> None:
        self.arguments.execution_mode = "reusable"

        launcher.main()

        self.manager.start.assert_called_once_with()
        self.manager.stop.assert_called_once_with()

        self.run_reusable_navproxy_process.assert_called_once_with(
            flight_execution_id="test-execution",
            flight_id="test-flight",
            preflight_seconds=10,
            flight_seconds=60,
            peripheral_manager=self.manager,
        )

        self.run_navproxy_process.assert_not_called()

    def test_initialization_failure(self) -> None:
        self.initialize_peripheral_manager.return_value = None

        launcher.main()

        self.run_navproxy_process.assert_called_once()

        self.assertIsNone(
            self.run_navproxy_process.call_args.kwargs[
                "peripheral_manager"
            ]
        )

        self.manager.start.assert_not_called()
        self.manager.stop.assert_not_called()

    def test_startup_failure(self) -> None:
        self.manager.start.side_effect = RuntimeError(
            "Simulated startup failure."
        )

        with self.assertLogs(level="ERROR"):
            launcher.main()

        self.run_navproxy_process.assert_called_once()
        self.manager.stop.assert_called_once_with()

    def test_execution_failure(self) -> None:
        self.run_navproxy_process.side_effect = RuntimeError(
            "Simulated execution failure."
        )

        with self.assertRaises(RuntimeError):
            launcher.main()

        self.manager.stop.assert_called_once_with()

    def test_execution_shutdown(self) -> None:
        self.run_navproxy_process.side_effect = NavproxyShutdown(
            "Simulated termination request."
        )

        with self.assertRaises(NavproxyShutdown):
            launcher.main()

        self.manager.stop.assert_called_once_with()

    def test_startup_shutdown(self) -> None:
        self.manager.start.side_effect = NavproxyShutdown(
            "Simulated startup termination."
        )

        with self.assertRaises(NavproxyShutdown):
            launcher.main()

        self.run_navproxy_process.assert_not_called()
        self.manager.stop.assert_called_once_with()

    def test_cleanup_failure(self) -> None:
        self.manager.stop.side_effect = RuntimeError(
            "Simulated cleanup failure."
        )

        with self.assertLogs(level="ERROR"):
            launcher.main()

        self.run_navproxy_process.assert_called_once()
        self.manager.stop.assert_called_once_with()


class PeripheralMultiLegTests(unittest.TestCase):

    def test_manager_continuity_across_legs(self) -> None:
        manager = Mock()

        child_execution = {
            "flight_execution_id": "second-execution",
            "aviator_id": "test-aviator",
            "aircraft_id": "test-aircraft",
        }

        with (
            patch.object(
                execution_service,
                "load_next_flight_execution",
                side_effect=[child_execution, None],
            ),
            patch.object(
                execution_service,
                "_execute_flight_execution",
                return_value=Mock(completed=True),
            ) as execute,
            patch.object(
                execution_service,
                "release_route_slot",
                return_value=1,
            ) as release,
            patch.object(
                execution_service,
                "wait_for_via_resume",
                return_value=child_execution,
            ) as wait,
            patch.object(
                execution_service,
                "dispatch_child_flight_execution",
                return_value={
                    "flight_id": "second-flight",
                },
            ) as dispatch,
        ):
            execution_service.run_navproxy_process(
                flight_execution_id="first-execution",
                flight_id="first-flight",
                preflight_seconds=10,
                flight_seconds=60,
                connection_string="tcp:127.0.0.1:15762",
                peripheral_manager=manager,
            )

        self.assertEqual(execute.call_count, 2)

        first = execute.call_args_list[0].kwargs
        second = execute.call_args_list[1].kwargs

        self.assertIs(
            first["peripheral_manager"],
            manager,
        )

        self.assertIs(
            second["peripheral_manager"],
            manager,
        )

        self.assertEqual(
            first["flight_execution_id"],
            "first-execution",
        )

        self.assertEqual(
            second["flight_execution_id"],
            "second-execution",
        )

        self.assertEqual(
            first["flight_id"],
            "first-flight",
        )

        self.assertEqual(
            second["flight_id"],
            "second-flight",
        )

        self.assertFalse(
            first["is_final_flight_execution"]
        )

        self.assertTrue(
            second["is_final_flight_execution"]
        )

        self.assertEqual(release.call_count, 2)

        wait.assert_called_once()

        dispatch.assert_called_once_with(
            flight_execution_id="second-execution",
            aviator_id="test-aviator",
            aircraft_id="test-aircraft",
        )

        manager.start.assert_not_called()
        manager.stop.assert_not_called()


if __name__ == "__main__":
    unittest.main()

