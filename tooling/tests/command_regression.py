"""Regression testing for MAVLink command compilation and emission."""

import json
from pathlib import Path

from app.navproxy.tooling.compile_command import (
    load_yaml_file,
    validate_metadata,
    compile_command,
)
from app.navproxy.tooling.emit_mission_item_int import (
    emit_mission_item_int,
)


METADATA_PATH = (
    Path(__file__).resolve().parents[1]
    / "metadata"
    / "mavlink_commands.yaml"
)


TEST_COMMANDS = [
    {
        "command": "MAV_CMD_NAV_WAYPOINT",
        "parameters": {
            "latitude": 34.055,
            "longitude": -84.345,
            "altitude_meters": 350.0,
        },
    },
    {
        "command": "MAV_CMD_NAV_LOITER_TIME",
        "parameters": {
            "time_seconds": 5,
            "latitude": 34.055,
            "longitude": -84.345,
            "altitude_meters": 350.0,
        },
    },
    {
        "command": "MAV_CMD_NAV_TAKEOFF",
        "parameters": {
            "latitude": 34.055,
            "longitude": -84.345,
            "altitude_meters": 350.0,
        },
    },
    {
        "command": "MAV_CMD_NAV_LAND",
        "parameters": {
            "latitude": 34.055,
            "longitude": -84.345,
            "altitude_meters": 320.0,
        },
    },
    {
        "command": "MAV_CMD_NAV_FENCE_POLYGON_VERTEX_INCLUSION",
        "parameters": {
            "vertex_count": 4,
            "latitude": 34.055,
            "longitude": -84.345,
        },
    },
    {
        "command": "MAV_CMD_NAV_FENCE_POLYGON_VERTEX_EXCLUSION",
        "parameters": {
            "vertex_count": 4,
            "latitude": 34.055,
            "longitude": -84.345,
        },
    },
    {
        "command": "MAV_CMD_NAV_FENCE_CIRCLE_EXCLUSION",
        "parameters": {
            "radius_meters": 3.048,
            "latitude": 34.055,
            "longitude": -84.345,
        },
    },
    {
        "command": "MAV_CMD_DO_CHANGE_SPEED",
        "parameters": {
            "speed_meters_per_second": 3.048,
        },
    },
]


def main() -> None:
    metadata = load_yaml_file(METADATA_PATH)
    validate_metadata(metadata)

    results = []

    for command_instance in TEST_COMMANDS:
        compiled_command = compile_command(
            metadata=metadata,
            command_instance=command_instance,
        )

        mission_type = (
            1
            if command_instance["command"].startswith(
                "MAV_CMD_NAV_FENCE_"
            )
            else 0
        )

        emitted_command = emit_mission_item_int(
            compiled_command,
            mission_type=mission_type,
        )

        results.append({
            "instance": command_instance,
            "compiled": compiled_command,
            "emitted": emitted_command,
        })

    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
