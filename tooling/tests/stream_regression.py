"""Regression testing for MAVLink mission and geofence streams."""

import json

from app.navproxy.tooling.tests.command_regression import (
    METADATA_PATH,
    TEST_COMMANDS,
)
from app.navproxy.tooling.compile_command import (
    load_yaml_file,
)
from app.navproxy.tooling.mavlink_compiler import (
    compile_mavlink_command_stream,
)
from app.navproxy.tooling.mavlink_emitter import (
    emit_mission_stream,
)
from app.navproxy.tooling.compile_geofence import (
    compile_geofence_commands,
)
from app.navproxy.tooling.emit_geofence import (
    emit_geofence,
)


def main() -> None:
    metadata = load_yaml_file(METADATA_PATH)

    mission_commands = [
        command
        for command in TEST_COMMANDS
        if not command["command"].startswith(
            "MAV_CMD_NAV_FENCE_"
        )
    ]

    geofence_commands = [
        command
        for command in TEST_COMMANDS
        if command["command"].startswith(
            "MAV_CMD_NAV_FENCE_"
        )
    ]

    mission_stream = {
        "flight_execution_id": "regression-test",
        "mission": {
            "mission_items": mission_commands,
        },
    }

    compiled_mission = compile_mavlink_command_stream(
        metadata=metadata,
        command_stream=mission_stream,
    )

    emitted_mission = emit_mission_stream(
        compiled_mission,
    )

    compiled_geofence = compile_geofence_commands(
        geofence_commands,
    )

    emitted_geofence = emit_geofence(
        compiled_geofence,
    )

    results = {
        "mission": {
            "compiled": compiled_mission,
            "emitted": emitted_mission,
        },
        "geofence": {
            "compiled": compiled_geofence,
            "emitted": emitted_geofence,
        },
    }

    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
