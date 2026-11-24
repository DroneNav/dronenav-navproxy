from __future__ import annotations

import json
import logging
import ssl
import pika
import math
import time

from app.config.database import engine

from app.navproxy.telemetry.telemetry_publisher import (
    RABBITMQ_HOST,
    RABBITMQ_PORT,
    RABBITMQ_VHOST,
    get_rabbitmq_credentials,
)
from app.models.flight_execution_model import (
    select_flight_execution_route_ranges,
)
from app.models.route_occupancy_state_model import (
    select_route_occupancy_state,
    update_route_occupancy_state,
    update_active_route_position,
    set_route_intersection_hold,
    clear_route_intersection_hold,
    select_next_intersection_hold,
    lock_route_flight_band_allocation,
    select_oldest_destination_route_hold,
)
from app.services.intersection_state_service import (
    clear_intersection_slot,
    occupy_intersection_slot,
    reserve_intersection_slot,
)
from app.models.intersection_state_model import (
    select_intersection_state,
    select_active_flight_intersection,
    lock_intersection_slot,
    lock_flight_intersection,
)

FER_ROUTE_RANGE_CACHE: dict[
    str,
    list[dict],
] = {}

LAST_POSITION_UPDATE_AT: dict[str, float] = {}

LOGGER = logging.getLogger(__name__)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

RSE_TELEMETRY_QUEUE = "dronenav.telemetry.rse"


def main() -> None:
    username, password = get_rabbitmq_credentials()

    credentials = pika.PlainCredentials(
        username,
        password,
    )

    ssl_context = ssl.create_default_context()

    parameters = pika.ConnectionParameters(
        host=RABBITMQ_HOST,
        port=RABBITMQ_PORT,
        virtual_host=RABBITMQ_VHOST,
        credentials=credentials,
        ssl_options=pika.SSLOptions(
            ssl_context,
            RABBITMQ_HOST,
        ),
    )

    connection = pika.BlockingConnection(parameters)
    channel = connection.channel()

    LOGGER.info(
        "RSE telemetry collector started: queue=%s",
        RSE_TELEMETRY_QUEUE,
    )

    try:
        for method, properties, body in channel.consume(
            RSE_TELEMETRY_QUEUE,
            inactivity_timeout=1.0,
            auto_ack=False,
        ):
            if body is None:
                continue

            try:
                message = json.loads(
                    body.decode("utf-8")
                )

                navproxy_messages = process_telemetry(message)

                for navproxy_message in navproxy_messages or []:
                    channel.basic_publish(
                        exchange="dronenav.control",
                        routing_key=(
                            "navproxy." + navproxy_message["flight_execution_id"]
                        ),
                        body=json.dumps(navproxy_message),
                        properties=pika.BasicProperties(
                            content_type="application/json",
                            delivery_mode=2,
                        ),
                    )

                channel.basic_ack(
                    delivery_tag=method.delivery_tag
                )

            except Exception:
                LOGGER.exception(
                    "RSE telemetry processing failed"
                )

                channel.basic_nack(
                    delivery_tag=method.delivery_tag,
                    requeue=False,
                )

    except KeyboardInterrupt:
        pass

    finally:
        channel.cancel()
        connection.close()


def get_fer_route_ranges(
    flight_execution_id: str,
) -> list[dict]:
    """Return cached Route mission ranges for a Flight Execution."""

    route_ranges = FER_ROUTE_RANGE_CACHE.get(
        flight_execution_id
    )

    if route_ranges is None:
        route_ranges = select_flight_execution_route_ranges(
            flight_execution_id
        )

        if not route_ranges:
            raise ValueError(
                "No Route ranges found for Flight Execution "
                f"{flight_execution_id}."
            )

        FER_ROUTE_RANGE_CACHE[flight_execution_id] = (
            route_ranges
        )

    return route_ranges


def get_route_for_mission_sequence(
    route_ranges: list[dict],
    mission_sequence: int,
):
    """Return the Route range containing the mission sequence."""

    for index, route in enumerate(route_ranges):
        start_sequence = route.get(
            "start_mission_sequence"
        )
        end_sequence = route.get(
            "end_mission_sequence"
        )

        if (
            start_sequence is not None
            and end_sequence is not None
            and start_sequence
            <= mission_sequence
            <= end_sequence
        ):
            previous_route = (
                route_ranges[index - 1]
                if index > 0
                else None
            )

            next_route = (
                route_ranges[index + 1]
                if index + 1 < len(route_ranges)
                else None
            )

            return route, previous_route, next_route

    return None, None, None


def get_route_segment_for_global_index(
    route_ranges: list[dict],
    global_segment_index: int,
) -> tuple[int, int]:
    """Map a global geographic segment index to its Route."""

    if global_segment_index < 0:
        raise ValueError(
            "Global Route segment index cannot be negative."
        )

    remaining_index = global_segment_index

    for route_index, route in enumerate(route_ranges):
        segment_count = len(
            route["segment_mission_sequences"]
        )

        if remaining_index < segment_count:
            return route_index, remaining_index

        remaining_index -= segment_count

    raise ValueError(
        "Global Route segment index exceeds "
        "the Flight Execution's Route segments."
    )


def get_managed_intersection_for_global_segment(
    route_ranges: list[dict],
    global_segment_index: int,
) -> dict | None:
    """Find the managed intersection at the end of a segment."""

    route_index, segment_index = (
        get_route_segment_for_global_index(
            route_ranges,
            global_segment_index,
        )
    )

    for route in route_ranges:
        for intersection in route.get(
            "managed_intersections", []
        ):
            if (
                intersection["from_route_index"] == route_index
                and intersection["from_route_segment_index"]
                == segment_index
            ):
                return intersection

    return None


def get_previous_managed_intersection(
    route_ranges: list[dict],
    global_segment_index: int,
) -> dict | None:
    """Find the most recent preceding managed intersection."""

    for previous_index in range(
        global_segment_index - 1,
        -1,
        -1,
    ):
        intersection = (
            get_managed_intersection_for_global_segment(
                route_ranges,
                previous_index,
            )
        )

        if intersection is not None:
            return intersection

    return None


def get_managed_intersections_for_mission_sequence(
    route_ranges: list[dict],
    mission_sequence: int,
) -> tuple[dict | None, dict | None]:
    """
    Return intersections being approached or departed.

    The outgoing intersection begins at its approach sequence.
    The incoming intersection remains relevant after its
    departure sequence until geographic clearance.
    """

    outgoing_intersection = None
    incoming_intersection = None

    for route in route_ranges:
        for intersection in route.get(
            "managed_intersections", []
        ):
            approach_sequence = intersection[
                "approach_mission_sequence"
            ]
            departure_sequence = intersection[
                "departure_mission_sequence"
            ]

            if (
                approach_sequence <= mission_sequence
                < departure_sequence
            ):
                if (
                    outgoing_intersection is None
                    or approach_sequence
                    > outgoing_intersection[
                        "approach_mission_sequence"
                    ]
                ):
                    outgoing_intersection = intersection

            if mission_sequence >= departure_sequence:
                if (
                    incoming_intersection is None
                    or departure_sequence
                    > incoming_intersection[
                        "departure_mission_sequence"
                    ]
                ):
                    incoming_intersection = intersection

    return outgoing_intersection, incoming_intersection


def get_flight_managed_intersection(
    route_ranges: list[dict],
    route_node_id,
    sequence_number,
) -> dict | None:
    """Return a managed intersection for a specific Route occurrence."""

    for route in route_ranges:
        if route["sequence_number"] != sequence_number:
            continue

        for intersection in route.get(
            "managed_intersections", []
        ):
            if str(intersection["route_node_id"]) == str(route_node_id):
                return intersection

    return None


def distance_between_coordinates_ft(
    latitude_1: float,
    longitude_1: float,
    latitude_2: float,
    longitude_2: float,
) -> float:
    """Calculate great-circle distance between coordinates in feet."""

    earth_radius_ft = 20925524.9

    lat1 = math.radians(latitude_1)
    lat2 = math.radians(latitude_2)
    delta_lat = math.radians(latitude_2 - latitude_1)
    delta_lon = math.radians(longitude_2 - longitude_1)

    a = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1)
        * math.cos(lat2)
        * math.sin(delta_lon / 2) ** 2
    )

    return (
        2
        * earth_radius_ft
        * math.asin(min(1.0, math.sqrt(a)))
    )


def is_outside_intersection_radius(
    route: dict,
    latitude: float,
    longitude: float,
) -> bool:
    """Check whether telemetry is outside the intersection radius."""

    center_latitude = route.get("intersection_latitude")
    center_longitude = route.get("intersection_longitude")
    diameter_ft = route.get("intersection_diameter_ft")

    if (
        center_latitude is None
        or center_longitude is None
        or diameter_ft is None
    ):
        return False

    distance_ft = distance_between_coordinates_ft(
        latitude,
        longitude,
        center_latitude,
        center_longitude,
    )

    return distance_ft > diameter_ft / 2.0


def get_oldest_route_capacity_hold(
    *,
    route_id,
    flight_band_id,
):
    """Find the oldest HOLD waiting to enter a specific Route."""

    with engine.connect() as connection:
        hold = select_oldest_destination_route_hold(
            connection,
            route_id=route_id,
            flight_band_id=flight_band_id,
        )

    return dict(hold) if hold is not None else None


def grant_next_intersection_hold(
    *,
    route_node_id,
    flight_band_id,
    assigned_relative_altitude_ft,
    expected_route_occupancy_state_id=None,
):
    """Grant the oldest eligible HOLD after intersection clearance."""

    with engine.connect() as connection:
        candidate = select_next_intersection_hold(
            connection,
            route_node_id=route_node_id,
            flight_band_id=flight_band_id,
            assigned_relative_altitude_ft=assigned_relative_altitude_ft,
            lock_row=False,
        )

    if candidate is None:
        return None

    if (
        expected_route_occupancy_state_id is not None
        and str(candidate["route_occupancy_state_id"])
        != str(expected_route_occupancy_state_id)
    ):
        return None

    route_ranges = get_fer_route_ranges(
        str(candidate["flight_execution_id"])
    )
    intersection = get_flight_managed_intersection(
        route_ranges,
        route_node_id,
        candidate["sequence_number"],
    )

    if intersection is None:
        return None

    from_route = route_ranges[
        intersection["from_route_index"]
    ]
    to_route = route_ranges[
        intersection["to_route_index"]
    ]

    with engine.begin() as connection:
        lock_flight_intersection(
            connection,
            flight_execution_id=candidate[
                "flight_execution_id"
            ],
        )

        lock_route_flight_band_allocation(
            connection,
            route_id=to_route["route_id"],
            flight_band_id=flight_band_id,
        )

        lock_intersection_slot(
            connection,
            route_node_id=route_node_id,
            flight_band_id=flight_band_id,
            assigned_relative_altitude_ft=assigned_relative_altitude_ft,
        )

        next_hold = select_next_intersection_hold(
            connection,
            route_node_id=route_node_id,
            flight_band_id=flight_band_id,
            assigned_relative_altitude_ft=assigned_relative_altitude_ft,
        )

        if (
            next_hold is None
            or str(next_hold["flight_execution_id"])
            != str(candidate["flight_execution_id"])
            or str(next_hold["route_id"])
            != str(candidate["route_id"])
            or next_hold["sequence_number"]
            != candidate["sequence_number"]
        ):
            return None

        active_intersection = (
            select_active_flight_intersection(
                connection,
                flight_execution_id=next_hold[
                    "flight_execution_id"
                ],
            )
        )

        if (
            active_intersection is not None
            and str(active_intersection["route_node_id"])
            != str(route_node_id)
        ):
            return None

        granted_state_id = reserve_intersection_slot(
            connection,
            route_node_id=route_node_id,
            flight_band_id=flight_band_id,
            assigned_relative_altitude_ft=assigned_relative_altitude_ft,
            flight_execution_id=next_hold[
                "flight_execution_id"
            ],
            from_route_id=from_route["route_id"],
            to_route_id=to_route["route_id"],
        )

        if granted_state_id is None:
            return None

        clear_route_intersection_hold(
            connection,
            route_id=next_hold["route_id"],
            sequence_number=next_hold["sequence_number"],
            flight_execution_id=next_hold[
                "flight_execution_id"
            ],
            route_node_id=route_node_id,
            flight_band_id=flight_band_id,
            assigned_relative_altitude_ft=assigned_relative_altitude_ft,
        )

        LOGGER.info(
            "Managed intersection FIFO grant: "
            "flight_execution_id=%s "
            "intersection_state_id=%s",
            next_hold["flight_execution_id"],
            granted_state_id,
        )

        return {
            "message_type": "intersection.granted",
            "flight_execution_id": str(
                next_hold["flight_execution_id"]
            ),
            "payload": {
                "route_node_id": str(route_node_id),
                "intersection_state_id": str(
                    granted_state_id
                ),
            },
        }


def grant_route_capacity_hold(
    *,
    route_id,
    flight_band_id,
):
    """Grant the oldest HOLD waiting for released Route capacity."""

    oldest_hold = get_oldest_route_capacity_hold(
        route_id=route_id,
        flight_band_id=flight_band_id,
    )

    if oldest_hold is None:
        return None

    return grant_next_intersection_hold(
        route_node_id=oldest_hold[
            "intersection_hold_route_node_id"
        ],
        flight_band_id=oldest_hold[
            "flight_band_id"
        ],
        assigned_relative_altitude_ft=int(
            oldest_hold[
                "assigned_relative_altitude_ft"
            ]
        ),
        expected_route_occupancy_state_id=oldest_hold[
            "route_occupancy_state_id"
        ],
    )


def process_off_network_telemetry(
    *,
    message,
    route,
    flight_execution_id,
) -> list[dict]:
    """Release Route occupancy when an aircraft exits the network."""

    with engine.begin() as connection:
        lock_flight_intersection(
            connection,
            flight_execution_id=flight_execution_id,
        )

        occupancy = select_route_occupancy_state(
            connection,
            route_id=route["route_id"],
            sequence_number=route["sequence_number"],
            flight_execution_id=flight_execution_id,
        )

        if occupancy is None or occupancy["state"] != "active":
            return []

        if occupancy["intersection_hold_route_node_id"] is not None:
            return []

        active_intersection = select_active_flight_intersection(
            connection,
            flight_execution_id=flight_execution_id,
        )

        if active_intersection is not None:
            return []

        update_route_occupancy_state(
            connection,
            route_id=route["route_id"],
            sequence_number=route["sequence_number"],
            flight_execution_id=flight_execution_id,
            actual_exit_time=message["observed_at"],
            last_state_change_at=message["observed_at"],
            state="exited",
        )

    granted_message = grant_route_capacity_hold(
        route_id=route["route_id"],
        flight_band_id=occupancy["flight_band_id"],
    )

    if granted_message is not None:
        return [granted_message]

    return []


def process_telemetry(message: dict) -> list[dict] | None:
    """
    Process a raw telemetry observation.
    """

    flight_execution_id = message.get(
        "flight_execution_id"
    )

    if not flight_execution_id:
        raise ValueError(
            "Telemetry message is missing flight_execution_id."
        )

    route_ranges = get_fer_route_ranges(
        str(flight_execution_id)
    )

    active_route_segment_index = message.get(
        "active_route_segment_index"
    )

    if active_route_segment_index is None:
        raise ValueError(
            "Telemetry message is missing active_route_segment_index."
        )

    mission_sequence = message.get(
        "mission_sequence"
    )

    if mission_sequence is None:
        return

    route_index, route_segment_index = (
        get_route_segment_for_global_index(
            route_ranges,
            active_route_segment_index,
        )
    )

    route = route_ranges[route_index]

    if message.get("active_operational_element") == "off_network":
        return process_off_network_telemetry(
            message=message,
            route=route,
            flight_execution_id=flight_execution_id,
        )

    previous_route = (
        route_ranges[route_index - 1]
        if route_index > 0
        else None
    )

    outgoing_intersection = (
        get_managed_intersection_for_global_segment(
            route_ranges,
            active_route_segment_index,
        )
    )

    incoming_intersection = (
        get_previous_managed_intersection(
            route_ranges,
            active_route_segment_index,
        )
    )

    outgoing_intersection_from_route = None
    outgoing_intersection_to_route = None

    if outgoing_intersection is not None:
        outgoing_intersection_from_route = route_ranges[
            outgoing_intersection["from_route_index"]
        ]
        outgoing_intersection_to_route = route_ranges[
            outgoing_intersection["to_route_index"]
        ]

    incoming_intersection_from_route = None
    incoming_intersection_to_route = None

    if incoming_intersection is not None:
        incoming_intersection_from_route = route_ranges[
            incoming_intersection["from_route_index"]
        ]
        incoming_intersection_to_route = route_ranges[
            incoming_intersection["to_route_index"]
        ]

    incoming_intersection_route = incoming_intersection
    outgoing_intersection_route = outgoing_intersection

    is_inside_incoming_intersection = (
        incoming_intersection_route is not None
        and incoming_intersection_route.get(
            "intersection_latitude"
        ) is not None
        and incoming_intersection_route.get(
            "intersection_longitude"
        ) is not None
        and incoming_intersection_route.get(
            "intersection_diameter_ft"
        ) is not None
        and not is_outside_intersection_radius(
            incoming_intersection_route,
            message["latitude"],
            message["longitude"],
        )
    )

    is_inside_outgoing_intersection = (
        outgoing_intersection_route is not None
        and outgoing_intersection_route.get(
            "intersection_latitude"
        ) is not None
        and outgoing_intersection_route.get(
            "intersection_longitude"
        ) is not None
        and outgoing_intersection_route.get(
            "intersection_diameter_ft"
        ) is not None
        and not is_outside_intersection_radius(
            outgoing_intersection_route,
            message["latitude"],
            message["longitude"],
        )
    )

    is_inside_intersection_radius = (
        is_inside_incoming_intersection
        or is_inside_outgoing_intersection
    )

    route_id = route["route_id"]

    previous_route_id = (
        previous_route["route_id"]
        if previous_route is not None
        else None
    )

    final_route = route_ranges[-1]

    is_final_route_exit = (
        route["sequence_number"] == final_route["sequence_number"]
        and route_id == final_route["route_id"]
        and int(mission_sequence)
        == final_route["end_mission_sequence"]
    )

    current_route_state = (
        "exited"
        if is_final_route_exit
        else "active"
    )

    current_route_exit_time = (
        message["observed_at"]
        if is_final_route_exit
        else None
    )

    segment_mission_sequences = route.get(
        "segment_mission_sequences"
    )

    managed_route_node_id = (
        outgoing_intersection["route_node_id"]
        if outgoing_intersection is not None
        else None
    )

    is_intersection_approach = (
        outgoing_intersection is not None
    )

    is_incoming_clearance_candidate = (
        incoming_intersection_route is not None
        and not is_inside_incoming_intersection
        and incoming_intersection_route.get(
            "intersection_latitude"
        ) is not None
        and incoming_intersection_route.get(
            "intersection_longitude"
        ) is not None
        and incoming_intersection_route.get(
            "intersection_diameter_ft"
        ) is not None
    )

    if (
        not is_final_route_exit
        and not is_inside_intersection_radius
        and not is_incoming_clearance_candidate
        and isinstance(segment_mission_sequences, list)
        and segment_mission_sequences
        and not is_intersection_approach
        and int(mission_sequence) not in segment_mission_sequences
    ):
        return

    position_update_key = str(flight_execution_id)
    position_update_now = time.monotonic()

    last_position_update_at = LAST_POSITION_UPDATE_AT.get(
        position_update_key
    )

    if (
        last_position_update_at is None
        or position_update_now - last_position_update_at >= 1.0
    ):
        with engine.begin() as connection:
            update_active_route_position(
                connection,
                route_id=route_id,
                sequence_number=route["sequence_number"],
                flight_execution_id=flight_execution_id,
                latitude=message["latitude"],
                longitude=message["longitude"],
                altitude_ft=message["relative_altitude_ft"],
            )

        LAST_POSITION_UPDATE_AT[position_update_key] = (
            position_update_now
        )

    last_processed_segment_sequence = route.get(
        "_last_processed_segment_sequence"
    )

    if (
        last_processed_segment_sequence is not None
        and last_processed_segment_sequence
        == int(mission_sequence)
        and not is_inside_intersection_radius
        and not is_incoming_clearance_candidate
        and not is_intersection_approach
    ):
        return

    intersection_occupancy = None
    navproxy_messages = []
    cleared_intersection = None
    released_route = None

    with engine.begin() as connection:

        lock_flight_intersection(
            connection,
            flight_execution_id=flight_execution_id,
        )

        if managed_route_node_id is not None:
            intersection_occupancy = (
                select_route_occupancy_state(
                    connection,
                    route_id=route_id,
                    sequence_number=route["sequence_number"],
                    flight_execution_id=flight_execution_id,
                )
            )

        incoming_route_node_id = (
            incoming_intersection["route_node_id"]
            if incoming_intersection is not None
            else None
        )

        outgoing_route_node_id = (
            outgoing_intersection["route_node_id"]
            if outgoing_intersection is not None
            else None
        )

        intersection_from_route = (
            incoming_intersection_from_route
        )
        intersection_to_route = (
            incoming_intersection_to_route
        )

        active_flight_intersection = (
            select_active_flight_intersection(
                connection,
                flight_execution_id=flight_execution_id,
            )
        )

        has_conflicting_intersection = (
            active_flight_intersection is not None
            and str(active_flight_intersection["route_node_id"])
            != str(managed_route_node_id)
        )

        if (
            is_intersection_approach
            and not has_conflicting_intersection
            and intersection_occupancy is not None
            and intersection_occupancy["state"] == "active"
            and intersection_occupancy["intersection_hold_route_node_id"] is None
        ):
            current_intersection_state = select_intersection_state(
                connection,
                route_node_id=managed_route_node_id,
                flight_band_id=intersection_occupancy[
                    "flight_band_id"
                ],
                assigned_relative_altitude_ft=int(
                    intersection_occupancy[
                        "assigned_relative_altitude_ft"
                    ]
                ),
            )

            already_owned = (
                current_intersection_state is not None
                and current_intersection_state["state"] in (
                    "reserved",
                    "occupied",
                )
                and str(current_intersection_state["flight_execution_id"])
                == str(flight_execution_id)
                and str(current_intersection_state["from_route_id"])
                == str(outgoing_intersection_from_route["route_id"])
                and str(current_intersection_state["to_route_id"])
                == str(outgoing_intersection_to_route["route_id"])
            )

            if already_owned:
                intersection_state_id = current_intersection_state[
                    "intersection_state_id"
                ]
                newly_reserved = False
            else:
                intersection_state_id, newly_reserved = reserve_intersection_slot(
                    connection,
                    route_node_id=managed_route_node_id,
                    flight_band_id=intersection_occupancy[
                        "flight_band_id"
                    ],
                    assigned_relative_altitude_ft=int(
                        intersection_occupancy[
                            "assigned_relative_altitude_ft"
                        ]
                    ),
                    flight_execution_id=flight_execution_id,
                    from_route_id=outgoing_intersection_from_route[
                        "route_id"
                    ],
                    to_route_id=outgoing_intersection_to_route[
                        "route_id"
                    ],
                    return_status=True,
                )

            if intersection_state_id is not None:
                if newly_reserved:
                    navproxy_messages.append({
                        "message_type": "intersection.granted",
                        "flight_execution_id": str(flight_execution_id),
                        "payload": {
                            "route_node_id": str(managed_route_node_id),
                            "intersection_state_id": str(intersection_state_id),
                        },
                    })

                    LOGGER.info(
                        "Managed intersection reserved: "
                        "flight_execution_id=%s "
                        "route_node_id=%s "
                        "from_route_id=%s "
                        "to_route_id=%s "
                        "intersection_state_id=%s",
                        flight_execution_id,
                        managed_route_node_id,
                        outgoing_intersection_from_route["route_id"],
                        outgoing_intersection_to_route["route_id"],
                        intersection_state_id,
                    )
            else:
                hold_state_id = set_route_intersection_hold(
                    connection,
                    route_id=route["route_id"],
                    sequence_number=route["sequence_number"],
                    flight_execution_id=flight_execution_id,
                    route_node_id=managed_route_node_id,
                    flight_band_id=intersection_occupancy[
                        "flight_band_id"
                    ],
                    assigned_relative_altitude_ft=int(
                        intersection_occupancy[
                            "assigned_relative_altitude_ft"
                        ]
                    ),
                )

                hold_occupancy = select_route_occupancy_state(
                    connection,
                    route_id=route["route_id"],
                    sequence_number=route["sequence_number"],
                    flight_execution_id=flight_execution_id,
                )

                if hold_state_id is None:
                    LOGGER.error(
                        "Failed to record intersection HOLD: "
                        "flight_execution_id=%s route_id=%s "
                        "route_node_id=%s",
                        flight_execution_id,
                        route["route_id"],
                        managed_route_node_id,
                    )
                else:
                    LOGGER.info(
                        "Managed intersection HOLD recorded: "
                        "flight_execution_id=%s route_id=%s "
                        "route_node_id=%s hold_position=%s",
                        flight_execution_id,
                        route["route_id"],
                        managed_route_node_id,
                        hold_occupancy["intersection_hold_position"],
                    )

        outgoing_occupancy = intersection_occupancy

        if (
            outgoing_occupancy is None
            and outgoing_route_node_id is not None
            and is_inside_outgoing_intersection
        ):
            outgoing_occupancy = select_route_occupancy_state(
                connection,
                route_id=route_id,
                sequence_number=route["sequence_number"],
                flight_execution_id=flight_execution_id,
            )

        outgoing_intersection_state = None

        if (
            outgoing_occupancy is not None
            and is_inside_outgoing_intersection
        ):
            outgoing_intersection_state = select_intersection_state(
                connection,
                route_node_id=outgoing_route_node_id,
                flight_band_id=outgoing_occupancy["flight_band_id"],
                assigned_relative_altitude_ft=int(
                    outgoing_occupancy[
                        "assigned_relative_altitude_ft"
                    ]
                ),
            )

        outgoing_reserved_state_id = None

        if (
            outgoing_intersection_state is not None
            and outgoing_intersection_state["state"] == "reserved"
            and str(outgoing_intersection_state["flight_execution_id"])
            == str(flight_execution_id)

            and str(outgoing_intersection_state["from_route_id"])
            == str(outgoing_intersection_from_route["route_id"])

            and str(outgoing_intersection_state["to_route_id"])
            == str(outgoing_intersection_to_route["route_id"])
        ):
            outgoing_reserved_state_id = (
                outgoing_intersection_state["intersection_state_id"]
            )

        if outgoing_reserved_state_id is not None:
            occupied_state_id = occupy_intersection_slot(
                connection,
                intersection_state_id=outgoing_reserved_state_id,
                flight_execution_id=flight_execution_id,
            )

            if occupied_state_id is not None:
                LOGGER.info(
                    "Managed outgoing intersection occupied: "
                    "flight_execution_id=%s "
                    "intersection_state_id=%s "
                    "latitude=%.8f longitude=%.8f "
                    "distance_ft=%.2f radius_ft=%.2f",
                    flight_execution_id,
                    occupied_state_id,
                    message["latitude"],
                    message["longitude"],
                    distance_between_coordinates_ft(
                        message["latitude"],
                        message["longitude"],
                        outgoing_intersection_route["intersection_latitude"],
                        outgoing_intersection_route["intersection_longitude"],
                    ),
                    outgoing_intersection_route["intersection_diameter_ft"] / 2.0,
                )

        previous_occupancy = None
        previous_intersection_state_id = None
        intersection_state = None

        if (
            incoming_route_node_id is not None
            and intersection_from_route is not None
            and intersection_to_route is not None
            and (
                is_inside_incoming_intersection
                or is_incoming_clearance_candidate
            )
        ):
            previous_occupancy = select_route_occupancy_state(
                connection,
                route_id=intersection_from_route["route_id"],
                sequence_number=intersection_from_route["sequence_number"],
                flight_execution_id=flight_execution_id,
            )

            if previous_occupancy is not None:
                intersection_state = select_intersection_state(
                    connection,
                    route_node_id=incoming_route_node_id,
                    flight_band_id=previous_occupancy["flight_band_id"],
                    assigned_relative_altitude_ft=int(
                        previous_occupancy[
                            "assigned_relative_altitude_ft"
                        ]
                    ),
                )

                if (
                    intersection_state is not None
                    and intersection_state["state"] == "reserved"
                    and str(intersection_state["flight_execution_id"])
                    == str(flight_execution_id)
                    and str(intersection_state["from_route_id"])
                    == str(intersection_from_route["route_id"])
                    and str(intersection_state["to_route_id"])
                    == str(intersection_to_route["route_id"])
                ):
                    previous_intersection_state_id = (
                        intersection_state["intersection_state_id"]
                    )

        if (
            previous_intersection_state_id is not None
            and is_inside_incoming_intersection
        ):
            occupied_intersection_state_id = (
                occupy_intersection_slot(
                    connection,
                    intersection_state_id=(
                        previous_intersection_state_id
                    ),
                    flight_execution_id=flight_execution_id,
                )
            )

            if occupied_intersection_state_id is not None:
                intersection_state = dict(intersection_state)
                intersection_state["state"] = "occupied"

                LOGGER.info(
                    "Managed intersection occupied: "
                    "flight_execution_id=%s "
                    "intersection_state_id=%s "
                    "latitude=%.8f longitude=%.8f "
                    "distance_ft=%.2f radius_ft=%.2f",
                    flight_execution_id,
                    occupied_intersection_state_id,
                    message["latitude"],
                    message["longitude"],
                    distance_between_coordinates_ft(
                        message["latitude"],
                        message["longitude"],
                        incoming_intersection_route[
                            "intersection_latitude"
                        ],
                        incoming_intersection_route[
                            "intersection_longitude"
                        ],
                    ),
                    incoming_intersection_route[
                        "intersection_diameter_ft"
                    ] / 2.0,
                )

        occupied_intersection_state_id = None

        if (
            incoming_route_node_id is not None
            and intersection_from_route is not None
            and intersection_to_route is not None
            and previous_occupancy is not None
        ):
            if (
                intersection_state is not None
                and intersection_state["state"] == "occupied"
                and str(intersection_state["flight_execution_id"])
                == str(flight_execution_id)
                and str(intersection_state["from_route_id"])
                == str(intersection_from_route["route_id"])
                and str(intersection_state["to_route_id"])
                == str(intersection_to_route["route_id"])
            ):
                occupied_intersection_state_id = (
                    intersection_state["intersection_state_id"]
                )

        segment_mission_sequences = route.get(
            "segment_mission_sequences"
        )

        is_beyond_intersection = (
            occupied_intersection_state_id is not None
            and incoming_intersection is not None
            and is_incoming_clearance_candidate
        )

        if is_beyond_intersection:
            lock_intersection_slot(
                connection,
                route_node_id=incoming_route_node_id,
                flight_band_id=previous_occupancy[
                    "flight_band_id"
                ],
                assigned_relative_altitude_ft=int(
                    previous_occupancy[
                        "assigned_relative_altitude_ft"
                    ]
                ),
            )

            cleared_intersection_state_id = (
                clear_intersection_slot(
                    connection,
                    intersection_state_id=(
                        occupied_intersection_state_id
                    ),
                    flight_execution_id=flight_execution_id,
                )
            )

            if cleared_intersection_state_id is not None:
                cleared_intersection = {
                    "route_node_id": incoming_route_node_id,
                    "flight_band_id": previous_occupancy[
                        "flight_band_id"
                    ],
                    "assigned_relative_altitude_ft": int(
                        previous_occupancy[
                            "assigned_relative_altitude_ft"
                        ]
                    ),
                }

                LOGGER.info(
                    "Managed intersection cleared: "
                    "flight_execution_id=%s "
                    "intersection_state_id=%s "
                    "latitude=%.8f longitude=%.8f "
                    "distance_ft=%.2f radius_ft=%.2f",
                    flight_execution_id,
                    cleared_intersection_state_id,
                    message["latitude"],
                    message["longitude"],
                    distance_between_coordinates_ft(
                        message["latitude"],
                        message["longitude"],
                        incoming_intersection_route[
                            "intersection_latitude"
                        ],
                        incoming_intersection_route[
                            "intersection_longitude"
                        ],
                    ),
                    incoming_intersection_route[
                        "intersection_diameter_ft"
                    ] / 2.0,
                )

        current_route_occupancy = select_route_occupancy_state(
            connection,
            route_id=route_id,
            sequence_number=route["sequence_number"],
            flight_execution_id=flight_execution_id,
        )

        is_new_route_entry = (
            current_route_occupancy is not None
            and current_route_occupancy["state"] == "planned"
        )

        previous_route_occupancy = None

        if is_new_route_entry and previous_route_id is not None:
            previous_route_occupancy = (
                select_route_occupancy_state(
                    connection,
                    route_id=previous_route_id,
                    sequence_number=previous_route["sequence_number"],
                    flight_execution_id=flight_execution_id,
                )
            )

        if is_new_route_entry and previous_route_id is not None:
            update_route_occupancy_state(
                connection,
                route_id=previous_route_id,
                sequence_number=previous_route["sequence_number"],
                flight_execution_id=flight_execution_id,
                actual_exit_time=message["observed_at"],
                last_state_change_at=message["observed_at"],
                state="exited",
            )

        if is_new_route_entry or is_final_route_exit:
            update_route_occupancy_state(
                connection,
                route_id=route_id,
                sequence_number=route["sequence_number"],
                flight_execution_id=flight_execution_id,
                actual_entry_time=message["observed_at"],
                actual_exit_time=current_route_exit_time,
                last_latitude=message["latitude"],
                last_longitude=message["longitude"],
                last_altitude_ft=message["relative_altitude_ft"],
                last_state_change_at=message["observed_at"],
                state=current_route_state,
            )

        if (
            is_new_route_entry
            and previous_route_occupancy is not None
            and previous_route_occupancy["state"] == "active"
        ):
            released_route = {
                "route_id": previous_route_id,
                "flight_band_id": previous_route_occupancy[
                    "flight_band_id"
                ],
            }

        elif (
            is_final_route_exit
            and current_route_occupancy is not None
            and current_route_occupancy["state"] == "active"
        ):
            released_route = {
                "route_id": route_id,
                "flight_band_id": current_route_occupancy[
                    "flight_band_id"
                ],
            }


    if cleared_intersection is not None:
        granted_message = grant_next_intersection_hold(
            **cleared_intersection
        )

        if granted_message is not None:
            navproxy_messages.append(granted_message)

    if released_route is not None:
        granted_message = grant_route_capacity_hold(
            **released_route
        )

        if granted_message is not None:
            navproxy_messages.append(granted_message)

    route["_last_processed_segment_sequence"] = int(
        mission_sequence
    )

    return navproxy_messages



if __name__ == "__main__":
    main()

