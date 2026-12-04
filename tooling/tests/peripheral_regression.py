"""Regression tests for declarative Peripheral Profile processing."""

from __future__ import annotations

import unittest

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from app.navproxy.peripheral.profile_loader import (
    PeripheralProfileLoadError,
    load_profile,
    load_profile_repository,
    resolve_profile,
)

from app.navproxy.peripheral.profile_validator import (
    PeripheralProfileValidationError,
    PeripheralParameterValidationError,
    PeripheralOperationValidationError,
    validate_profile,
)

from app.navproxy.peripheral.operation_resolver import (
    resolve_operation,
)

from app.navproxy.tooling.compile_command import (
    compile_command,
    load_yaml_file,
)

from app.navproxy.tooling.emit_mission_item_int import (
    emit_mission_item_int,
)

from app.navproxy.tooling.emit_command_long import (
    emit_command_long,
)

from app.navproxy.tooling.tests.command_regression import (
    METADATA_PATH,
)


class PeripheralRegressionTests(unittest.TestCase):
    """Test declarative peripheral processing."""

    @classmethod
    def setUpClass(cls):
        cls.command_metadata = load_yaml_file(METADATA_PATH)

    def setUp(self):
        self.profile = resolve_profile(
            "generic_relay",
            "1.0.0",
        )

        self.installation_configuration = {
            "relay_number": 0,
        }


    def test_profile_resolution(self):
        self.assertEqual(
            self.profile["profile_id"],
            "generic_relay",
        )

        self.assertEqual(
            self.profile["profile_version"],
            "1.0.0",
        )

    def test_unknown_profile(self):
        with self.assertRaises(PeripheralProfileLoadError):
            resolve_profile(
                "nonexistent_profile",
                "1.0.0",
            )

    def test_unknown_profile_version(self):
        with self.assertRaises(PeripheralProfileLoadError):
            resolve_profile(
                "generic_relay",
                "2.0.0",
            )

    def test_duplicate_profile_identity(self):
        with TemporaryDirectory() as directory:
            profile_directory = Path(directory)

            content = (
                "profile_id: duplicate_profile\n"
                'profile_version: "1.0.0"\n'
            )

            for filename in ("first.yaml", "second.yaml"):
                (profile_directory / filename).write_text(
                    content,
                    encoding="utf-8",
                )

            with self.assertRaises(PeripheralProfileLoadError):
                load_profile_repository(profile_directory)

    def test_invalid_yaml(self):
        with TemporaryDirectory() as directory:
            profile_path = Path(directory) / "invalid.yaml"

            profile_path.write_text(
                "profile_id: [",
                encoding="utf-8",
            )

            with self.assertRaises(PeripheralProfileLoadError):
                load_profile(profile_path)

    def test_missing_profile_version(self):
        with TemporaryDirectory() as directory:
            profile_path = Path(directory) / "invalid.yaml"

            profile_path.write_text(
                "profile_id: incomplete_profile\n",
                encoding="utf-8",
            )

            with self.assertRaises(PeripheralProfileLoadError):
                load_profile(profile_path)

    def test_valid_profile(self):
        validate_profile(
            profile=self.profile,
            command_metadata=self.command_metadata,
        )

    def test_missing_required_profile_field(self):
        del self.profile["communication"]

        with self.assertRaises(PeripheralProfileValidationError):
            validate_profile(
                profile=self.profile,
                command_metadata=self.command_metadata,
            )

    def test_unsupported_communication_protocol(self):
        self.profile["communication"]["protocol"] = "unsupported"

        with self.assertRaises(PeripheralProfileValidationError):
            validate_profile(
                profile=self.profile,
                command_metadata=self.command_metadata,
            )

    def test_unsupported_execution_mechanism(self):
        self.profile["operations"]["activate"][
            "execution_mechanisms"
        ] = ["COMMAND_INT"]

        with self.assertRaises(PeripheralProfileValidationError):
            validate_profile(
                profile=self.profile,
                command_metadata=self.command_metadata,
            )

    def test_unknown_command_reference(self):
        self.profile["operations"]["activate"]["command"][
            "name"
        ] = "MAV_CMD_NONEXISTENT"

        with self.assertRaises(PeripheralProfileValidationError):
            validate_profile(
                profile=self.profile,
                command_metadata=self.command_metadata,
            )

    def test_unsupported_command_emission(self):
        self.profile["operations"]["activate"]["command"][
            "name"
        ] = "MAV_CMD_NAV_WAYPOINT"

        with self.assertRaisesRegex(
            PeripheralProfileValidationError,
            "does not support execution mechanism",
        ):
            validate_profile(
                profile=self.profile,
                command_metadata=self.command_metadata,
            )

    def test_invalid_installation_parameter_reference(self):
        self.profile["operations"]["activate"]["command"][
            "parameters"
        ]["relay_number"]["parameter"] = "undefined_parameter"

        with self.assertRaises(PeripheralProfileValidationError):
            validate_profile(
                profile=self.profile,
                command_metadata=self.command_metadata,
            )

    def test_invalid_constant_value(self):
        self.profile["operations"]["activate"]["command"][
            "parameters"
        ]["relay_state"]["value"] = 2

        with self.assertRaises(PeripheralProfileValidationError):
            validate_profile(
                profile=self.profile,
                command_metadata=self.command_metadata,
            )

    def test_missing_required_command_mapping(self):
        del self.profile["operations"]["activate"]["command"][
            "parameters"
        ]["relay_state"]

        with self.assertRaises(PeripheralProfileValidationError):
            validate_profile(
                profile=self.profile,
                command_metadata=self.command_metadata,
            )

    def resolve_relay_operation(
        self,
        *,
        operation_name="activate",
        execution_mechanism="MISSION_ITEM_INT",
        installation_configuration=None,
        operation_parameters=None,
    ):
        return resolve_operation(
            profile=self.profile,
            installation_configuration=(
                self.installation_configuration
                if installation_configuration is None
                else installation_configuration
            ),
            operation_name=operation_name,
            operation_parameters=(
                {}
                if operation_parameters is None
                else operation_parameters
            ),
            execution_mechanism=execution_mechanism,
            command_metadata=self.command_metadata,
        )

    def test_missing_installation_parameter(self):
        with self.assertRaises(PeripheralParameterValidationError):
            self.resolve_relay_operation(
                installation_configuration={},
            )

    def test_invalid_installation_parameter_type(self):
        with self.assertRaises(PeripheralParameterValidationError):
            self.resolve_relay_operation(
                installation_configuration={"relay_number": "0"},
            )

    def test_invalid_installation_parameter_value(self):
        with self.assertRaises(PeripheralParameterValidationError):
            self.resolve_relay_operation(
                installation_configuration={"relay_number": -1},
            )

    def test_boolean_installation_parameter(self):
        with self.assertRaises(PeripheralParameterValidationError):
            self.resolve_relay_operation(
                installation_configuration={"relay_number": True},
            )

    def test_unknown_installation_parameter(self):
        with self.assertRaises(PeripheralParameterValidationError):
            self.resolve_relay_operation(
                installation_configuration={
                    "relay_number": 0,
                    "unknown_parameter": 1,
                },
            )

    def test_unsupported_operation(self):
        with self.assertRaises(PeripheralOperationValidationError):
            self.resolve_relay_operation(
                operation_name="unsupported",
            )

    def test_unsupported_requested_execution_mechanism(self):
        with self.assertRaises(PeripheralOperationValidationError):
            self.resolve_relay_operation(
                execution_mechanism="COMMAND_INT",
            )

    def test_undeclared_requested_execution_mechanism(self):
        self.profile["operations"]["activate"][
            "execution_mechanisms"
        ] = ["MISSION_ITEM_INT"]

        with self.assertRaises(PeripheralOperationValidationError):
            self.resolve_relay_operation(
                execution_mechanism="COMMAND_LONG",
            )

    def test_unknown_operation_parameter(self):
        with self.assertRaises(PeripheralParameterValidationError):
            self.resolve_relay_operation(
                operation_parameters={"unknown_parameter": 1},
            )

    def test_relay_operation_resolution(self):
        for operation_name, expected_state in (
            ("activate", 1),
            ("deactivate", 0),
        ):
            with self.subTest(operation=operation_name):
                command_instance = self.resolve_relay_operation(
                    operation_name=operation_name,
                    installation_configuration={"relay_number": 2},
                )

                self.assertEqual(
                    command_instance,
                    {
                        "command": "MAV_CMD_DO_SET_RELAY",
                        "parameters": {
                            "relay_number": 2,
                            "relay_state": expected_state,
                        },
                    },
                )

    def test_relay_mission_emission(self):
        for operation_name, expected_state in (
            ("activate", 1),
            ("deactivate", 0),
        ):
            with self.subTest(operation=operation_name):
                command_instance = self.resolve_relay_operation(
                    operation_name=operation_name,
                    execution_mechanism="MISSION_ITEM_INT",
                    installation_configuration={"relay_number": 2},
                )

                compiled_command = compile_command(
                    self.command_metadata,
                    command_instance,
                    emission_message="MISSION_ITEM_INT",
                )

                message = emit_mission_item_int(compiled_command)

                self.assertEqual(
                    message,
                    {
                        "message": "MISSION_ITEM_INT",
                        "target_system": 1,
                        "target_component": 1,
                        "seq": 0,
                        "frame": 2,
                        "command": 181,
                        "current": 0,
                        "autocontinue": 1,
                        "param1": 2.0,
                        "param2": float(expected_state),
                        "param3": 0.0,
                        "param4": 0.0,
                        "x": 0,
                        "y": 0,
                        "z": 0.0,
                        "mission_type": 0,
                    },
                )

    def test_relay_command_long_emission(self):
        for operation_name, expected_state in (
            ("activate", 1),
            ("deactivate", 0),
        ):
            with self.subTest(operation=operation_name):
                command_instance = self.resolve_relay_operation(
                    operation_name=operation_name,
                    execution_mechanism="COMMAND_LONG",
                    installation_configuration={"relay_number": 2},
                )

                compiled_command = compile_command(
                    self.command_metadata,
                    command_instance,
                    emission_message="COMMAND_LONG",
                )

                message = emit_command_long(compiled_command)

                self.assertEqual(
                    message,
                    {
                        "message": "COMMAND_LONG",
                        "target_system": 1,
                        "target_component": 1,
                        "command": 181,
                        "confirmation": 0,
                        "param1": 2.0,
                        "param2": float(expected_state),
                        "param3": 0.0,
                        "param4": 0.0,
                        "param5": 0.0,
                        "param6": 0.0,
                        "param7": 0.0,
                    },
                )

    def resolve_light_operation(self, operation_parameters):
        profile_directory = (
            Path(__file__).resolve().parent
            / "fixtures"
            / "peripheral_profiles"
        )

        profile = resolve_profile(
            "generic_light",
            "1.0.0",
            profile_directory=profile_directory,
        )

        return resolve_operation(
            profile=profile,
            installation_configuration={"channel": 3},
            operation_name="set_state",
            operation_parameters=operation_parameters,
            execution_mechanism="COMMAND_LONG",
            command_metadata=self.command_metadata,
        )

    def test_second_peripheral_profile(self):
        for state in (0, 1):
            with self.subTest(state=state):
                command_instance = self.resolve_light_operation(
                    {"state": state},
                )

                self.assertEqual(
                    command_instance,
                    {
                        "command": "MAV_CMD_DO_SET_RELAY",
                        "parameters": {
                            "relay_number": 3,
                            "relay_state": state,
                        },
                    },
                )

                compiled_command = compile_command(
                    self.command_metadata,
                    command_instance,
                    emission_message="COMMAND_LONG",
                )

                message = emit_command_long(compiled_command)

                self.assertEqual(message["command"], 181)
                self.assertEqual(message["param1"], 3.0)
                self.assertEqual(message["param2"], float(state))

    def test_missing_operation_parameter(self):
        with self.assertRaises(PeripheralParameterValidationError):
            self.resolve_light_operation({})

    def test_invalid_operation_parameter_type(self):
        with self.assertRaises(PeripheralParameterValidationError):
            self.resolve_light_operation({"state": "1"})

    def test_invalid_operation_parameter_value(self):
        with self.assertRaises(PeripheralParameterValidationError):
            self.resolve_light_operation({"state": 2})


