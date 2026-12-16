"""
Compile a Flight Execution Record (FER) into a DroneNav declarative
command stream.

This tool:

1. Loads a Flight Execution Record.
2. Validates the operational flight.
3. Compiles the FER into the DroneNav Intermediate Representation (IR).

Usage:

    python -m tooling.fer_compiler \
        tooling/examples/fer_019f6bc9-b635-7a7f-95d9-e1f15fdadfb6.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import requests

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.navproxy.geofence_service import (
    build_geofence_commands,
    collect_site_exclusions,
)

from app.config.constants import (
    DEFAULT_API_BASE_URL,
    DEFAULT_API_TIMEOUT_SECONDS,
    TRANSITION_DIAMETER_FT,
    VERTICAL_CONFORMANCE_MARGIN_FT,
    DROP_ADDRESS_DELIVERY_ALTITUDE_AGL_FT,
    DROP_ADDRESS_DELIVERY_HOVER_SECONDS,
)

from app.services.elevation_service import (
    resolve_coordinate_elevation,
)

from app.navproxy.flight_band_resolver import resolve_applicable_flight_band

from app.services.geometry_service import (
    build_offset_polyline,
    offset_segment,
)

from app.services.aircraft_service import get_aircraft_by_id
from app.navproxy.turns.aircraft_performance import (
    validate_turn_aircraft_performance,
)
from app.navproxy.turns.geometry import identify_route_turns

from app.models.route_model import select_route_node_connections
from app.models.droneport_model import select_droneport_by_route_node_id

from app.models.geospatial_model import (
    select_route_holding_coordinate,
)
from app.services.route_service import is_managed_intersection
from app.services.turn_service import is_managed_turn

from app.services.residential_destination_service import (
    get_residential_destination_by_id,
)

class FlightExecutionCompileError(ValueError):
    """Raised when a Flight Execution Record cannot be interpreted."""


def load_api_object(
    endpoint: str,
    object_name: str,
) -> dict[str, Any]:
    """Retrieve one required object from the DroneNav API."""

    url = f"{DEFAULT_API_BASE_URL.rstrip('/')}{endpoint}"

    try:
        response = requests.get(
            url,
            headers={"Accept": "application/json"},
            timeout=DEFAULT_API_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        raise FlightExecutionCompileError(
            f"Could not retrieve {object_name} from {url}: {exc}"
        ) from exc

    try:
        value = response.json()
    except requests.JSONDecodeError as exc:
        raise FlightExecutionCompileError(
            f"The API returned invalid JSON for {object_name}."
        ) from exc

    if not isinstance(value, dict):
        raise FlightExecutionCompileError(
            f"The API response for {object_name} must be a JSON object."
        )

    return value


def load_aircraft(
    aircraft_id: str,
) -> dict[str, Any]:
    """Retrieve one Aircraft record from the DroneNav API."""

    if not isinstance(aircraft_id, str) or not aircraft_id:
        raise FlightExecutionCompileError(
            "aircraft_id must be a non-empty string."
        )

    return load_api_object(
        endpoint=f"/api/aircraft/{aircraft_id}",
        object_name="Aircraft",
    )


def load_flight_execution(
    flight_execution_id: str,
) -> dict[str, Any]:
    """Retrieve one Flight Execution Record from the DroneNav API."""

    if not isinstance(flight_execution_id, str) or not flight_execution_id:
        raise FlightExecutionCompileError(
            "flight_execution_id must be a non-empty string."
        )

    response = load_api_object(
        endpoint=f"/api/flight-executions/{flight_execution_id}",
        object_name="Flight Execution Record",
    )

    flight_execution = response.get("flight_execution", response)

    if not isinstance(flight_execution, dict):
        raise FlightExecutionCompileError(
            "The Flight Execution API response must contain a JSON object."
        )

    return flight_execution


def load_next_flight_execution(
    root_flight_execution_id: str,
    current_flight_execution_id: str,
) -> dict[str, Any] | None:
    """Retrieve the next Flight Execution Record in a root FER series."""

    endpoint = (
        f"/api/flight-executions/{root_flight_execution_id}"
        f"/next/{current_flight_execution_id}"
    )

    url = f"{DEFAULT_API_BASE_URL.rstrip('/')}{endpoint}"

    try:
        response = requests.get(
            url,
            headers={"Accept": "application/json"},
            timeout=DEFAULT_API_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        raise FlightExecutionCompileError(
            f"Could not retrieve next Flight Execution Record "
            f"from {url}: {exc}"
        ) from exc

    try:
        value = response.json()
    except requests.JSONDecodeError as exc:
        raise FlightExecutionCompileError(
            "The API returned invalid JSON for "
            "Next Flight Execution Record."
        ) from exc

    if value is None:
        return None

    if not isinstance(value, dict):
        raise FlightExecutionCompileError(
            "The next Flight Execution API response "
            "must be a JSON object or null."
        )

    return value


def resolve_required_route_elevations(
    flight_execution: dict[str, Any],
) -> tuple[bool, str]:
    """
    Ensure every Route segment required by the flight has ground elevation.

    Existing elevation values are preserved. Missing values are resolved
    through EPQS and persisted back to the Route before compilation.
    """

    route_ids = flight_execution.get("route_ids") or []

    if not route_ids:
        return (
            True,
            "The flight does not require Route elevation data.",
        )

    for route_id in route_ids:
        route = load_api_object(
            endpoint=f"/api/routes/{route_id}",
            object_name="Route",
        )

        geometry = extract_geometry(
            route,
            "Route",
        )

        coordinates = geometry["coordinates"]
        segment_attributes = route.get("segment_attributes")

        if not isinstance(segment_attributes, list):
            return (
                False,
                f"Route {route_id} does not contain segment attributes.",
            )

        if len(segment_attributes) != len(coordinates) - 1:
            return (
                False,
                (
                    f"Route {route_id} segment attribute count does not "
                    "match its geometry."
                ),
            )

        updated = False
        unresolved_segment_indexes = []

        for segment_index, attributes in enumerate(
            segment_attributes
        ):
            if attributes.get("ground_elevation_ft") is not None:
                continue

            coordinate = coordinates[segment_index + 1]

            elevation = resolve_coordinate_elevation(
                longitude=coordinate[0],
                latitude=coordinate[1],
            )

            if elevation is None:
                unresolved_segment_indexes.append(
                    segment_index
                )
                continue

            attributes["ground_elevation_ft"] = (
                elevation["ground_elevation_ft"]
            )

            updated = True

        if updated:
            url = (
                f"{DEFAULT_API_BASE_URL.rstrip('/')}"
                f"/api/routes/{route_id}"
            )

            try:
                response = requests.patch(
                    url,
                    json={
                        "segment_attributes": segment_attributes,
                    },
                    headers={
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                    },
                    timeout=DEFAULT_API_TIMEOUT_SECONDS,
                )

                response.raise_for_status()

            except requests.RequestException as exc:
                return (
                    False,
                    (
                        f"Could not persist elevation backfill for "
                        f"Route {route_id}: {exc}"
                    ),
                )

        if unresolved_segment_indexes:
            return (
                False,
                (
                    f"Route {route_id} has unresolved ground elevation "
                    f"for segment indexes "
                    f"{unresolved_segment_indexes}."
                ),
            )

    return (
        True,
        "All required Route segment elevations are resolved.",
    )


def load_departure_droneport(
    departure_droneport_id: str,
) -> dict[str, Any]:
    """Retrieve the departure DronePort referenced by the FER."""

    return load_api_object(
        endpoint=f"/api/droneports/{departure_droneport_id}",
        object_name="departure DronePort",
    )

def load_arrival_droneport(
    arrival_droneport_id: str,
) -> dict[str, Any]:
    """Retrieve the arrival DronePort referenced by the FER."""

    return load_api_object(
        endpoint=f"/api/droneports/{arrival_droneport_id}",
        object_name="arrival DronePort",
    )

def load_origin_site(
    origin_site_id: str,
) -> dict[str, Any]:
    """Retrieve the origin Site referenced by the FER."""

    return load_api_object(
        endpoint=f"/api/sites/{origin_site_id}",
        object_name="origin Site",
    )

def load_destination_site(
    destination_site_id: str,
) -> dict[str, Any]:
    """Retrieve the destination Site referenced by the FER."""

    return load_api_object(
        endpoint=f"/api/sites/{destination_site_id}",
        object_name="destination Site",
    )

def load_flight_bands(
    flight_class: str,
) -> list[dict[str, Any]]:
    """Retrieve active Flight Bands for the specified Flight Class."""

    response = load_api_object(
        endpoint=(
            f"/api/flight-bands"
            f"?operational_status=active"
            f"&flight_class={flight_class}"
        ),
        object_name="Flight Bands",
    )

    flight_bands = response.get("flight_bands")

    if not isinstance(flight_bands, list):
        raise FlightExecutionCompileError(
            "Flight Bands response is missing the flight_bands array."
        )

    return flight_bands

def extract_geometry(
    api_object: dict[str, Any],
    object_name: str,
) -> dict[str, Any]:
    """Extract and validate a GeoJSON geometry object."""

    geometry = api_object.get("geometry")

    if not isinstance(geometry, dict):
        raise FlightExecutionCompileError(
            f"{object_name} is missing its geometry object."
        )

    geometry_type = geometry.get("type")
    coordinates = geometry.get("coordinates")

    if not isinstance(geometry_type, str) or not geometry_type:
        raise FlightExecutionCompileError(
            f"{object_name} geometry is missing type."
        )

    if coordinates is None:
        raise FlightExecutionCompileError(
            f"{object_name} geometry is missing coordinates."
        )

    return geometry


def build_launch_position_assertion(
    flight_execution: dict[str, Any],
) -> dict[str, Any]:
    """
    Build exactly one launch-position assertion.

    A departure DronePort takes precedence over the origin Site.
    The origin Site is used only when no departure DronePort is specified.
    """

    departure_droneport_id = flight_execution.get(
        "departure_droneport_id"
    )

    if departure_droneport_id:
        if not isinstance(departure_droneport_id, str):
            raise FlightExecutionCompileError(
                "departure_droneport_id must be a string or null."
            )

        departure_droneport = load_departure_droneport(
            departure_droneport_id=departure_droneport_id,
        )

        geometry = extract_geometry(
            departure_droneport,
            "Departure DronePort",
        )

        if geometry["type"] != "Point":
            raise FlightExecutionCompileError(
                "Departure DronePort geometry must be Point."
            )

        diameter_ft = departure_droneport.get("droneport_diameter_ft")

        if (
            isinstance(diameter_ft, bool)
            or not isinstance(diameter_ft, (int, float))
            or diameter_ft <= 0
        ):
            raise FlightExecutionCompileError(
                "Departure DronePort must contain a positive diameter_ft."
            )

        return {
            "assertion_type": "NAV_ASSERT_POSITION_IN_GEOMETRY",
            "parameters": {
                "geometry_type": "circle",
                "coordinate": geometry["coordinates"],
                "diameter_ft": diameter_ft,
                "route_node_id": departure_droneport.get(
                    "route_node_id"
                ),
            },
        }

    origin_site_id = flight_execution.get("origin_site_id")

    if not isinstance(origin_site_id, str) or not origin_site_id:
        raise FlightExecutionCompileError(
            "Flight Execution Record is missing origin_site_id."
        )

    origin_site = load_origin_site(
        origin_site_id=origin_site_id,
    )

    geometry = extract_geometry(
        origin_site,
        "Origin Site",
    )

    if geometry["type"] not in {"Polygon", "MultiPolygon"}:
        raise FlightExecutionCompileError(
            "Origin Site geometry must be Polygon or MultiPolygon."
        )

    return {
        "assertion_type": "NAV_ASSERT_POSITION_IN_GEOMETRY",
        "parameters": {
            "geometry_type": "polygon",
            "coordinates": geometry["coordinates"],
        },
    }


def build_arrival_position_assertion(
    flight_execution: dict[str, Any],
    landing_assignment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Build exactly one arrival-position assertion.

    An arrival DronePort takes precedence over the destination Site.
    The destination Site is used only when no arrival DronePort is specified.
    """

    arrival_droneport_id = flight_execution.get(
        "arrival_droneport_id"
    )

    if arrival_droneport_id:
        if not isinstance(arrival_droneport_id, str):
            raise FlightExecutionCompileError(
                "arrival_droneport_id must be a string or null."
            )

        arrival_droneport = load_arrival_droneport(
            arrival_droneport_id=arrival_droneport_id,
        )

        geometry = extract_geometry(
            arrival_droneport,
            "Arrival DronePort",
        )

        if geometry["type"] != "Point":
            raise FlightExecutionCompileError(
                "Arrival DronePort geometry must be Point."
            )

        if landing_assignment is not None:
            assigned_droneport_id = landing_assignment.get(
                "arrival_droneport_id"
            )

            if assigned_droneport_id != arrival_droneport_id:
                raise FlightExecutionCompileError(
                    "Landing-space assignment does not match "
                    "the Flight Execution arrival DronePort."
                )

        if landing_assignment is None:
            raise FlightExecutionCompileError(
                "Arrival DronePort requires a landing-space assignment."
            )

        assigned_coordinate = landing_assignment.get(
            "coordinate"
        )

        if (
            not isinstance(assigned_coordinate, list)
            or len(assigned_coordinate) < 2
        ):
            raise FlightExecutionCompileError(
                "Landing-space assignment is missing a valid coordinate."
            )

        diameter_ft = arrival_droneport.get(
            "droneport_diameter_ft"
        )

        if (
            isinstance(diameter_ft, bool)
            or not isinstance(diameter_ft, (int, float))
            or diameter_ft <= 0
        ):
            raise FlightExecutionCompileError(
                "Arrival DronePort must contain a positive diameter_ft."
            )

        return {
            "assertion_type": "NAV_ASSERT_ARRIVAL_IN_GEOMETRY",
            "parameters": {
                "geometry_type": "circle",
                "coordinate": geometry["coordinates"],
                "diameter_ft": diameter_ft,
            },
        }

    destination_site_id = flight_execution.get(
        "destination_site_id"
    )

    if (
        not isinstance(destination_site_id, str)
        or not destination_site_id
    ):
        raise FlightExecutionCompileError(
            "Flight Execution Record is missing destination_site_id."
        )

    destination_site = load_destination_site(
        destination_site_id=destination_site_id,
    )

    geometry = extract_geometry(
        destination_site,
        "Destination Site",
    )

    if geometry["type"] not in {"Polygon", "MultiPolygon"}:
        raise FlightExecutionCompileError(
            "Destination Site geometry must be Polygon or MultiPolygon."
        )

    return {
        "assertion_type": "NAV_ASSERT_ARRIVAL_IN_GEOMETRY",
        "parameters": {
            "geometry_type": "polygon",
            "coordinates": geometry["coordinates"],
        },
    }


def build_departure_time_assertion(
    flight_execution: dict[str, Any],
) -> dict[str, Any] | None:
    """
    Build a departure-time assertion.

    A null requested departure means departure is permitted at any
    date or time, so no assertion is generated.
    """

    requested_departure = flight_execution.get(
        "requested_departure_datetime"
    )

    if requested_departure is None:
        return None

    if not isinstance(requested_departure, str):
        raise FlightExecutionCompileError(
            "requested_departure_datetime must be an "
            "ISO-8601 string or null."
        )

    operational_timezone = flight_execution.get(
        "operational_timezone"
    )

    if not isinstance(operational_timezone, str) or not operational_timezone:
        raise FlightExecutionCompileError(
            "Flight Execution Record is missing "
            "operational_timezone."
        )

    try:
        departure_datetime = datetime.fromisoformat(
            requested_departure.replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise FlightExecutionCompileError(
            "requested_departure_datetime is not a valid "
            "ISO-8601 datetime."
        ) from exc

    if departure_datetime.tzinfo is None:
        raise FlightExecutionCompileError(
            "requested_departure_datetime must contain "
            "a timezone offset."
        )

    try:
        timezone = ZoneInfo(operational_timezone)
    except ZoneInfoNotFoundError as exc:
        raise FlightExecutionCompileError(
            f"Unknown operational timezone: "
            f"{operational_timezone}"
        ) from exc

    local_departure = departure_datetime.astimezone(timezone)
    local_departure = local_departure.replace(microsecond=0)

    return {
        "assertion_type": "NAV_ASSERT_DEPARTURE_TIME",
        "parameters": {
            "departure_date": local_departure.date().isoformat(),
            "departure_time": local_departure.time().isoformat(),
        },
    }


def build_flight_band_assertion(
    flight_execution: dict[str, Any],
) -> dict[str, Any] | None:
    """
    Build the Flight Band preflight assertion for a corridor flight.

    Local Site flights do not contain Routes and do not use Flight Bands.
    Current Flight Band eligibility is evaluated during preflight.
    """

    route_ids = flight_execution.get("route_ids") or []

    if not route_ids:
        return None

    return {
        "assertion_type": "NAV_ASSERT_FLIGHT_BAND",
        "parameters": {
            "flight_class": flight_execution["flight_class"],
            "operational_timezone": (
                flight_execution["operational_timezone"]
            ),
        },
    }


def build_route_assertions(
    flight_execution: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    Resolve all Route references in the Flight Execution Record.

    Each Route is represented in the IR as a Route-level linestring.
    Route ordering is preserved exactly as supplied by the FER.

    Segment width and altitude constraints are not emitted yet.
    """

    route_ids = flight_execution.get("route_ids") or []
    assertions: list[dict[str, Any]] = []

    for route_id in route_ids:
        route = load_api_object(
            endpoint=f"/api/routes/{route_id}",
            object_name="Route",
        )

        geometry = extract_geometry(
            route,
            "Route",
        )

        segment_attributes = route.get("segment_attributes")

        route_node_connections = select_route_node_connections(
            route_id
        )

        assertions.append(
            {
                "assertion_type": "NAV_ASSERT_ROUTE",
                "parameters": {
                    "route_id": route_id,
                    "direction": route.get("direction"),
                    "origin_route_node_id": route.get(
                        "origin_route_node_id"
                    ),
                    "destination_route_node_id": route.get(
                        "destination_route_node_id"
                    ),
                    "geometry_type": "linestring",
                    "coordinates": geometry["coordinates"],
                    "segment_attributes": segment_attributes,
                    "route_node_connections": route_node_connections,
                },
            }
        )

    return assertions


def build_operational_route_assertions(
    route_assertions: list[dict[str, Any]],
    departure_route_node_id: str,
) -> list[dict[str, Any]]:
    """Orient ordered Routes according to topology and Route direction."""

    operational_route_assertions: list[dict[str, Any]] = []
    current_route_node_id = str(departure_route_node_id)

    for route_index, route_assertion in enumerate(route_assertions):
        parameters = route_assertion["parameters"]

        origin_route_node_id = str(
            parameters["origin_route_node_id"]
        )
        destination_route_node_id = str(
            parameters["destination_route_node_id"]
        )
        direction = parameters["direction"]

        coordinates = parameters["coordinates"]
        segment_attributes = parameters["segment_attributes"]

        reversed_route = False

        if direction == 0:
            if current_route_node_id != origin_route_node_id:
                raise FlightExecutionCompileError(
                    f"Route at position {route_index + 1} does not connect "
                    "in its permitted direction."
                )

            next_route_node_id = destination_route_node_id

        elif direction == 1:
            if current_route_node_id != destination_route_node_id:
                raise FlightExecutionCompileError(
                    f"Route at position {route_index + 1} does not connect "
                    "in its permitted direction."
                )

            reversed_route = True
            next_route_node_id = origin_route_node_id

        elif direction == 2:
            if current_route_node_id == origin_route_node_id:
                next_route_node_id = destination_route_node_id
            elif current_route_node_id == destination_route_node_id:
                reversed_route = True
                next_route_node_id = origin_route_node_id
            else:
                raise FlightExecutionCompileError(
                    f"Route at position {route_index + 1} does not connect "
                    "to the preceding Route."
                )

        else:
            raise FlightExecutionCompileError(
                f"Route at position {route_index + 1} has an invalid "
                "direction value."
            )

        if reversed_route:
            operational_coordinates = [
                list(coordinate)
                for coordinate in reversed(coordinates)
            ]
            operational_segment_attributes = [
                dict(attributes)
                for attributes in reversed(segment_attributes)
            ]
        else:
            operational_coordinates = [
                list(coordinate)
                for coordinate in coordinates
            ]
            operational_segment_attributes = [
                dict(attributes)
                for attributes in segment_attributes
            ]

        operational_route_node_connections = [
            {
                **connection,
                "waypoint_index": (
                    len(coordinates) - 1 - connection["waypoint_index"]
                    if reversed_route
                    else connection["waypoint_index"]
                ),
            }
            for connection in parameters["route_node_connections"]
        ]

        operational_route_node_connections.sort(
            key=lambda connection: connection["waypoint_index"]
        )

        operational_route_assertions.append({
            **route_assertion,
            "parameters": {
                **parameters,
                "coordinates": operational_coordinates,
                "segment_attributes": operational_segment_attributes,
                "operational_origin_route_node_id": current_route_node_id,
                "operational_destination_route_node_id": next_route_node_id,
                "operational_reversed": reversed_route,
                "route_node_connections": operational_route_node_connections,
            },
        })

        current_route_node_id = next_route_node_id

    return operational_route_assertions


def build_return_route_assertions(
    outbound_route_assertions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Construct return traversal from outbound operational Routes."""

    return_route_assertions = []

    for route_assertion in reversed(outbound_route_assertions):
        parameters = route_assertion["parameters"]
        coordinates = parameters["coordinates"]

        return_connections = [
            {
                **connection,
                "waypoint_index": (
                    len(coordinates) - 1 - connection["waypoint_index"]
                ),
            }
            for connection in parameters["route_node_connections"]
        ]

        return_connections.sort(
            key=lambda connection: connection["waypoint_index"]
        )

        return_route_assertions.append({
            **route_assertion,
            "parameters": {
                **parameters,
                "coordinates": [
                    list(coordinate)
                    for coordinate in reversed(coordinates)
                ],
                "segment_attributes": [
                    dict(attributes)
                    for attributes in reversed(
                        parameters["segment_attributes"]
                    )
                ],
                "operational_origin_route_node_id": parameters[
                    "operational_destination_route_node_id"
                ],
                "operational_destination_route_node_id": parameters[
                    "operational_origin_route_node_id"
                ],
                "operational_reversed": not parameters[
                    "operational_reversed"
                ],
                "route_node_connections": return_connections,
            },
        })

    return return_route_assertions


def build_route_lane_coordinates(
    route_assertion: dict[str, Any],
    side: str,
) -> list[list[float]]:
    """Build operational lane coordinates for one Route."""

    parameters = route_assertion.get("parameters")

    if not isinstance(parameters, dict):
        raise FlightExecutionCompileError(
            "Route assertion is missing its parameters object."
        )

    coordinates = parameters.get("coordinates")
    segment_attributes = parameters.get("segment_attributes")

    if not isinstance(coordinates, list) or len(coordinates) < 2:
        raise FlightExecutionCompileError(
            "Each Route must contain at least two coordinates."
        )

    if (
        not isinstance(segment_attributes, list)
        or len(segment_attributes) != len(coordinates) - 1
    ):
        raise FlightExecutionCompileError(
            "Route segment attributes do not match Route geometry."
        )

    segment_widths_ft = [
        attributes["route_width_ft"]
        for attributes in segment_attributes
    ]

    return build_offset_polyline(
        coordinates=coordinates,
        segment_widths_ft=segment_widths_ft,
        side=side,
    )


def build_continuous_route_lane_coordinates(
  route_assertions: list[dict[str, Any]],
  side: str,
) -> list[list[list[float]]]:
  """Build continuous lane coordinates across connected Routes."""

  if not route_assertions:
    return []

  combined_coordinates = []
  combined_widths = []
  route_coordinate_counts = []

  for route_index, route_assertion in enumerate(route_assertions):
    parameters = route_assertion["parameters"]
    coordinates = parameters["coordinates"]
    segment_attributes = parameters["segment_attributes"]

    if len(coordinates) < 2:
      raise FlightExecutionCompileError(
        "Each Route must contain at least two coordinates."
      )

    if len(segment_attributes) != len(coordinates) - 1:
      raise FlightExecutionCompileError(
        "Route segment attributes do not match Route geometry."
      )

    if route_index == 0:
      combined_coordinates.extend(coordinates)
    else:
      if combined_coordinates[-1] != coordinates[0]:
        raise FlightExecutionCompileError(
          "Connected Routes have different endpoint coordinates."
        )

      combined_coordinates.extend(coordinates[1:])

    combined_widths.extend(
      attributes["route_width_ft"]
      for attributes in segment_attributes
    )

    route_coordinate_counts.append(len(coordinates))

  continuous_lane = build_offset_polyline(
    coordinates=combined_coordinates,
    segment_widths_ft=combined_widths,
    side=side,
  )

  route_lanes = []
  start_index = 0

  for coordinate_count in route_coordinate_counts:
    route_lanes.append(
      continuous_lane[
        start_index:start_index + coordinate_count
      ]
    )

    start_index += coordinate_count - 1

  return route_lanes


def build_route_lane_waypoint_coordinates(
  route_assertions: list[dict[str, Any]],
  side: str,
) -> list[list[float]]:
  """Build continuous operational lane waypoints for ordered Routes."""

  route_lanes = build_continuous_route_lane_coordinates(
    route_assertions=route_assertions,
    side=side,
  )

  waypoint_coordinates = []

  for lane_coordinates in route_lanes:
    waypoint_coordinates.extend(lane_coordinates)

  return waypoint_coordinates


def build_route_waypoint_altitudes(
    route_assertions: list[dict[str, Any]],
    assigned_relative_altitude_ft: int | float,
) -> list[float]:
    """Build absolute altitude in meters for each Route waypoint."""

    waypoint_altitudes: list[float] = []

    for route_assertion in route_assertions:
        parameters = route_assertion["parameters"]
        coordinates = parameters["coordinates"]
        segment_attributes = parameters["segment_attributes"]

        if len(segment_attributes) != len(coordinates) - 1:
            raise FlightExecutionCompileError(
                "Route segment attributes do not match Route geometry."
            )

        first_ground_elevation_ft = (
            segment_attributes[0]["ground_elevation_ft"]
        )

        waypoint_altitudes.append(
            absolute_altitude_meters(
                first_ground_elevation_ft,
                assigned_relative_altitude_ft,
            )
        )

        for attributes in segment_attributes:
            waypoint_altitudes.append(
                absolute_altitude_meters(
                    attributes["ground_elevation_ft"],
                    assigned_relative_altitude_ft,
                )
            )

    return waypoint_altitudes


def build_route_waypoint_ranges(
    route_assertions: list[dict[str, Any]],
) -> list[dict[str, int]]:
    """Return flattened waypoint index ranges for ordered Routes."""

    ranges: list[dict[str, int]] = []
    waypoint_index = 0

    for route_index, route_assertion in enumerate(route_assertions):
        coordinates = route_assertion["parameters"]["coordinates"]

        start_index = waypoint_index
        end_index = waypoint_index + len(coordinates) - 1

        ranges.append({
            "route_index": route_index,
            "start_waypoint_index": start_index,
            "end_waypoint_index": end_index,
        })

        waypoint_index = end_index + 1

    return ranges


def build_verified_route_mission_ranges(
    *,
    compiler_ir: dict[str, Any],
    verified_mission: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Build verified ArduPilot mission-sequence ranges for each Route.
    """

    route_waypoint_ranges = compiler_ir["mission"][
        "route_waypoint_ranges"
    ]

    route_ranges: list[dict[str, Any]] = []

    for route_range in route_waypoint_ranges:
        route_index = route_range["route_index"]
        start_waypoint_index = route_range[
            "start_waypoint_index"
        ]
        end_waypoint_index = route_range[
            "end_waypoint_index"
        ]

        route_sequences: list[int] = []
        segment_mission_sequences: list[int] = []

        expected_items = compiler_ir["mission"][
            "mission_items"
        ]

        if len(expected_items) != len(verified_mission):
            raise ValueError(
                "Verified mission item count does not match "
                "compiler mission item count."
            )

        for expected_item, verified_item in zip(
            expected_items,
            verified_mission,
        ):
            waypoint_index = expected_item.get(
                "waypoint_index"
            )

            if not isinstance(waypoint_index, int):
                continue

            if (
                start_waypoint_index
                <= waypoint_index
                <= end_waypoint_index
            ):
                route_sequences.append(
                    int(verified_item["seq"])
                )

                for segment in compiler_ir["mission"][
                    "route_conformance_segments"
                ]:
                    if segment["route_index"] != route_index:
                        continue

                    segment_start_waypoint_index = (
                        start_waypoint_index
                        + segment["route_segment_index"]
                    )

                    if waypoint_index == segment_start_waypoint_index:
                        segment_mission_sequences.append(
                            int(verified_item["seq"])
                        )
                        break

        if not route_sequences:
            raise ValueError(
                "No verified mission items found for "
                f"Route index {route_index}."
            )

        managed_intersections = []

        for intersection in compiler_ir["mission"].get(
            "managed_intersections", []
        ):
            if intersection["from_route_index"] != route_index:
                continue

            from_segment_index = intersection[
                "from_route_segment_index"
            ]

            to_route_index = intersection["to_route_index"]

            to_segment_index = intersection[
                "to_route_segment_index"
            ]

            incoming_segment = next(
                segment
                for segment in compiler_ir["mission"][
                    "route_conformance_segments"
                ]
                if (
                    segment["route_index"] == route_index
                    and segment["route_segment_index"]
                    == from_segment_index
                )
            )

            if to_route_index == route_index:
                departure_sequence = segment_mission_sequences[
                    to_segment_index
                ]
            else:
                departure_sequence = None

            if intersection["type"] == "turn":
                longitude, latitude = incoming_segment[
                    "end_coordinate"
                ]
                diameter_ft = incoming_segment["route_width_ft"]
            else:
                droneport = select_droneport_by_route_node_id(
                    intersection["route_node_id"]
                )

                if droneport is None:
                    raise ValueError(
                        "Managed intersection has no DronePort: "
                        f"{intersection['route_node_id']}"
                    )

                latitude = float(droneport["latitude"])
                longitude = float(droneport["longitude"])
                diameter_ft = float(
                    droneport["droneport_diameter_ft"]
                )

            managed_intersections.append({
                **intersection,
                "intersection_latitude": float(latitude),
                "intersection_longitude": float(longitude),
                "intersection_diameter_ft": float(diameter_ft),
                "approach_mission_sequence": (
                    segment_mission_sequences[from_segment_index]
                ),
                "departure_mission_sequence": departure_sequence,
            })

        route_ranges.append(
            {
                "route_index": route_index,
                "start_mission_sequence": min(route_sequences),
                "end_mission_sequence": max(route_sequences),
                "segment_mission_sequences": segment_mission_sequences,
                "managed_intersections": managed_intersections,
            }
        )

    route_ranges_by_index = {
        route_range["route_index"]: route_range
        for route_range in route_ranges
    }

    for route_range in route_ranges:
        for intersection in route_range["managed_intersections"]:
            if intersection["departure_mission_sequence"] is not None:
                continue

            outgoing_route = route_ranges_by_index[
                intersection["to_route_index"]
            ]

            intersection["departure_mission_sequence"] = (
                outgoing_route["segment_mission_sequences"][
                    intersection["to_route_segment_index"]
                ]
            )

    return route_ranges


def resolve_mission_altitude_band(
    flight_execution: dict[str, Any],
) -> tuple[str, int | float, int | float, int | float]:
    """
    Resolve the Phase 2 mission altitude band from the single applicable
    Flight Band.
    """

    flight_class = flight_execution.get("flight_class")
    operational_timezone = flight_execution.get(
        "operational_timezone"
    )

    if not isinstance(flight_class, str) or not flight_class:
        raise FlightExecutionCompileError(
            "Flight Execution Record is missing flight_class."
        )

    if (
        not isinstance(operational_timezone, str)
        or not operational_timezone
    ):
        raise FlightExecutionCompileError(
            "Flight Execution Record is missing operational_timezone."
        )

    flight_bands = load_flight_bands(
        flight_class=flight_class,
    )

    applicable_flight_band = resolve_applicable_flight_band(
        flight_bands=flight_bands,
        operational_timezone=operational_timezone,
    )

    if applicable_flight_band is None:
        raise FlightExecutionCompileError(
            "No active Flight Band permits mission compilation."
        )

    minimum_agl_ft = applicable_flight_band.get("min_agl_ft")
    maximum_agl_ft = applicable_flight_band.get("max_agl_ft")
    flight_band_id = applicable_flight_band.get("flight_band_id")
    commanded_cruise_speed_ft_s = applicable_flight_band.get("commanded_cruise_speed_ft_s")

    if (
        isinstance(commanded_cruise_speed_ft_s, bool)
        or not isinstance(commanded_cruise_speed_ft_s, (int, float))
        or commanded_cruise_speed_ft_s <= 0
    ):
        raise FlightExecutionCompileError(
            "Applicable Flight Band is missing a valid "
            "commanded_cruise_speed_ft_s."
        )

    if (
        isinstance(minimum_agl_ft, bool)
        or not isinstance(minimum_agl_ft, (int, float))
        or minimum_agl_ft <= 0
    ):
        raise FlightExecutionCompileError(
            "Applicable Flight Band is missing a valid min_agl_ft."
        )

    if (
        isinstance(maximum_agl_ft, bool)
        or not isinstance(maximum_agl_ft, (int, float))
        or maximum_agl_ft <= minimum_agl_ft
    ):
        raise FlightExecutionCompileError(
            "Applicable Flight Band is missing a valid max_agl_ft."
        )

    return (
        flight_band_id,
        minimum_agl_ft,
        maximum_agl_ft,
        commanded_cruise_speed_ft_s,
    )


def build_mission_items(
    launch_assertion: dict[str, Any],
    waypoint_coordinates: list[list[float]],
    waypoint_altitudes: list[float],
    route_conformance_segments: list[dict[str, Any]],
    route_waypoint_ranges: list[dict[str, int]],
    minimum_agl_ft: int | float,
    assigned_relative_altitude_ft: int | float,
    arrival_coordinate: list[float],
    failsafe_branches: list[dict[str, Any]],
    drop_address: dict[str, Any] | None = None,
    outbound_waypoint_count: int | None = None,
) -> list[dict[str, Any]]:
    """Build the ordered DroneNav mission stream."""

    if not waypoint_coordinates:
        return []

    if len(waypoint_altitudes) != len(waypoint_coordinates):
        raise FlightExecutionCompileError(
            "Route waypoint altitude count does not match waypoint count."
        )

    if (
        isinstance(minimum_agl_ft, bool)
        or not isinstance(minimum_agl_ft, (int, float))
        or minimum_agl_ft <= 0
    ):
        raise FlightExecutionCompileError(
            "Mission minimum_agl_ft must be a positive number."
        )

    if (
        not isinstance(arrival_coordinate, list)
        or len(arrival_coordinate) < 2
    ):
        raise FlightExecutionCompileError(
            "Scheduled corridor flight requires an arrival coordinate."
        )

    departure_ground_elevation_ft = (
        route_conformance_segments[0]["ground_elevation_ft"]
    )

    takeoff_altitude_meters = absolute_altitude_meters(
        departure_ground_elevation_ft,
        assigned_relative_altitude_ft,
    )

    destination_ground_elevation_ft = (
        route_conformance_segments[-1]["ground_elevation_ft"]
    )

    landing_altitude_meters = absolute_altitude_meters(
        destination_ground_elevation_ft,
        0,
    )

    launch_parameters = launch_assertion.get("parameters")

    if not isinstance(launch_parameters, dict):
        raise FlightExecutionCompileError(
            "Launch assertion is missing its parameters object."
        )

    launch_coordinate = launch_parameters.get("coordinate")

    if (
        not isinstance(launch_coordinate, list)
        or len(launch_coordinate) < 2
    ):
        raise FlightExecutionCompileError(
            "Launch assertion is missing its coordinate."
        )

    mission_items: list[dict[str, Any]] = [
        {
            "sequence": 0,
            "command": "MAV_CMD_NAV_TAKEOFF",
            "parameters": {
            "latitude": launch_coordinate[1],
            "longitude": launch_coordinate[0],
            "altitude_meters": takeoff_altitude_meters,
            },
        }
    ]

    drop_address_coordinate = None
    drop_address_altitude_meters = None

    if drop_address is not None:
        if (
            outbound_waypoint_count is None
            or outbound_waypoint_count <= 0
            or outbound_waypoint_count >= len(waypoint_coordinates)
        ):
            raise FlightExecutionCompileError(
                "Invalid outbound waypoint count for Drop Address flight."
            )

        drop_address_coordinate = [
            drop_address["longitude"],
            drop_address["latitude"],
        ]

        drop_address_altitude_meters = absolute_altitude_meters(
            drop_address["ground_elevation_ft"],
            DROP_ADDRESS_DELIVERY_ALTITUDE_AGL_FT,
        )

    for waypoint_index, (coordinate, altitude_meters) in enumerate(
        zip(
            waypoint_coordinates,
            waypoint_altitudes,
        )
    ):
        mission_items.append({
            "sequence": len(mission_items),
            "waypoint_index": waypoint_index,
            "command": "MAV_CMD_NAV_WAYPOINT",
            "parameters": {
                "latitude": coordinate[1],
                "longitude": coordinate[0],
                "altitude_meters": altitude_meters,
            },
        })

        if (
            drop_address is not None
            and waypoint_index + 1 == outbound_waypoint_count
        ):
            mission_items.append({
                "sequence": len(mission_items),
                "command": "MAV_CMD_NAV_WAYPOINT",
                "operational_phase": "drop_address",
                "parameters": {
                    "latitude": drop_address_coordinate[1],
                    "longitude": drop_address_coordinate[0],
                    "altitude_meters": drop_address_altitude_meters,
                },
            })

            mission_items.append({
                "sequence": len(mission_items),
                "command": "MAV_CMD_NAV_LOITER_UNLIM",
                "operational_phase": "drop_address",
                "parameters": {
                    "latitude": drop_address_coordinate[1],
                    "longitude": drop_address_coordinate[0],
                    "altitude_meters": drop_address_altitude_meters,
                },
            })

    mission_items.append({
        "sequence": len(mission_items),
        "command": "MAV_CMD_NAV_LAND",
        "parameters": {
            "latitude": arrival_coordinate[1],
            "longitude": arrival_coordinate[0],
            "altitude_meters": landing_altitude_meters,
        },
    })

    for branch in failsafe_branches:
        coordinate = branch["coordinate"]

        sequence = len(mission_items)

        mission_items.append({
            "sequence": sequence,
            "command": "MAV_CMD_NAV_LAND",
            "parameters": {
                "latitude": coordinate[1],
                "longitude": coordinate[0],
            },
        })

        branch["mission_sequence"] = sequence

    return mission_items


def build_departure_transition(
    launch_assertion: dict[str, Any],
    route_conformance_segments: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build the departure DronePort-to-Route transition geometry."""

    launch_coordinate = launch_assertion["parameters"]["coordinate"]
    first_route_coordinate = (
        route_conformance_segments[0]["start_coordinate"]
    )

    return {
        "coordinate": build_transition_coordinate(
            launch_coordinate,
            first_route_coordinate,
        ),
        "diameter_ft": TRANSITION_DIAMETER_FT,
    }


def build_arrival_transition(
    arrival_coordinate: list[float],
    route_conformance_segments: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build the final Route-to-arrival DronePort transition geometry."""

    last_route_coordinate = (
        route_conformance_segments[-1]["end_coordinate"]
    )

    return {
        "coordinate": build_transition_coordinate(
            last_route_coordinate,
            arrival_coordinate,
        ),
        "diameter_ft": TRANSITION_DIAMETER_FT,
    }


def build_managed_intersections(
    route_assertions: list[dict[str, Any]],
    route_conformance_segments: list[dict[str, Any]],
    side: str,
) -> list[dict[str, Any]]:
    """Build managed intersections along the ordered Route path."""

    managed_intersections: list[dict[str, Any]] = []

    for segment_position in range(
        len(route_conformance_segments) - 1
    ):
        incoming_segment = route_conformance_segments[
            segment_position
        ]
        outgoing_segment = route_conformance_segments[
            segment_position + 1
        ]

        route_node_id = incoming_segment["end_route_node_id"]

        if route_node_id is None:
            continue

        if not (
            is_managed_intersection(route_node_id)
            or is_managed_turn(route_node_id)
        ):
            continue

        route_index = incoming_segment["route_index"]

        next_route_index = outgoing_segment["route_index"]

        current_parameters = route_assertions[
            route_index
        ]["parameters"]

        next_parameters = route_assertions[
            next_route_index
        ]["parameters"]

        is_route_boundary = (
            route_index != next_route_index
        )

        if is_route_boundary:
            holding_field = (
                "reverse_holding_coordinate"
                if current_parameters["operational_reversed"]
                else "forward_holding_coordinate"
            )

            holding_coordinate = current_parameters[
                "segment_attributes"
            ][-1].get(holding_field)
        else:
            holding_coordinate = select_route_holding_coordinate(
                endpoint=incoming_segment["end_coordinate"],
                adjacent_coordinate=incoming_segment["start_coordinate"],
                setback_ft=incoming_segment["route_width_ft"],
            )

        if holding_coordinate is None:
            raise FlightExecutionCompileError(
                "Managed intersection holding coordinate is missing "
                f"for Route {current_parameters['route_id']} "
                f"segment {incoming_segment['route_segment_index']}."
            )

        start_coordinate = incoming_segment["start_coordinate"]
        end_coordinate = incoming_segment["end_coordinate"]
        route_width_ft = incoming_segment["route_width_ft"]

        offset_ft = route_width_ft / 4.0
        if side == "left":
            offset_ft = -offset_ft

        offset_start, offset_end = offset_segment(
            start_coordinate,
            end_coordinate,
            offset_ft,
        )

        holding_coordinate = [
            holding_coordinate[0] + offset_end[0] - end_coordinate[0],
            holding_coordinate[1] + offset_end[1] - end_coordinate[1],
        ]

        pause_setback_ft = TRANSITION_DIAMETER_FT / 2
        hold_setback_ft = incoming_segment["route_width_ft"]

        test_pause_coordinate = [
            offset_end[0]
            + (holding_coordinate[0] - offset_end[0])
            * pause_setback_ft / hold_setback_ft,
            offset_end[1]
            + (holding_coordinate[1] - offset_end[1])
            * pause_setback_ft / hold_setback_ft,
        ]

        managed_type = (
            "intersection"
            if is_managed_intersection(route_node_id)
            else "turn"
        )

        managed_intersections.append({
            "type": managed_type,
            "route_node_id": str(route_node_id),
            "from_route_id": current_parameters["route_id"],
            "to_route_id": next_parameters["route_id"],
            "from_route_index": route_index,
            "from_route_segment_index": incoming_segment[
                "route_segment_index"
            ],
            "to_route_index": next_route_index,
            "to_route_segment_index": outgoing_segment[
                "route_segment_index"
            ],
            "holding_coordinate": holding_coordinate,
            "test_pause_coordinate": test_pause_coordinate,
        })

    return managed_intersections


def build_route_transitions(
    route_assertions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build derived transition geometry between ordered Routes."""

    transitions: list[dict[str, Any]] = []

    for route_index in range(len(route_assertions) - 1):
        current_parameters = route_assertions[route_index]["parameters"]
        next_parameters = route_assertions[route_index + 1]["parameters"]

        current_end = current_parameters["coordinates"][-1]
        next_start = next_parameters["coordinates"][0]

        transitions.append({
            "from_route_index": route_index,
            "to_route_index": route_index + 1,
            "coordinate": build_transition_coordinate(
                current_end,
                next_start,
            ),
            "diameter_ft": TRANSITION_DIAMETER_FT,
        })

    return transitions


def build_route_conformance_segments(
    route_assertions: list[dict[str, Any]],
    side: str,
) -> list[dict[str, Any]]:
    """Build ordered Route segments for in-flight conformance evaluation."""

    conformance_segments: list[dict[str, Any]] = []

    route_lanes = build_continuous_route_lane_coordinates(
      route_assertions=route_assertions,
      side=side,
    )

    for route_index, route_assertion in enumerate(route_assertions):
        parameters = route_assertion["parameters"]
        route_id = parameters["route_id"]
        coordinates = parameters["coordinates"]
        segment_attributes = parameters["segment_attributes"]
        lane_coordinates = route_lanes[route_index]

        route_node_by_index = {
            connection["waypoint_index"]: str(
                connection["route_node_id"]
            )
            for connection in parameters["route_node_connections"]
        }

        for segment_index in range(len(coordinates) - 1):
            start_coordinate = coordinates[segment_index]
            end_coordinate = coordinates[segment_index + 1]
            attributes = segment_attributes[segment_index]

            conformance_segments.append({
                "route_id": route_id,
                "route_index": route_index,
                "route_segment_index": segment_index,
                "start_coordinate": start_coordinate,
                "end_coordinate": end_coordinate,
                "operational_start_coordinate": lane_coordinates[segment_index],
                "operational_end_coordinate": lane_coordinates[segment_index + 1],
                "route_width_ft": attributes["route_width_ft"],
                "ground_elevation_ft": attributes["ground_elevation_ft"],
                "failsafe_coordinate": attributes.get("failsafe_coordinate"),
                "end_route_node_id": route_node_by_index.get(
                    segment_index + 1
                ),
            })

    return conformance_segments


def interpret_flight_execution(
    document: dict[str, Any],
    flight_band_id: str,
    minimum_agl_ft: int | float,
    maximum_agl_ft: int | float,
    assigned_relative_altitude_ft: int | float,
    commanded_cruise_speed_ft_s: float,
    planned_deceleration_ft_s2: float,
    landing_assignment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Interpret a Flight Execution Record into an ordered NAVProxy command stream.
    """

    flight_execution = document.get("flight_execution")

    if not isinstance(flight_execution, dict):
        raise FlightExecutionCompileError(
            "Input JSON is missing the flight_execution object."
        )

    flight_execution_id = flight_execution.get("flight_execution_id")

    if not isinstance(flight_execution_id, str) or not flight_execution_id:
        raise FlightExecutionCompileError(
            "flight_execution is missing flight_execution_id."
        )

    destination_type = flight_execution.get(
        "destination_type",
        "droneport",
    )

    drop_address = None

    if destination_type == "drop_address":
        drop_address_id = flight_execution.get("drop_address_id")

        if not drop_address_id:
            raise FlightExecutionCompileError(
                "Drop Address Flight Execution is missing drop_address_id."
            )

        drop_address = get_residential_destination_by_id(
            drop_address_id
        )

        if drop_address is None:
            raise FlightExecutionCompileError(
                f"Drop Address not found: {drop_address_id}"
            )

    assertions: list[dict[str, Any]] = []

    launch_assertion = build_launch_position_assertion(
        flight_execution=flight_execution,
    )

    assertions.append({
        "sequence": len(assertions),
        **launch_assertion,
    })

    departure_assertion = build_departure_time_assertion(
        flight_execution=flight_execution,
    )

    if departure_assertion is not None:
        assertions.append({
            "sequence": len(assertions),
            **departure_assertion,
        })

    flight_band_assertion = build_flight_band_assertion(
        flight_execution=flight_execution,
    )

    if flight_band_assertion is not None:
        assertions.append({
            "sequence": len(assertions),
            **flight_band_assertion,
        })

    arrival_assertion = build_arrival_position_assertion(
        flight_execution=flight_execution,
        landing_assignment=landing_assignment,
    )

    assertions.append({
        "sequence": len(assertions),
        **arrival_assertion,
    })

    if landing_assignment is not None:
        landing_coordinate = landing_assignment["coordinate"]
    else:
        landing_coordinate = arrival_assertion["parameters"]["coordinate"]

    route_assertions = build_route_assertions(
        flight_execution=flight_execution,
    )

    departure_route_node_id = launch_assertion["parameters"].get(
        "route_node_id"
    )

    if route_assertions and not departure_route_node_id:
        raise FlightExecutionCompileError(
            "A Route Flight Execution requires a departure Route Node."
        )

    route_assertions = build_operational_route_assertions(
        route_assertions=route_assertions,
        departure_route_node_id=departure_route_node_id,
    )

    outbound_route_assertions = route_assertions
    return_route_assertions = []

    if destination_type == "drop_address":
        route_count = len(route_assertions)

        if route_count == 0 or route_count % 2 != 0:
            raise FlightExecutionCompileError(
                "Invalid Drop Address Route sequence."
            )

        midpoint = route_count // 2

        outbound_route_assertions = route_assertions[:midpoint]
        return_route_assertions = route_assertions[midpoint:]

    for route_assertion in route_assertions:
        assertions.append({
                "sequence": len(assertions),
                **route_assertion,
        })

    waypoint_coordinates = build_route_lane_waypoint_coordinates(
        outbound_route_assertions,
        side="right",
    )

    if destination_type == "drop_address":
        waypoint_coordinates.extend(
            build_route_lane_waypoint_coordinates(
                return_route_assertions,
                side="right",
            )
        )

    waypoint_altitudes = build_route_waypoint_altitudes(
        outbound_route_assertions,
        assigned_relative_altitude_ft,
    )

    if destination_type == "drop_address":
        waypoint_altitudes.extend(
            build_route_waypoint_altitudes(
                return_route_assertions,
                assigned_relative_altitude_ft,
            )
        )

    if destination_type == "drop_address":
        route_assertions = (
            outbound_route_assertions
            + return_route_assertions
        )

    route_waypoint_ranges = build_route_waypoint_ranges(
        route_assertions
    )

    route_conformance_segments = build_route_conformance_segments(
        outbound_route_assertions,
        side="right",
    )

    if destination_type == "drop_address":
        return_conformance_segments = build_route_conformance_segments(
            return_route_assertions,
            side="right",
        )

        route_index_offset = len(outbound_route_assertions)

        for segment in return_conformance_segments:
            segment["route_index"] += route_index_offset

        route_conformance_segments.extend(
            return_conformance_segments
        )

    if destination_type == "drop_address":
        outbound_segment_count = len(
            route_conformance_segments
        ) - len(return_conformance_segments)

        route_turns = identify_route_turns(
            route_conformance_segments[:outbound_segment_count]
        )

        return_turns = identify_route_turns(
            return_conformance_segments
        )

        for turn in return_turns:
            turn["incoming_segment_index"] += outbound_segment_count
            turn["outgoing_segment_index"] += outbound_segment_count

        route_turns.extend(return_turns)

    else:
        route_turns = identify_route_turns(
            route_conformance_segments,
        )

    launch_parameters = launch_assertion["parameters"]
    departure_coordinate = launch_parameters["coordinate"]

    failsafe_branches = build_failsafe_branches(
        route_conformance_segments,
        departure_coordinate,
    )

    if destination_type == "drop_address":
        outbound_segment_count = len(
            route_conformance_segments
        ) - len(return_conformance_segments)

        managed_intersections = build_managed_intersections(
            outbound_route_assertions,
            route_conformance_segments[:outbound_segment_count],
            side="right",
        )

        managed_intersections.extend(
            build_managed_intersections(
                route_assertions,
                return_conformance_segments,
                side="right",
            )
        )

        route_transitions = build_route_transitions(
            outbound_route_assertions
        )

        return_transitions = build_route_transitions(
            return_route_assertions
        )

        route_index_offset = len(outbound_route_assertions)

        for transition in return_transitions:
            transition["from_route_index"] += route_index_offset
            transition["to_route_index"] += route_index_offset

        route_transitions.extend(return_transitions)

    else:
        managed_intersections = build_managed_intersections(
            route_assertions,
            route_conformance_segments,
            side="right",
        )

        route_transitions = build_route_transitions(
            route_assertions
        )

    departure_transition = build_departure_transition(
        launch_assertion,
        route_conformance_segments,
    )

    arrival_transition = build_arrival_transition(
        landing_coordinate,
        route_conformance_segments,
    )

    outbound_waypoint_count = (
        sum(
            len(route["parameters"]["coordinates"])
            for route in outbound_route_assertions
        )
        if destination_type == "drop_address"
        else None
    )

    mission_items = build_mission_items(
        launch_assertion=launch_assertion,
        waypoint_coordinates=waypoint_coordinates,
        waypoint_altitudes=waypoint_altitudes,
        route_conformance_segments=route_conformance_segments,
        route_waypoint_ranges=route_waypoint_ranges,
        minimum_agl_ft=minimum_agl_ft,
        assigned_relative_altitude_ft=assigned_relative_altitude_ft,
        arrival_coordinate=landing_coordinate,
        failsafe_branches=failsafe_branches,
        drop_address=drop_address,
        outbound_waypoint_count=outbound_waypoint_count,
    )

    geofence_commands = []

    if destination_type == "drop_address":
        destination_site_id = flight_execution.get(
            "destination_site_id"
        )

        if (
            not isinstance(destination_site_id, str)
            or not destination_site_id
        ):
            raise FlightExecutionCompileError(
                "Drop Address Flight Execution is missing "
                "destination_site_id."
            )

        try:
            geofence_definition = collect_site_exclusions(
                destination_site_id,
            )

            geofence_commands = build_geofence_commands(
                geofence_definition,
            )

        except Exception as error:
            raise FlightExecutionCompileError(
                "Drop Address geofence compilation failed: "
                f"{error}"
            ) from error

    mission_stages = []
    drop_address_excursion = None

    if destination_type == "drop_address":
        network_waypoints = {
            item["waypoint_index"]: item["sequence"]
            for item in mission_items
            if "waypoint_index" in item
        }

        terminal_transition = {
            "coordinate": return_conformance_segments[0]["start_coordinate"],
            "diameter_ft": TRANSITION_DIAMETER_FT,
        }

        delivery_hold_item = next(
            item for item in mission_items
            if item.get("operational_phase") == "drop_address"
            and item["command"] == "MAV_CMD_NAV_LOITER_UNLIM"
        )

        drop_address_excursion = {
            "delivery_hold_sequence": delivery_hold_item["sequence"],
            "delivery_hold_parameters": delivery_hold_item["parameters"],
            "exit_sequence": network_waypoints[
                outbound_waypoint_count - 1
            ],
            "reentry_sequence": network_waypoints[
                outbound_waypoint_count
            ],
            "return_segment_index": outbound_segment_count,
            "terminal_transition": terminal_transition,
        }

        mission_stages.append({
            "name": "package_delivery",
            "mission_sequence": delivery_hold_item["sequence"],
            "parameters": {
                "hold_position": delivery_hold_item["parameters"],
                "resume_sequence": network_waypoints[
                    outbound_waypoint_count
                ],
            },
        })

    failsafe_jump_map = build_failsafe_jump_map(
        mission_items=mission_items,
        route_waypoint_ranges=route_waypoint_ranges,
        route_conformance_segments=route_conformance_segments,
        failsafe_branches=failsafe_branches,
    )

    return {
        "flight_execution_id": flight_execution_id,
        "flight_band_id": flight_band_id,
        "assertions": assertions,
        "assigned_relative_altitude_ft": assigned_relative_altitude_ft,
        "mission": {
            "minimum_agl_ft": minimum_agl_ft,
            "maximum_agl_ft": maximum_agl_ft,
            "route_waypoint_ranges": route_waypoint_ranges,
            "route_conformance_segments": route_conformance_segments,
            "route_turns": route_turns,
            "departure_transition": departure_transition,
            "route_transitions": route_transitions,
            "managed_intersections": managed_intersections,
            "failsafe_branches": failsafe_branches,
            "failsafe_jump_map": failsafe_jump_map,
            "arrival_transition": arrival_transition,
            "mission_items": mission_items,
            "geofence_commands": geofence_commands,
            "drop_address_excursion": drop_address_excursion,
            "mission_stages": mission_stages,
        },
    }


def compile_flight_execution(
    flight_execution: dict[str, Any],
    flight_band_id: str,
    minimum_agl_ft: int | float,
    maximum_agl_ft: int | float,
    assigned_relative_altitude_ft: int | float,
    commanded_cruise_speed_ft_s: float,
    planned_deceleration_ft_s2: float,
    landing_assignment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile an already-loaded FER into the NAVProxy IR."""

    if not isinstance(flight_execution, dict):
        raise FlightExecutionCompileError(
            "flight_execution must be a JSON object."
        )

    return interpret_flight_execution(
        document={"flight_execution": flight_execution},
        flight_band_id=flight_band_id,
        minimum_agl_ft=minimum_agl_ft,
        maximum_agl_ft=maximum_agl_ft,
        assigned_relative_altitude_ft=assigned_relative_altitude_ft,
        commanded_cruise_speed_ft_s=commanded_cruise_speed_ft_s,
        planned_deceleration_ft_s2=planned_deceleration_ft_s2,
        landing_assignment=landing_assignment,
    )


def load_json(path: Path) -> dict[str, Any]:
    """Load a JSON object from disk."""

    try:
        with path.open("r", encoding="utf-8") as input_file:
            value = json.load(input_file)
    except FileNotFoundError as exc:
        raise FlightExecutionCompileError(
            f"Input file not found: {path}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise FlightExecutionCompileError(
            f"Invalid JSON in {path}: {exc}"
        ) from exc
    except OSError as exc:
        raise FlightExecutionCompileError(
            f"Could not read input file {path}: {exc}"
        ) from exc

    if not isinstance(value, dict):
        raise FlightExecutionCompileError(
            f"Expected a JSON object in {path}."
        )

    return value


def build_transition_coordinate(
    first_coordinate: list[float],
    second_coordinate: list[float],
) -> list[float]:
    """Return the midpoint between two transition coordinates."""

    return [
        (first_coordinate[0] + second_coordinate[0]) / 2,
        (first_coordinate[1] + second_coordinate[1]) / 2,
    ]


def mph_to_meters_per_second(
    value: int | float,
) -> float:
    """Convert miles per hour to meters per second."""

    return value * 0.44704


def absolute_altitude_meters(
    ground_elevation_ft: int | float,
    agl_ft: int | float,
) -> float:
    """Return absolute flight altitude in meters."""

    return (
        ground_elevation_ft
        + agl_ft
    ) * 0.3048


def build_change_speed_item(
    speed_limit_mph: int | float,
) -> dict[str, Any]:
    """Build a MAVLink speed-change mission item."""

    return {
        "command": "MAV_CMD_DO_CHANGE_SPEED",
        "parameters": {
            "speed_type": 1,
            "speed_meters_per_second": mph_to_meters_per_second(
                speed_limit_mph
            ),
            "throttle_percent": -1,
            "absolute": 0,
        },
    }


def get_coordinate_distance_ft(
    first_coordinate: list[float],
    second_coordinate: list[float],
) -> float:
    """Return the geodesic distance between two coordinates in feet."""

    endpoint = (
        f"{DEFAULT_API_BASE_URL.rstrip('/')}"
        f"/api/routes/coordinate-distance"
    )

    try:
        response = requests.post(
            endpoint,
            json={
                "first_latitude": first_coordinate[1],
                "first_longitude": first_coordinate[0],
                "second_latitude": second_coordinate[1],
                "second_longitude": second_coordinate[0],
            },
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            timeout=DEFAULT_API_TIMEOUT_SECONDS,
        )

        response.raise_for_status()
        result = response.json()

    except requests.RequestException as exc:
        raise FlightExecutionCompileError(
            f"Could not calculate Route transition distance: {exc}"
        ) from exc

    except requests.JSONDecodeError as exc:
        raise FlightExecutionCompileError(
            "Route transition distance API returned invalid JSON."
        ) from exc

    distance_ft = result.get("distance_ft")

    if isinstance(distance_ft, bool) or not isinstance(
        distance_ft,
        (int, float),
    ):
        raise FlightExecutionCompileError(
            "Route transition distance API response is missing distance_ft."
        )

    return float(distance_ft)


def build_failsafe_branches(
    route_conformance_segments: list[dict[str, Any]],
    departure_coordinate: list[float],
) -> list[dict[str, Any]]:
    """Build unique failsafe recovery branches and segment assignments."""

    branches: list[dict[str, Any]] = []
    branch_indexes: dict[tuple[float, float], int] = {}

    for flat_segment_index, segment in enumerate(route_conformance_segments):
        coordinate = segment.get("failsafe_coordinate")

        if coordinate is None:
            coordinate = departure_coordinate

        coordinate_key = (
            float(coordinate[0]),
            float(coordinate[1]),
        )

        branch_index = branch_indexes.get(coordinate_key)

        if branch_index is None:
            branch_index = len(branches)
            branch_indexes[coordinate_key] = branch_index

            branches.append({
                "branch_index": branch_index,
                "coordinate": [
                    coordinate_key[0],
                    coordinate_key[1],
                ],
                "route_segment_indexes": [],
            })

        branches[branch_index]["route_segment_indexes"].append(
            flat_segment_index
        )

    return branches


def build_failsafe_jump_map(
    mission_items: list[dict[str, Any]],
    route_waypoint_ranges: list[dict[str, int]],
    route_conformance_segments: list[dict[str, Any]],
    failsafe_branches: list[dict[str, Any]],
) -> list[dict[str, int]]:
    """Build compressed NAV mission-index ranges for failsafe recovery."""

    segment_to_recovery: dict[int, int] = {}

    for branch in failsafe_branches:
        recovery_mission_sequence = branch.get(
            "mission_sequence"
        )

        if not isinstance(recovery_mission_sequence, int):
            raise FlightExecutionCompileError(
                "Failsafe branch is missing mission_sequence."
            )

        for flat_segment_index in branch["route_segment_indexes"]:
            segment_to_recovery[flat_segment_index] = (
                recovery_mission_sequence
            )

    nav_assignments: list[tuple[int, int]] = []

    for item in mission_items:
        if item.get("command") != "MAV_CMD_NAV_WAYPOINT":
            continue

        waypoint_index = item.get("waypoint_index")

        if not isinstance(waypoint_index, int):
            continue

        flat_segment_index = None

        for waypoint_range in route_waypoint_ranges:
            if (
                waypoint_range["start_waypoint_index"]
                <= waypoint_index
                <= waypoint_range["end_waypoint_index"]
            ):
                route_index = waypoint_range["route_index"]

                route_waypoint_index = (
                    waypoint_index
                    - waypoint_range["start_waypoint_index"]
                )

                route_segment_index = max(
                    0,
                    route_waypoint_index - 1,
                )

                for index, segment in enumerate(
                    route_conformance_segments
                ):
                    if (
                        segment["route_index"] == route_index
                        and segment["route_segment_index"]
                        == route_segment_index
                    ):
                        flat_segment_index = index
                        break

                break

        if flat_segment_index is None:
            raise FlightExecutionCompileError(
                "Internal compiler consistency error: "
                "NAV waypoint could not be mapped to a Route segment."
            )

        recovery_mission_sequence = segment_to_recovery.get(
            flat_segment_index
        )

        if recovery_mission_sequence is None:
            raise FlightExecutionCompileError(
                "Internal compiler consistency error: "
                "Route segment has no compiled failsafe recovery branch."
            )

        nav_assignments.append((
            item["sequence"],
            recovery_mission_sequence,
        ))

    if not nav_assignments:
        return []

    jump_map: list[dict[str, int]] = []

    range_start = 0
    current_recovery = nav_assignments[0][1]

    for mission_sequence, recovery_mission_sequence in nav_assignments[1:]:
        if recovery_mission_sequence == current_recovery:
            continue

        jump_map.append({
            "start_mission_sequence": range_start,
            "end_mission_sequence": mission_sequence - 1,
            "recovery_mission_sequence": current_recovery,
        })

        range_start = mission_sequence
        current_recovery = recovery_mission_sequence

    first_failsafe_sequence = min(
        branch["mission_sequence"]
        for branch in failsafe_branches
    )

    final_happy_path_sequence = (
        first_failsafe_sequence - 2
    )

    jump_map.append({
        "start_mission_sequence": range_start,
        "end_mission_sequence": final_happy_path_sequence,
        "recovery_mission_sequence": current_recovery,
    })

    return jump_map


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Interpret a DroneNav Flight Execution Record into an "
            "operational NAVProxy command stream."
        )
    )

    parser.add_argument(
        "flight_execution",
        type=Path,
        help=(
            "Path to JSON containing the flight_execution object."
        ),
    )

    return parser.parse_args()


def main() -> int:
    if len(sys.argv) < 2:
        print(
            "Usage: python -m tooling.fer_compiler "
            "<flight_execution_record.json>",
            file=sys.stderr,
        )
        return 2

    arguments = parse_arguments()

    try:
        document = load_json(arguments.flight_execution)

        flight_execution = document.get("flight_execution")

        if not isinstance(flight_execution, dict):
            raise FlightExecutionCompileError(
                "Input JSON is missing the flight_execution object."
            )

        (
            flight_band_id,
            minimum_agl_ft,
            maximum_agl_ft,
            commanded_cruise_speed_ft_s,
        ) = resolve_mission_altitude_band( flight_execution )

        assigned_relative_altitude_ft = (
            minimum_agl_ft + VERTICAL_CONFORMANCE_MARGIN_FT
        )

        aircraft = get_aircraft_by_id(
            flight_execution["aircraft_id"]
        )

        if aircraft is None:
            raise FlightExecutionCompileError(
                "Aircraft record not found."
            )

        try:
            planned_deceleration_ft_s2 = (
                validate_turn_aircraft_performance(aircraft, commanded_cruise_speed_ft_s)
            )
        except ValueError as exc:
            raise FlightExecutionCompileError(
                str(exc)
            ) from exc

        assertion_stream = compile_flight_execution(
            flight_execution=flight_execution,
            flight_band_id=flight_band_id,
            minimum_agl_ft=minimum_agl_ft,
            maximum_agl_ft=maximum_agl_ft,
            assigned_relative_altitude_ft=assigned_relative_altitude_ft,
            commanded_cruise_speed_ft_s=commanded_cruise_speed_ft_s,
            planned_deceleration_ft_s2=planned_deceleration_ft_s2,
        )

        json.dump(assertion_stream, sys.stdout, indent=2)
        sys.stdout.write("\n")

        return 0

    except FlightExecutionCompileError as exc:
        print(f"Compile error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())


