from __future__ import annotations

from typing import Any

from app.config.constants import (
    ZONE_TYPE_RESTRICTED,
    ZONE_STATUS_ACTIVE,
    OBSTACLE_STATUS_ACTIVE,
)

from pymavlink import mavutil

from .tooling.compile_geofence import compile_geofence_commands
from .tooling.emit_geofence import emit_geofence

from .tooling.upload_mission import (
    clear_existing_mission,
    upload_mission,
)
from .tooling.mavlink_parameters import (
    read_parameter,
    set_parameter,
)

from app.services.zone_service import get_zones_by_site_id
from app.services.obstacle_service import get_obstacles_by_site_id


def build_polygon_vertex_commands(
    *,
    command: str,
    geometry: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build MAVLink fence vertex command definitions for one polygon."""

    coordinates = geometry["coordinates"][0]

    if coordinates[0] == coordinates[-1]:
        coordinates = coordinates[:-1]

    vertex_count = len(coordinates)

    return [
        {
            "command": command,
            "parameters": {
                "vertex_count": vertex_count,
                "latitude": latitude,
                "longitude": longitude,
            },
        }
        for longitude, latitude in coordinates
    ]


def build_circle_exclusion_command(
    *,
    geometry: dict[str, Any],
    diameter_ft: float,
) -> dict[str, Any]:
    """Build a MAVLink circular exclusion fence command."""

    if diameter_ft is None or diameter_ft <= 0:
        raise ValueError(
            "Circular exclusion requires a positive diameter"
        )

    longitude, latitude = geometry["coordinates"]

    radius_meters = diameter_ft * 0.3048 / 2.0

    return {
        "command": "MAV_CMD_NAV_FENCE_CIRCLE_EXCLUSION",
        "parameters": {
            "radius_meters": radius_meters,
            "latitude": latitude,
            "longitude": longitude,
        },
    }


def build_geofence_commands(
    geofence_definition: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build all horizontal geofence command definitions."""

    commands = []

    inclusion_geometry = geofence_definition.get("inclusion_geometry")

    if inclusion_geometry is not None:
        commands.extend(
            build_polygon_vertex_commands(
                command="MAV_CMD_NAV_FENCE_POLYGON_VERTEX_INCLUSION",
                geometry=inclusion_geometry,
            )
        )

    for geometry in geofence_definition["exclusion_geometries"]:
        commands.extend(
            build_polygon_vertex_commands(
                command="MAV_CMD_NAV_FENCE_POLYGON_VERTEX_EXCLUSION",
                geometry=geometry,
            )
        )

    for exclusion in geofence_definition.get("circular_exclusions", []):
        commands.append(
            build_circle_exclusion_command(
                geometry=exclusion["geometry"],
                diameter_ft=exclusion["diameter_ft"],
            )
        )

    return commands


def collect_site_exclusions(
    site_id: str,
) -> dict[str, Any]:
    """Collect active exclusion geometries associated with a Site."""

    exclusion_geometries = []
    circular_exclusions = []

    for zone in get_zones_by_site_id(site_id):
        if zone["operational_status"] != ZONE_STATUS_ACTIVE:
            continue

        if zone["zone_type"] != ZONE_TYPE_RESTRICTED:
            continue

        exclusion_geometries.append(zone["geometry"])

    for obstacle in get_obstacles_by_site_id(site_id):
        if obstacle["operational_status"] != OBSTACLE_STATUS_ACTIVE:
            continue

        geometry = obstacle["geometry"]
        geometry_type = geometry["type"]

        if geometry_type == "Polygon":
            exclusion_geometries.append(geometry)

        elif geometry_type == "Point":
            circular_exclusions.append({
                "geometry": geometry,
                "diameter_ft": obstacle["diameter_ft"],
            })

    return {
        "exclusion_geometries": exclusion_geometries,
        "circular_exclusions": circular_exclusions,
    }


def initialize_geofence(
    connection: mavutil.mavfile,
) -> None:
    """Establish a clean geofence state before flight."""

    heartbeat = connection.wait_heartbeat(
        timeout=5.0,
    )

    if heartbeat is None:
        raise RuntimeError(
            "Cannot verify aircraft state before geofence initialization."
        )

    if heartbeat.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED:
        raise RuntimeError(
            "Cannot initialize geofence while aircraft is armed."
        )

    disable_geofence(connection)

    clear_existing_mission(
        connection=connection,
        mission_type=mavutil.mavlink.MAV_MISSION_TYPE_FENCE,
    )


def enable_geofence(
    connection: mavutil.mavfile,
) -> float:
    """Enable and verify geofence enforcement."""

    set_parameter(
        connection,
        "FENCE_ENABLE",
        1.0,
        timeout_seconds=5.0,
    )

    verified_value = read_parameter(
        connection,
        "FENCE_ENABLE",
        timeout_seconds=5.0,
    )

    if verified_value != 1.0:
        raise RuntimeError(
            "FENCE_ENABLE verification failed: "
            f"expected=1.0 actual={verified_value}"
        )

    return verified_value


def disable_geofence(
    connection: mavutil.mavfile,
) -> float:
    """Disable and verify geofence enforcement."""

    set_parameter(
        connection,
        "FENCE_ENABLE",
        0.0,
        timeout_seconds=5.0,
    )

    verified_value = read_parameter(
        connection,
        "FENCE_ENABLE",
        timeout_seconds=5.0,
    )

    if verified_value != 0.0:
        raise RuntimeError(
            "FENCE_ENABLE verification failed: "
            f"expected=0.0 actual={verified_value}"
        )

    return verified_value


def program_geofence(
    *,
    connection: mavutil.mavfile,
    geofence_items: list[dict[str, Any]],
    maximum_altitude_ft: float | None = None,
) -> dict[str, Any]:
    """Program geofence geometry and enforcement parameters."""

    upload_mission(
        connection=connection,
        items=geofence_items,
        mission_type=mavutil.mavlink.MAV_MISSION_TYPE_FENCE,
    )

    verified_altitude_meters = None

    fence_type = 4.0

    if maximum_altitude_ft is not None:
        maximum_altitude_meters = maximum_altitude_ft * 0.3048

        set_parameter(
            connection,
            "FENCE_ALT_MAX_TP",
            0.0,
            timeout_seconds=5.0,
        )

        set_parameter(
            connection,
            "FENCE_ALT_MAX",
            maximum_altitude_meters,
            timeout_seconds=5.0,
        )

        verified_altitude_meters = read_parameter(
            connection,
            "FENCE_ALT_MAX",
            timeout_seconds=5.0,
        )

        if abs(
            verified_altitude_meters - maximum_altitude_meters
        ) > 0.01:
            raise RuntimeError(
                "FENCE_ALT_MAX verification failed: "
                f"expected={maximum_altitude_meters} "
                f"actual={verified_altitude_meters}"
            )

        fence_type = 5.0

    set_parameter(
        connection,
        "FENCE_TYPE",
        fence_type,
        timeout_seconds=5.0,
    )

    verified_fence_type = read_parameter(
        connection,
        "FENCE_TYPE",
        timeout_seconds=5.0,
    )

    if verified_fence_type != fence_type:
        raise RuntimeError(
            "FENCE_TYPE verification failed: "
            f"expected={fence_type} actual={verified_fence_type}"
        )

    return {
        "maximum_altitude_meters": verified_altitude_meters,
        "fence_type": verified_fence_type,
    }


def program_scheduled_geofence(
    *,
    connection: mavutil.mavfile,
    compiler_ir: dict[str, Any],
) -> bool:
    """Program the geofence required by a scheduled flight."""

    geofence_commands = compiler_ir["mission"]["geofence_commands"]

    if not geofence_commands:
        return False

    compiled_geofence_commands = compile_geofence_commands(
        geofence_commands,
    )

    geofence_items = emit_geofence(
        compiled_geofence_commands,
    )

    program_geofence(
        connection=connection,
        geofence_items=geofence_items,
    )

    enable_geofence(connection)

    return True
