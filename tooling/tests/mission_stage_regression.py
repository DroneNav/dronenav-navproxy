from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app.navproxy.energy_health import FEET_PER_METER
from app.navproxy.mission_stage.executor import (
    MissionStageExecutor,
    StageStatus,
)
from app.navproxy.mission_stage.flight_handler import (
    FlightOperationHandler,
)


class FlightOperationRegressionTests(TestCase):

    def setUp(self):
        self.handler = FlightOperationHandler()

        self.stage = {
            "name": "test_stage",
            "mission_sequence": 10,
            "parameters": {
                "hold_position": {
                    "latitude": 34.0,
                    "longitude": -84.0,
                    "altitude_meters": 100.0,
                },
                "resume_sequence": 11,
            },
        }

        self.observed_at = datetime.now(timezone.utc)

    def create_executor(self, operation):
        executor = MissionStageExecutor({
            "mission_stage": "test_stage",
            "sequence": [
                {
                    "type": "flight",
                    "operation": operation,
                },
            ],
        })

        executor.start()
        return executor

    def telemetry(self, elapsed=0.0, speed=0.0):
        return SimpleNamespace(
            observed_at=self.observed_at + timedelta(
                seconds=elapsed,
            ),
            latitude=34.0,
            longitude=-84.0,
            absolute_altitude_ft=100.0 * FEET_PER_METER,
            ground_speed_ft_s=speed,
            armed=True,
            heartbeat_active=True,
            flight_mode="AUTO",
        )

    def test_hover_confirmation(self):
        executor = self.create_executor("establish_hover")

        for elapsed in (0.0, 0.5, 1.0, 1.5):
            self.handler.establish_hover(
                executor,
                self.telemetry(elapsed),
                10,
                self.stage,
            )

            self.assertEqual(
                executor.status,
                StageStatus.RUNNING,
            )

        self.handler.establish_hover(
            executor,
            self.telemetry(2.0),
            10,
            self.stage,
        )

        self.assertEqual(
            executor.status,
            StageStatus.COMPLETED,
        )

    def test_hover_timeout(self):
        executor = self.create_executor("establish_hover")

        with patch(
            "app.navproxy.mission_stage.flight_handler.time.monotonic"
        ) as clock:
            clock.return_value = 100.0

            self.handler.establish_hover(
                executor,
                self.telemetry(speed=2.0),
                10,
                self.stage,
            )

            clock.return_value = 130.0

            self.handler.establish_hover(
                executor,
                self.telemetry(30.0, speed=2.0),
                10,
                self.stage,
            )

        self.assertEqual(
            executor.status,
            StageStatus.FAILED,
        )

    def test_mission_resumption(self):
        executor = self.create_executor("resume_mission")
        request_resume = Mock()

        self.handler.resume_mission(
            executor,
            self.telemetry(),
            10,
            self.stage,
            request_resume,
        )

        request_resume.assert_called_once_with(11)

        self.assertEqual(
            executor.status,
            StageStatus.RUNNING,
        )

        self.handler.resume_mission(
            executor,
            self.telemetry(0.5),
            11,
            self.stage,
            request_resume,
        )

        request_resume.assert_called_once_with(11)

        self.assertEqual(
            executor.status,
            StageStatus.COMPLETED,
        )

    def test_mission_resumption_timeout(self):
        executor = self.create_executor("resume_mission")
        request_resume = Mock()

        with patch(
            "app.navproxy.mission_stage.flight_handler.time.monotonic"
        ) as clock:
            clock.return_value = 100.0

            self.handler.resume_mission(
                executor,
                self.telemetry(),
                10,
                self.stage,
                request_resume,
            )

            clock.return_value = 105.0

            self.handler.resume_mission(
                executor,
                self.telemetry(5.0),
                10,
                self.stage,
                request_resume,
            )

        request_resume.assert_called_once_with(11)

        self.assertEqual(
            executor.status,
            StageStatus.FAILED,
        )


class MissionStageControllerRegressionTests(TestCase):

    def test_prepare_without_mission_stages(self):
        from app.navproxy.mission_stage.controller import (
            MissionStageController,
        )

        controller = MissionStageController()

        controller.prepare([], "test_aircraft")

        self.assertTrue(controller.prepared)
        self.assertEqual(controller.get_status(), [])

    def test_reject_unsupported_flight_operation(self):
        from app.navproxy.mission_stage.controller import (
            validate_stage_operations,
        )

        definition = {
            "mission_stage": "test_stage",
            "sequence": [
                {
                    "type": "flight",
                    "operation": "unsupported_operation",
                },
            ],
        }

        with self.assertRaisesRegex(
            ValueError,
            "Unsupported Flight Operation",
        ):
            validate_stage_operations(definition)

    def test_reject_invalid_mission_sequence(self):
        from app.navproxy.mission_stage.parameter_validation import (
            validate_stage_parameters,
        )

        definition = {
            "mission_stage": "test_stage",
            "sequence": [
                {
                    "type": "flight",
                    "operation": "establish_hover",
                },
            ],
        }

        stage = {
            "name": "test_stage",
            "mission_sequence": -1,
        }

        with self.assertRaisesRegex(
            ValueError,
            "Invalid Mission Stage mission_sequence",
        ):
            validate_stage_parameters(stage, definition)


    def test_automatic_stage_initiation(self):
        from app.navproxy.mission_stage.controller import (
            MissionStageController,
        )

        definition = {
            "mission_stage": "test_stage",
            "sequence": [
                {
                    "type": "flight",
                    "operation": "establish_hover",
                },
            ],
        }

        stage = {
            "name": "test_stage",
            "mission_sequence": 10,
            "parameters": {
                "hold_position": {
                    "latitude": 34.0,
                    "longitude": -84.0,
                    "altitude_meters": 100.0,
                },
            },
        }

        controller = MissionStageController()

        with patch(
            "app.navproxy.mission_stage.controller.load_stage_definition",
            return_value=definition,
        ):
            controller.prepare([stage], "test_aircraft")

        telemetry = SimpleNamespace(
            observed_at=datetime.now(timezone.utc),
            latitude=34.0,
            longitude=-84.0,
            absolute_altitude_ft=100.0 * FEET_PER_METER,
            ground_speed_ft_s=0.0,
            armed=True,
            heartbeat_active=True,
            flight_mode="AUTO",
        )

        request_resume = Mock()

        controller.process(telemetry, 9, request_resume)

        self.assertEqual(
            controller.get_status()[0]["status"],
            "pending",
        )

        controller.process(telemetry, 10, request_resume)

        self.assertEqual(
            controller.get_status()[0]["status"],
            "running",
        )

        telemetry.observed_at += timedelta(seconds=1.0)
        controller.process(telemetry, 10, request_resume)

        telemetry.observed_at += timedelta(seconds=1.0)
        controller.process(telemetry, 10, request_resume)

        self.assertEqual(
            controller.get_status()[0]["status"],
            "completed",
        )

        controller.process(telemetry, 10, request_resume)

        self.assertEqual(
            controller.get_status()[0]["status"],
            "completed",
        )

        request_resume.assert_not_called()


    def test_coordinated_package_delivery(self):
        from app.navproxy.mission_stage.controller import (
            MissionStageController,
        )
        from app.navproxy.peripheral.peripheral_constants import (
            OperationStatus as PeripheralOperationStatus,
        )

        manager = Mock()

        manager.submit_operation.side_effect = [
            "activation_id",
            "deactivation_id",
        ]

        manager.get_operation_status.return_value = (
            SimpleNamespace(
                finished_at=datetime.now(timezone.utc),
                status=PeripheralOperationStatus.COMPLETED,
                diagnostic_message=None,
            )
        )

        stage = {
            "name": "package_delivery",
            "mission_sequence": 10,
            "parameters": {
                "hold_position": {
                    "latitude": 34.0,
                    "longitude": -84.0,
                    "altitude_meters": 100.0,
                },
                "resume_sequence": 11,
            },
        }

        controller = MissionStageController(manager)

        with patch(
            "app.navproxy.mission_stage.controller.resolve_peripheral_bindings",
            return_value={
                "delivery_mechanism": "test_peripheral",
            },
        ):
            controller.prepare([stage], "test_aircraft")

        telemetry = SimpleNamespace(
            observed_at=datetime.now(timezone.utc),
            latitude=34.0,
            longitude=-84.0,
            absolute_altitude_ft=100.0 * FEET_PER_METER,
            ground_speed_ft_s=0.0,
            armed=True,
            heartbeat_active=True,
            flight_mode="AUTO",
        )

        request_resume = Mock()

        # Establish hover.
        for index in range(3):
            controller.process(
                telemetry, 10, request_resume
            )
            telemetry.observed_at += timedelta(seconds=1)

        manager.submit_operation.assert_not_called()

        # Activate peripheral.
        controller.process(telemetry, 10, request_resume)

        manager.submit_operation.assert_called_once_with(
            aircraft_peripheral_id="test_peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        # Confirm activation.
        controller.process(telemetry, 10, request_resume)

        # Deactivate peripheral.
        controller.process(telemetry, 10, request_resume)

        self.assertEqual(
            manager.submit_operation.call_count,
            2,
        )

        manager.submit_operation.assert_called_with(
            aircraft_peripheral_id="test_peripheral",
            operation_name="deactivate",
            operation_parameters={},
        )

        request_resume.assert_not_called()

        # Confirm deactivation.
        controller.process(telemetry, 10, request_resume)

        request_resume.assert_not_called()

        # Resume mission.
        controller.process(telemetry, 10, request_resume)

        request_resume.assert_called_once_with(11)

        # Confirm mission resumption.
        controller.process(telemetry, 11, request_resume)

        self.assertEqual(
            controller.get_status()[0]["status"],
            "completed",
        )


    def test_multiple_mission_stages(self):
        from app.navproxy.mission_stage.controller import (
            MissionStageController,
        )

        definition = {
            "mission_stage": "test_stage",
            "sequence": [
                {
                    "type": "flight",
                    "operation": "establish_hover",
                },
            ],
        }

        stages = [
            {
                "name": "test_stage",
                "mission_sequence": sequence,
                "parameters": {
                    "hold_position": {
                        "latitude": 34.0,
                        "longitude": -84.0,
                        "altitude_meters": 100.0,
                    },
                },
            }
            for sequence in (10, 20)
        ]

        controller = MissionStageController()

        with patch(
            "app.navproxy.mission_stage.controller.load_stage_definition",
            return_value=definition,
        ):
            controller.prepare(stages, "test_aircraft")

        telemetry = SimpleNamespace(
            observed_at=datetime.now(timezone.utc),
            latitude=34.0,
            longitude=-84.0,
            absolute_altitude_ft=100.0 * FEET_PER_METER,
            ground_speed_ft_s=0.0,
            armed=True,
            heartbeat_active=True,
            flight_mode="AUTO",
        )

        request_resume = Mock()

        def statuses():
            return [
                stage["status"]
                for stage in controller.get_status()
            ]

        self.assertEqual(statuses(), ["pending", "pending"])

        controller.process(telemetry, 10, request_resume)

        self.assertEqual(statuses(), ["running", "pending"])

        for _ in range(2):
            telemetry.observed_at += timedelta(seconds=1)
            controller.process(telemetry, 10, request_resume)

        self.assertEqual(statuses(), ["completed", "pending"])

        telemetry.observed_at += timedelta(seconds=1)
        controller.process(telemetry, 20, request_resume)

        self.assertEqual(statuses(), ["completed", "running"])

        for _ in range(2):
            telemetry.observed_at += timedelta(seconds=1)
            controller.process(telemetry, 20, request_resume)

        self.assertEqual(statuses(), ["completed", "completed"])

        request_resume.assert_not_called()


    def test_stage_interruption(self):
        from app.navproxy.mission_stage.controller import (
            MissionStageController,
        )

        definition = {
            "mission_stage": "test_stage",
            "sequence": [
                {
                    "type": "flight",
                    "operation": "resume_mission",
                },
            ],
        }

        stage = {
            "name": "test_stage",
            "mission_sequence": 10,
            "parameters": {
                "resume_sequence": 11,
            },
        }

        controller = MissionStageController()

        with patch(
            "app.navproxy.mission_stage.controller.load_stage_definition",
            return_value=definition,
        ):
            controller.prepare([stage], "test_aircraft")

        telemetry = SimpleNamespace(
            armed=True,
            heartbeat_active=True,
            flight_mode="AUTO",
        )

        request_resume = Mock()

        controller.process(telemetry, 10, request_resume)

        self.assertEqual(
            controller.get_status()[0]["status"],
            "running",
        )

        controller.interrupt("Test interruption.")

        status = controller.get_status()[0]

        self.assertEqual(status["status"], "interrupted")

        self.assertEqual(
            status["diagnostic_message"],
            "Test interruption.",
        )

        controller.process(telemetry, 10, request_resume)
        controller.process(telemetry, 11, request_resume)

        self.assertEqual(
            controller.get_status()[0]["status"],
            "interrupted",
        )

        request_resume.assert_called_once_with(11)


    def test_peripheral_operation_failure(self):
        from app.navproxy.mission_stage.controller import (
            MissionStageController,
        )
        from app.navproxy.peripheral.peripheral_constants import (
            OperationStatus as PeripheralOperationStatus,
        )

        manager = Mock()
        manager.submit_operation.return_value = "activation_id"
        manager.get_peripherals.return_value = {
            "test_peripheral": SimpleNamespace(
                installation=SimpleNamespace(
                    safety_critical=False,
                ),
            ),
        }

        manager.get_operation_status.return_value = (
            SimpleNamespace(
                finished_at=datetime.now(timezone.utc),
                status=PeripheralOperationStatus.FAILED,
                diagnostic_message="Activation failed.",
            )
        )

        stage = {
            "name": "package_delivery",
            "mission_sequence": 10,
            "parameters": {
                "hold_position": {
                    "latitude": 34.0,
                    "longitude": -84.0,
                    "altitude_meters": 100.0,
                },
                "resume_sequence": 11,
            },
        }

        controller = MissionStageController(manager)

        with patch(
            "app.navproxy.mission_stage.controller.resolve_peripheral_bindings",
            return_value={
                "delivery_mechanism": "test_peripheral",
            },
        ):
            controller.prepare([stage], "test_aircraft")

        telemetry = SimpleNamespace(
            observed_at=datetime.now(timezone.utc),
            latitude=34.0,
            longitude=-84.0,
            absolute_altitude_ft=100.0 * FEET_PER_METER,
            ground_speed_ft_s=0.0,
            armed=True,
            heartbeat_active=True,
            flight_mode="AUTO",
        )

        request_resume = Mock()
        context = Mock()

        log_patcher = patch(
            "app.navproxy.mission_stage.controller.append_flight_log"
        )
        flight_log = log_patcher.start()
        self.addCleanup(log_patcher.stop)

        # Establish hover.
        for _ in range(3):
            controller.process(telemetry, 10, request_resume, context)
            telemetry.observed_at += timedelta(seconds=1)

        # Submit activation.
        controller.process(telemetry, 10, request_resume, context)

        # Receive activation failure.
        controller.process(telemetry, 10, request_resume, context)

        status = controller.get_status()[0]

        self.assertEqual(status["status"], "failed")
        self.assertEqual(status["operation_status"], "failed")
        self.assertEqual(status["current_operation"], "activate")
        self.assertEqual(
            status["diagnostic_message"],
            "Activation failed.",
        )

        # Verify that normal dispatch does not continue.
        for _ in range(3):
            controller.process(telemetry, 10, request_resume, context)

        manager.submit_operation.assert_called_once_with(
            aircraft_peripheral_id="test_peripheral",
            operation_name="activate",
            operation_parameters={},
        )

        request_resume.assert_called_once_with(11)

        flight_log.assert_called_once()
        self.assertEqual(
            flight_log.call_args.kwargs["event_type"],
            "Mission Stage Failed",
        )
        self.assertEqual(
            flight_log.call_args.kwargs["message"],
            "Activation failed.",
        )

        self.assertEqual(
            controller.get_status()[0]["status"],
            "failed",
        )


