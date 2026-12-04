"""Regression tests for alternate MAVLink command emissions."""

from __future__ import annotations

import unittest

from copy import deepcopy

from app.navproxy.tooling.compile_command import (
    CommandMetadataError,
    CommandValidationError,
    compile_command,
    load_yaml_file,
    validate_metadata,
)

from app.navproxy.tooling.emit_mission_item_int import (
    MissionItemEmissionError,
    emit_mission_item_int,
)

from app.navproxy.tooling.emit_command_long import (
    CommandLongEmissionError,
    emit_command_long,
)

from app.navproxy.tooling.tests.command_regression import (
    METADATA_PATH,
)


class AlternateEmissionRegressionTests(unittest.TestCase):
    """Test alternate command compilation and emission."""

    @classmethod
    def setUpClass(cls):
        cls.command_metadata = load_yaml_file(METADATA_PATH)

    def setUp(self):
        self.metadata = deepcopy(self.command_metadata)

        self.relay_command = {
            "command": "MAV_CMD_DO_SET_RELAY",
            "parameters": {
                "relay_number": 2,
                "relay_state": 1,
            },
        }

        self.waypoint_command = {
            "command": "MAV_CMD_NAV_WAYPOINT",
            "parameters": {
                "latitude": 34.055,
                "longitude": -84.345,
                "altitude_meters": 350.0,
            },
        }

    def test_default_relay_emission(self):
        compiled = compile_command(
            self.metadata,
            self.relay_command,
        )

        self.assertEqual(
            compiled["emission"]["message"],
            "MISSION_ITEM_INT",
        )

    def test_alternate_relay_emission(self):
        compiled = compile_command(
            self.metadata,
            self.relay_command,
            emission_message="COMMAND_LONG",
        )

        self.assertEqual(
            compiled["emission"]["message"],
            "COMMAND_LONG",
        )

        self.assertNotIn(
            "frame",
            compiled["emission"],
        )

    def test_invalid_relay_state(self):
        self.relay_command["parameters"]["relay_state"] = 2

        for mechanism in (
            "MISSION_ITEM_INT",
            "COMMAND_LONG",
        ):
            with self.subTest(mechanism=mechanism):
                with self.assertRaises(CommandValidationError):
                    compile_command(
                        self.metadata,
                        self.relay_command,
                        emission_message=mechanism,
                    )

    def test_unsupported_relay_emission(self):
        with self.assertRaises(CommandValidationError):
            compile_command(
                self.metadata,
                self.relay_command,
                emission_message="COMMAND_INT",
            )

    def test_undeclared_waypoint_emission(self):
        with self.assertRaises(CommandValidationError):
            compile_command(
                self.metadata,
                self.waypoint_command,
                emission_message="COMMAND_LONG",
            )

    def test_mission_emitter_rejects_command_long(self):
        compiled = compile_command(
            self.metadata,
            self.relay_command,
            emission_message="COMMAND_LONG",
        )

        with self.assertRaises(MissionItemEmissionError):
            emit_mission_item_int(compiled)

    def test_command_long_emitter_rejects_mission_item(self):
        compiled = compile_command(
            self.metadata,
            self.relay_command,
            emission_message="MISSION_ITEM_INT",
        )

        with self.assertRaises(CommandLongEmissionError):
            emit_command_long(compiled)

    def configure_waypoint_alternate_emission(self):
        definition = self.metadata["commands"][
            "MAV_CMD_NAV_WAYPOINT"
        ]

        definition["alternate_emissions"] = {
            "COMMAND_LONG": {
                "message": "COMMAND_LONG",
            },
        }

        for parameter in definition["parameters"]:
            if parameter["position"] in (5, 6, 7):
                parameter["alternate_emissions"] = {
                    "COMMAND_LONG": {
                        "field": f"param{parameter['position']}",
                        "encoding": "float",
                    },
                }

        return definition

    def test_parameter_emission_overrides(self):
        self.configure_waypoint_alternate_emission()

        validate_metadata(self.metadata)

        compiled = compile_command(
            self.metadata,
            self.waypoint_command,
            emission_message="COMMAND_LONG",
        )

        message = emit_command_long(compiled)

        self.assertEqual(message["command"], 16)
        self.assertEqual(message["param5"], 34.055)
        self.assertEqual(message["param6"], -84.345)
        self.assertEqual(message["param7"], 350.0)

    def test_missing_parameter_emission_override(self):
        definition = self.configure_waypoint_alternate_emission()

        for parameter in definition["parameters"]:
            if parameter["position"] == 5:
                del parameter["alternate_emissions"]

        with self.assertRaises(CommandMetadataError):
            validate_metadata(self.metadata)

    def test_invalid_alternate_parameter_encoding(self):
        definition = self.configure_waypoint_alternate_emission()

        for parameter in definition["parameters"]:
            if parameter["position"] == 5:
                parameter["alternate_emissions"][
                    "COMMAND_LONG"
                ]["encoding"] = "degree_e7"

        with self.assertRaises(CommandMetadataError):
            validate_metadata(self.metadata)

    def test_invalid_alternate_emission_frame(self):
        definition = self.configure_waypoint_alternate_emission()

        definition["alternate_emissions"][
            "COMMAND_LONG"
        ]["frame"] = "MAV_FRAME_GLOBAL"

        with self.assertRaises(CommandMetadataError):
            validate_metadata(self.metadata)

    def test_duplicate_alternate_emission_field(self):
        definition = self.configure_waypoint_alternate_emission()

        for parameter in definition["parameters"]:
            if parameter["position"] == 6:
                parameter["alternate_emissions"][
                    "COMMAND_LONG"
                ]["field"] = "param5"

        with self.assertRaises(CommandMetadataError):
            validate_metadata(self.metadata)

    def test_command_long_float_overflow(self):
        compiled = compile_command(
            self.metadata,
            self.relay_command,
            emission_message="COMMAND_LONG",
        )

        for parameter in compiled["parameters"]:
            if parameter["name"] == "relay_number":
                parameter["value"] = 1e40

        with self.assertRaises(CommandLongEmissionError):
            emit_command_long(compiled)

