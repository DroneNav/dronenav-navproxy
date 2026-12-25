"""Coordinate NAVProxy flight execution through declarative dispatch."""

from __future__ import annotations

import logging
import os
import time
import math
import requests

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone, timedelta
from enum import Enum, auto
from typing import Any, TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if TYPE_CHECKING:
    from .peripheral.manager import PeripheralManager

from . import constants
from .telemetry.telemetry_publisher import TelemetryPublisher
from .simulator import FlightSimulator, TelemetryReading
from .tooling.upload_mission import (
    DEFAULT_CONNECTION,
    connect_vehicle,
)
from .settings import (
    DEFAULT_FLIGHT_SECONDS,
    DEFAULT_PREFLIGHT_SECONDS,
    FLIGHT_PLAN_STATUS_COMPLETED,
    FLIGHT_PLAN_STATUS_ACTIVE,
    FLIGHT_PLAN_STATUS_SUBMITTED,
    FLIGHT_PLAN_STATUS_HOLDING,
    FLIGHT_PLAN_STATUS_EXPIRED,
)
from .turns.aircraft_performance import (
    validate_turn_aircraft_performance,
)
from app.services.aircraft_service import (
    get_aircraft_by_id,
)
from .flight_log_service import (
    FlightProcessContext,
    get_requested_departure_datetime,
    append_flight_log,
)
from .rse.droneport_landing_assignment import (
    DronePortLandingAssignmentError,
    assign_droneport_landing_space,
)
from .rse.route_reservation import (
    RouteSlotReservationError,
    reserve_route_slot,
    release_route_slot,
)
from .tooling.fer_compiler import (
    FlightExecutionCompileError,
    load_flight_execution,
    resolve_mission_altitude_band,
    compile_flight_execution,
    build_verified_route_mission_ranges,
    load_next_flight_execution,
    load_flight_bands,
    resolve_required_route_elevations,
)
from .mission_stage.controller import MissionStageController
from .tooling.mavlink_parameters import read_parameter
from .fc_adapters.ardupilot import (
    expected_frame_class,
    verify_obstacle_avoidance_configuration,
    normalize_ardupilot_mission_sequence,
    resume_mission,
)
from .geofence_service import (
    initialize_geofence,
    program_scheduled_geofence,
)
from .scheduled_mission_validator import (
    validate_programmed_scheduled_mission,
)
from .tooling.program_scheduled_mission import (
    program_scheduled_mission,
)
from .fc_adapters.ardupilot_failsafe_recovery import (
    program_failsafe_recovery_map,
)
from app.models.flight_execution_model import (
    update_flight_execution_route_mission_ranges,
    complete_scheduled_flight_execution,
    dispatch_child_flight_execution,
    update_requested_departure_datetime,
)
from app.services.flight_plan_notification_service import (
    notify_flight_plan_status,
)
from .rse.droneport_launch_reservation import (
    wait_for_droneport_launch_authorization,
)
from .tooling.start_scheduled_flight import (
    start_scheduled_flight,
)
from .mavlink_telemetry import (
    HeartbeatRecoveryExpired,
    MavlinkTelemetrySource,
    request_ground_speed,
    request_flight_mode,
    request_guided_position,
)
from .control_consumer import ControlConsumer
from .actual_path_sampler import ActualPathSampler
from .energy_health import EnergyHealthModel
from .route_timing_model import RouteTimingModel
from app.services.aircraft_calibration_profile_service import (
    get_calibration_profiles,
    patch_calibration_profile,
)
from .crash_detection import (
    AircraftCrashDetected,
    CrashDetector,
)
from .queue_navigation import (
    get_managed_intersection_for_segment,
    get_flight_intersection_state,
    should_hold_for_intersection,
    get_flight_intersection_hold_position,
    calculate_intersection_queue_coordinate,
)
from .failsafe import (
    evaluate_failsafe,
    is_failsafe_mission_sequence,
    get_failsafe_coordinate_for_segment,
    get_failsafe_mission_sequence_for_segment,
)
from .actual_path_service import (
    start_actual_path,
    update_actual_path,
    complete_actual_path,
)
from app.services.route_service import (
    evaluate_route_segment_conformance,
    evaluate_transition_point_containment
    as evaluate_transition_point_containment_service,
    evaluate_route_segment_boundary_crossing
    as evaluate_route_segment_boundary_crossing_service,
)
from .turns.observer import observe_active_turns
from .altitude import (
    interpolate_ground_elevation_ft,
    segment_progress,
)
from .tooling.calibrate_deceleration import (
    get_converged_deceleration,
    get_remaining_calibration_distance_ft,
    has_calibration_distance,
)
from app.config.constants import (
    DEFAULT_API_BASE_URL,
    DEFAULT_API_TIMEOUT_SECONDS,
    LAUNCH_WINDOW_EXPIRES_MINUTES,
    LAUNCH_WINDOW_PREFLIGHT_MINUTES,
    MIN_OPPOSING_LANE_CLEARANCE_FT,
    VIA_RESUME_POLL_SECONDS,
    SCHEDULER_EXPIRATION_GRACE_MINUTES,
)
from .flight_band_resolver import resolve_applicable_flight_band


LOGGER = logging.getLogger(__name__)


NAVPROXY_FC_MODE = os.environ.get(
    "NAVPROXY_FC_MODE",
    "simulator",
).strip().lower()


class DispatchResult(Enum):
    """Control the progression of observation dispatch."""

    CONTINUE_DISPATCH = auto()
    NEXT_OBSERVATION = auto()
    END_FLIGHT = auto()

@dataclass(frozen=True)
class AssertionResult:
    """Result returned by one NAVProxy assertion."""

    command: str
    passed: bool
    message: str

@dataclass(frozen=True)
class PreflightResult:
    """Combined result of all executed preflight assertions."""

    flight_execution_uuid: str
    status: constants.PreflightStatus
    assertion_results: tuple[AssertionResult, ...]


@dataclass(frozen=True)
class PostflightResult:
    """Combined result of all executed post-flight assertions."""

    flight_execution_uuid: str
    status: constants.PostflightStatus
    assertion_results: tuple[AssertionResult, ...]


@dataclass(frozen=True)
class FlightExecutionResult:
    """Result of one NAVProxy-controlled Flight Execution."""

    completed: bool

@dataclass
class ExecutionState:
    """Maintain persistent state for one NAVProxy Flight Execution."""

    root_flight_execution_id: str
    flight_execution_id: str
    flight_id: str
    is_final_flight_execution: bool
    telemetry_publisher: TelemetryPublisher

    preflight_seconds: int
    flight_seconds: int
    connection_string: str | None
    peripheral_manager: PeripheralManager | None
    sitl_test_pause_enabled: bool = False
    sitl_turn_pause_enabled: bool = False
    simulator: FlightSimulator | None = None
    flight_execution: dict[str, Any] | None = None
    flight_band_id: str | None = None
    minimum_agl_ft: float | None = None
    maximum_agl_ft: float | None = None
    commanded_cruise_speed_ft_s: float | None = None
    planned_deceleration_ft_s2: float | None = None
    elevation_assertion_result: AssertionResult | None = None
    landing_assignment: dict[str, Any] | None = None
    assigned_relative_altitude_ft: float | None = None
    context: FlightProcessContext | None = None
    requested_departure_datetime: datetime | None = None
    preflight_result: PreflightResult | None = None
    mission_stage_controller: MissionStageController | None = None
    connection: Any = None
    cruise_speed_ft_s: float | None = None
    geofence_programmed: bool = False
    mavlink_telemetry_source: MavlinkTelemetrySource | None = None
    control_consumer: ControlConsumer | None = None
    actual_path_sampler: ActualPathSampler | None = None
    actual_path_started: bool = False
    energy_health_model: EnergyHealthModel | None = None
    route_timing_model: RouteTimingModel | None = None
    last_telemetry: TelemetryReading | None = None
    crash_detector: CrashDetector | None = None
    rms_energy_health: str | None = None

    # Managed intersection state.
    intersection_guided_requested: bool = False
    intersection_guided_target_sent: bool = False
    intersection_guided_requested_at: float | None = None
    intersection_auto_resume_requested: bool = False
    intersection_auto_resume_requested_at: float | None = None
    intersection_grant_received_route_node_id: str | None = None
    intersection_grant_delivery_tag: int | None = None
    intersection_grant_was_occupied: bool = False
    intersection_hold_completed_route_node_id: str | None = None
    last_logged_intersection_state: str | None = None
    last_logged_intersection_route_node_id: str | None = None

    # SITL intersection test pause state.
    test_pause_guided_requested: bool = False
    test_pause_target_sent: bool = False
    test_pause_guided_requested_at: float | None = None
    test_pause_auto_resume_requested: bool = False
    test_pause_auto_resume_requested_at: float | None = None
    test_pause_completed: bool = False

    # SITL turn test pause state.
    turn_pause_guided_requested: bool = False
    turn_pause_target_sent: bool = False
    turn_pause_guided_requested_at: float | None = None
    turn_pause_auto_resume_requested: bool = False
    turn_pause_auto_resume_requested_at: float | None = None
    turn_pause_completed: bool = False

    # To detect transitions between conforming and nonconforming conditions.
    rms_route_conforming: bool | None = None
    rms_lane_conforming: bool | None = None
    rms_altitude_conforming: bool | None = None

    # Lane conformance statistics.
    max_lane_offset_ft: float | None = None
    max_lane_offset_sequence: int | None = None
    max_lane_offset_route_id: str | None = None
    max_lane_offset_route_segment_index: int | None = None

    # Aircraft calibration state.
    calibration_request: dict[str, Any] | None = None
    calibration_active: bool = False
    calibration_segment_entered: bool = False
    calibration_started_at: float | None = None
    calibration_samples: list[tuple[float, float]] = field(
        default_factory=list
    )
    calibration_stable_samples: int = 0
    calibration_cruise_stable_samples: int = 0
    calibration_measurements: list[float] = field(
        default_factory=list
    )
    calibration_attempt_count: int = 0


@dataclass
class ObservationState:
    """Maintain transient state for one telemetry observation."""

    telemetry: TelemetryReading
    segment: dict[str, Any] | None = None
    failsafe_decision: Any = None
    excursion: dict[str, Any] | None = None
    managed_intersection: dict[str, Any] | None = None
    intersection_state: str | None = None
    intersection_hold_required: bool = False
    intersection_hold_position: dict[str, Any] | None = None
    calibration_route_conforming: bool = False
    calibration_lane_conforming: bool = False
    calibration_altitude_conforming: bool = False


def dispatch_observation(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Dispatch eligible handlers for the current observation."""

    for predicate, handler in OBSERVATION_HANDLERS:
        if predicate(state, observation):
            result = handler(state, observation)

            assert isinstance(result, DispatchResult)

            if result != DispatchResult.CONTINUE_DISPATCH:
                return result

    return DispatchResult.CONTINUE_DISPATCH


def dispatch_preflight(
    state: ExecutionState,
) -> bool:
    """Execute applicable preflight activities in sequence."""

    for predicate, handler in PREFLIGHT_HANDLERS:
        if predicate(state):
            result = handler(state)

            assert isinstance(result, bool)

            if not result:
                return False

    return True


def _execute_flight_execution(
    root_flight_execution_id: str,
    flight_execution_id: str,
    flight_id: str,
    is_final_flight_execution: bool,
    telemetry_publisher: TelemetryPublisher,
    preflight_seconds: int = DEFAULT_PREFLIGHT_SECONDS,
    flight_seconds: int = DEFAULT_FLIGHT_SECONDS,
    connection_string: str | None = None,
    peripheral_manager: PeripheralManager | None = None,
) -> FlightExecutionResult:
    """Coordinate one NAVProxy-controlled Flight Execution."""

    state = ExecutionState(
        root_flight_execution_id=root_flight_execution_id,
        flight_execution_id=flight_execution_id,
        flight_id=flight_id,
        is_final_flight_execution=is_final_flight_execution,
        telemetry_publisher=telemetry_publisher,
        preflight_seconds=preflight_seconds,
        flight_seconds=flight_seconds,
        connection_string=connection_string,
        peripheral_manager=peripheral_manager,
    )

    if not dispatch_preflight(state):
        return FlightExecutionResult(completed=False)

    return monitor_flight(state)


def initialize_execution(
    state: ExecutionState,
) -> bool:
    """Initialize Flight Execution configuration and resources."""

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="preflight",
        event_status="started",
        message="NAVProxy has started preflight processing.",
    )

    state.connection_string = (
        state.connection_string or DEFAULT_CONNECTION
    )

    state.sitl_test_pause_enabled = (
        os.environ.get("DRONENAV_SITL_TEST_PAUSE") == "1"
        and state.connection_string == "tcp:127.0.0.1:15762"
    )

    state.sitl_turn_pause_enabled = (
        os.environ.get("DRONENAV_SITL_TURN_PAUSE") == "1"
        and state.connection_string == "tcp:127.0.0.1:15762"
    )

    if NAVPROXY_FC_MODE not in {"simulator", "mavlink"}:
        raise RuntimeError(
            "NAVPROXY_FC_MODE must be 'simulator' or 'mavlink'. "
            f"Received: {NAVPROXY_FC_MODE!r}"
        )

    LOGGER.info(
        "NAVProxy flight-controller mode: %s",
        NAVPROXY_FC_MODE,
    )

    state.simulator = FlightSimulator(
        preflight_seconds=_validate_wait_seconds(
            "preflight_seconds",
            state.preflight_seconds,
        ),
        flight_seconds=_validate_wait_seconds(
            "flight_seconds",
            state.flight_seconds,
        ),
    )

    return True

def prepare_flight_execution(
    state: ExecutionState,
) -> bool:
    """Load Flight Execution and validate aircraft performance."""

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="flight_execution_preparation",
        event_status="started",
        message="Loading Flight Execution and validating aircraft configuration.",
    )

    try:
        state.flight_execution = load_flight_execution(
            flight_execution_id=state.flight_execution_id,
        )

        try:
            state.telemetry_publisher.set_aviator_identity(
                state.flight_execution.get("aviator_id")
            )
        except Exception:
            LOGGER.exception(
                "RMS Aviator identity initialization failed: "
                "execution=%s",
                state.flight_execution_id,
            )

        (
            state.flight_band_id,
            state.minimum_agl_ft,
            state.maximum_agl_ft,
            state.commanded_cruise_speed_ft_s,
        ) = resolve_mission_altitude_band(
            state.flight_execution
        )

        aircraft = get_aircraft_by_id(
            state.flight_execution["aircraft_id"]
        )

        if aircraft is None:
            raise FlightExecutionCompileError(
                "Aircraft record not found."
            )

        try:
            state.planned_deceleration_ft_s2 = (
                validate_turn_aircraft_performance(
                    aircraft,
                    state.commanded_cruise_speed_ft_s,
                )
            )
        except ValueError as exc:
            raise FlightExecutionCompileError(
                str(exc)
            ) from exc

    except FlightExecutionCompileError as error:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="flight_execution_preparation",
            event_status="failed",
            message=str(error),
        )

        release_flight_execution(
            state.flight_execution_id,
        )

        LOGGER.exception(
            "NAVProxy Flight Execution compilation failed: "
            "execution=%s flight=%s",
            state.flight_execution_id,
            state.flight_id,
        )

        return False

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="flight_execution_preparation",
        event_status="completed",
        message="Flight Execution loaded and aircraft performance validated.",
    )

    return True


def verify_route_elevations(
    state: ExecutionState,
) -> bool:
    """Verify that required Route elevations have been resolved."""

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="route_elevation_verification",
        event_status="started",
        message="Verifying Route elevations.",
    )

    state.elevation_assertion_result = (
        assert_route_elevations_resolved(
            state.flight_execution
        )
    )

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="route_elevation_verification",
        event_status=(
            "completed"
            if state.elevation_assertion_result.passed
            else "failed"
        ),
        message=state.elevation_assertion_result.message,
    )

    if not state.elevation_assertion_result.passed:
        context = FlightProcessContext(
            root_flight_execution_id=state.root_flight_execution_id,
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            lifecycle_phase="pre_flight",
            flight_execution=state.flight_execution,
            compiler_ir={
                "assertions": [],
            },
        )

        preflight_result = PreflightResult(
            flight_execution_uuid=state.flight_execution_id,
            status=constants.PreflightStatus.FAILED,
            assertion_results=(
                state.elevation_assertion_result,
            ),
        )

        record_preflight_result(
            context,
            preflight_result,
        )

        release_flight_execution(
            state.flight_execution_id,
        )

        LOGGER.warning(
            "NAVProxy execution stopped during elevation preflight: "
            "execution=%s flight=%s",
            state.flight_execution_id,
            state.flight_id,
        )

        return False

    return True


def assign_landing_space(
    state: ExecutionState,
) -> bool:
    """Assign DronePort landing space for the Flight Execution."""

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="landing_space_assignment",
        event_status="started",
        message="Assigning DronePort landing space.",
    )

    try:
        state.landing_assignment = assign_droneport_landing_space(
            flight_execution_id=state.flight_execution_id,
        )
    except DronePortLandingAssignmentError as error:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="landing_space_assignment",
            event_status="failed",
            message=str(error),
        )

        release_flight_execution(
            state.flight_execution_id,
        )

        LOGGER.exception(
            "NAVProxy landing-space assignment failed: "
            "execution=%s flight=%s",
            state.flight_execution_id,
            state.flight_id,
        )

        return False

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="landing_space_assignment",
        event_status="completed",
        message="DronePort landing space assigned successfully.",
    )

    return True


def reserve_flight_slot(
    state: ExecutionState,
) -> bool:
    """Reserve a Route slot and establish the assigned flight altitude."""

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="route_slot_reservation",
        event_status="started",
        message="Reserving Route slot and assigning flight altitude.",
    )

    try:
        state.assigned_relative_altitude_ft = reserve_route_slot(
            flight_execution_id=state.flight_execution_id,
            route_id=state.flight_execution["route_ids"][0],
            flight_band_id=state.flight_band_id,
        )
    except RouteSlotReservationError as error:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="route_slot_reservation",
            event_status="failed",
            message=str(error),
        )

        release_flight_execution(
            state.flight_execution_id,
        )

        LOGGER.exception(
            "NAVProxy Route slot reservation failed: "
            "execution=%s flight=%s",
            state.flight_execution_id,
            state.flight_id,
        )

        return False

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="route_slot_reservation",
        event_status="completed",
        message="Route slot reserved and flight altitude assigned.",
        details={
            "assigned_relative_altitude_ft": (
                state.assigned_relative_altitude_ft
            ),
        },
    )

    return True


def compile_execution(
    state: ExecutionState,
) -> bool:
    """Compile the Flight Execution and establish its operational context."""

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="flight_execution_compilation",
        event_status="started",
        message="Compiling Flight Execution.",
    )

    try:
        compiler_ir = compile_flight_execution(
            flight_execution=state.flight_execution,
            flight_band_id=state.flight_band_id,
            minimum_agl_ft=state.minimum_agl_ft,
            maximum_agl_ft=state.maximum_agl_ft,
            assigned_relative_altitude_ft=state.assigned_relative_altitude_ft,
            commanded_cruise_speed_ft_s=state.commanded_cruise_speed_ft_s,
            planned_deceleration_ft_s2=state.planned_deceleration_ft_s2,
            landing_assignment=state.landing_assignment,
        )
    except FlightExecutionCompileError as error:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="flight_execution_compilation",
            event_status="failed",
            message=str(error),
        )

        release_flight_execution(
            state.flight_execution_id,
        )

        LOGGER.exception(
            "NAVProxy Flight Execution compilation failed: "
            "execution=%s flight=%s",
            state.flight_execution_id,
            state.flight_id,
        )

        return False

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="flight_execution_compilation",
        event_status="completed",
        message="Flight Execution compiled successfully.",
    )

    state.context = FlightProcessContext(
        root_flight_execution_id=state.root_flight_execution_id,
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        lifecycle_phase="pre_flight",
        flight_execution=state.flight_execution,
        compiler_ir=compiler_ir,
    )

    state.requested_departure_datetime = (
        get_requested_departure_datetime(
            state.context.flight_execution_id,
        )
    )

    LOGGER.info(
        "NAVProxy execution started: execution=%s flight=%s assertions=%d",
        state.context.flight_execution_id,
        state.context.flight_id,
        len(compiler_ir.get("assertions", [])),
    )

    return True


def prepare_preflight(
    state: ExecutionState,
) -> bool:
    """Execute preflight assertions and prepare mission stages."""

    state.preflight_result = execute_preflight(
        state.context,
        state.telemetry_publisher,
    )

    state.mission_stage_controller = MissionStageController(
        state.peripheral_manager,
        telemetry_publisher=state.telemetry_publisher,
    )

    if state.preflight_result.status == constants.PreflightStatus.PASSED:
        try:
            state.mission_stage_controller.prepare(
                state.context.compiler_ir["mission"].get(
                    "mission_stages", []
                ),
                state.flight_execution["aircraft_id"],
            )
        except (RuntimeError, ValueError) as exc:
            state.preflight_result = PreflightResult(
                flight_execution_uuid=state.context.flight_execution_id,
                status=constants.PreflightStatus.FAILED,
                assertion_results=(
                    *state.preflight_result.assertion_results,
                    AssertionResult(
                        command="MISSION_STAGE_PREPARATION",
                        passed=False,
                        message=str(exc),
                    ),
                ),
            )

    state.preflight_result = PreflightResult(
        flight_execution_uuid=(
            state.preflight_result.flight_execution_uuid
        ),
        status=state.preflight_result.status,
        assertion_results=(
            state.elevation_assertion_result,
            *state.preflight_result.assertion_results,
        ),
    )

    if state.preflight_result.status != constants.PreflightStatus.PASSED:
        record_preflight_result(
            state.context,
            state.preflight_result,
        )

        release_flight_execution(
            state.context.flight_execution_id,
        )

        LOGGER.warning(
            "NAVProxy execution stopped during preflight: "
            "execution=%s flight=%s",
            state.context.flight_execution_id,
            state.context.flight_id,
        )

        return False

    if NAVPROXY_FC_MODE == "simulator":
        record_preflight_result(
            state.context,
            state.preflight_result,
        )

        state.simulator.wait_for_preflight_delay()

    return True


def connect_flight_controller(
    state: ExecutionState,
) -> bool:
    """Establish the connection to the aircraft flight controller."""

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="flight_controller_connection",
        event_status="started",
        message="Connecting to aircraft flight controller.",
    )

    try:
        state.connection = connect_vehicle(
            state.connection_string,
            10.0,
        )
    except Exception as error:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="flight_controller_connection",
            event_status="failed",
            message=str(error),
        )
        raise

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="flight_controller_connection",
        event_status="completed",
        message="Connected to aircraft flight controller.",
    )

    return True


def verify_aircraft_configuration(
    state: ExecutionState,
) -> bool:
    """Verify aircraft configuration and record preflight results."""

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="aircraft_configuration_verification",
        event_status="started",
        message="Verifying aircraft configuration.",
    )

    try:
        expected_class = expected_frame_class(
            state.context.flight_execution["aircraft_type"]
        )

        actual_class = int(
            read_parameter(state.connection, "FRAME_CLASS")
        )

        aircraft_type_assertion = AssertionResult(
            command=constants.NAV_ASSERT_AIRCRAFT_TYPE,
            passed=(actual_class == expected_class),
            message=(
                f"Aircraft configuration: expected FRAME_CLASS "
                f"{expected_class}, received {actual_class}."
            ),
        )

    except (KeyError, ValueError, RuntimeError) as error:
        aircraft_type_assertion = AssertionResult(
            command=constants.NAV_ASSERT_AIRCRAFT_TYPE,
            passed=False,
            message=(
                f"Aircraft configuration verification failed: {error}"
            ),
        )

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="aircraft_configuration_verification",
        event_status=(
            "completed"
            if aircraft_type_assertion.passed
            else "failed"
        ),
        message=aircraft_type_assertion.message,
    )

    fc_assertion_results = [
        aircraft_type_assertion,
    ]

    if state.context.compiler_ir["mission"]["geofence_commands"]:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="obstacle_avoidance_verification",
            event_status="started",
            message="Verifying obstacle avoidance configuration.",
        )

        try:
            verify_obstacle_avoidance_configuration(
                state.connection,
            )

            obstacle_avoidance_assertion = AssertionResult(
                command=constants.NAV_ASSERT_OBSTACLE_AVOIDANCE,
                passed=True,
                message=(
                    "Obstacle avoidance configuration verified."
                ),
            )

        except (ValueError, RuntimeError) as error:
            obstacle_avoidance_assertion = AssertionResult(
                command=constants.NAV_ASSERT_OBSTACLE_AVOIDANCE,
                passed=False,
                message=(
                    "Obstacle avoidance verification failed: "
                    f"{error}"
                ),
            )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="obstacle_avoidance_verification",
            event_status=(
                "completed"
                if obstacle_avoidance_assertion.passed
                else "failed"
            ),
            message=obstacle_avoidance_assertion.message,
        )

        fc_assertion_results.append(
            obstacle_avoidance_assertion,
        )

    state.preflight_result = PreflightResult(
        flight_execution_uuid=(
            state.preflight_result.flight_execution_uuid
        ),
        status=(
            constants.PreflightStatus.PASSED
            if all(
                assertion.passed
                for assertion in fc_assertion_results
            )
            else constants.PreflightStatus.FAILED
        ),
        assertion_results=(
            *state.preflight_result.assertion_results,
            *fc_assertion_results,
        ),
    )

    record_preflight_result(
        state.context,
        state.preflight_result,
    )

    if state.preflight_result.status != constants.PreflightStatus.PASSED:
        state.connection.close()

        release_flight_execution(
            state.context.flight_execution_id,
        )

        return False

    return True


def program_flight_controller(
    state: ExecutionState,
) -> bool:
    """Program and verify the aircraft flight controller."""

    state.cruise_speed_ft_s = float(
        state.commanded_cruise_speed_ft_s
    )

    try:
        programming_activity = "geofence_programming"

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="geofence_programming",
            event_status="started",
            message="Preparing aircraft geofence.",
        )

        initialize_geofence(state.connection)

        state.geofence_programmed = program_scheduled_geofence(
            connection=state.connection,
            compiler_ir=state.context.compiler_ir,
        )

        LOGGER.info(
            "Scheduled geofence preparation: "
            "execution=%s programmed=%s",
            state.context.flight_execution_id,
            state.geofence_programmed,
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="geofence_programming",
            event_status=(
                "completed" if state.geofence_programmed else "skipped"
            ),
            message=(
                "Aircraft geofence programmed successfully."
                if state.geofence_programmed
                else "No scheduled geofence programmed."
            ),
        )

        programming_activity = "mission_upload"

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="mission_upload",
            event_status="started",
            message="Uploading mission to aircraft.",
        )

        program_scheduled_mission(
            connection=state.connection,
            compiler_ir=state.context.compiler_ir,
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="mission_upload",
            event_status="completed",
            message="Mission uploaded successfully.",
        )

        programming_activity = "mission_verification"

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="mission_verification",
            event_status="started",
            message="Verifying uploaded aircraft mission.",
        )

        verified_mission = validate_programmed_scheduled_mission(
            connection=state.connection,
            compiler_ir=state.context.compiler_ir,
        )

        verified_route_ranges = build_verified_route_mission_ranges(
            compiler_ir=state.context.compiler_ir,
            verified_mission=verified_mission,
        )

        update_flight_execution_route_mission_ranges(
            flight_execution_id=(
                state.context.compiler_ir["flight_execution_id"]
            ),
            route_ranges=verified_route_ranges,
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="mission_verification",
            event_status="completed",
            message="Aircraft mission verified successfully.",
        )

        programming_activity = "failsafe_recovery_map_programming"

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="failsafe_recovery_map_programming",
            event_status="started",
            message="Programming aircraft failsafe recovery map.",
        )

        program_failsafe_recovery_map(
            connection=state.connection,
            compiler_ir=state.context.compiler_ir,
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="failsafe_recovery_map_programming",
            event_status="completed",
            message="Aircraft failsafe recovery map programming completed.",
        )

    except Exception as error:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type=programming_activity,
            event_status="failed",
            message=str(error),
        )

        LOGGER.exception(
            "Flight controller programming failed: execution=%s",
            state.context.flight_execution_id,
        )

        try:
            append_flight_log(
                context=state.context,
                lifecycle_phase="pre_flight",
                event_type="flight_controller_programming_failed",
                event_status="failed",
                message="Flight controller programming failed.",
                details={
                    "failure_message": str(error),
                },
            )
        except Exception:
            LOGGER.exception(
                "Failed to record programming failure"
            )

        try:
            state.connection.close()
        except Exception:
            LOGGER.exception(
                "Failed to close MAVLink connection"
            )

        release_flight_execution(
            state.context.flight_execution_id,
        )

        return False

    return True


def authorize_and_launch(
    state: ExecutionState,
) -> bool:
    """Obtain launch authorization and initiate the scheduled flight."""

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="launch_authorization",
        event_status="waiting",
        message="Waiting for DronePort launch authorization.",
    )

    try:
        wait_for_droneport_launch_authorization(
            flight_execution_id=state.context.flight_execution_id,
        )
    except Exception as error:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="launch_authorization",
            event_status="failed",
            message=str(error),
        )
        raise

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="launch_authorization",
        event_status="completed",
        message="DronePort launch authorization received.",
    )

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="aircraft_launch",
        event_status="started",
        message="Initiating scheduled flight.",
    )

    try:
        start_scheduled_flight(
            connection=state.connection,
            commanded_cruise_speed_ft_s=state.commanded_cruise_speed_ft_s,
        )
    except Exception as error:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="aircraft_launch",
            event_status="failed",
            message=str(error),
        )
        raise

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="aircraft_launch",
        event_status="completed",
        message="Scheduled flight initiation completed.",
    )

    def report_connection_status(
        status: str,
        message: str,
    ) -> None:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type="heartbeat_recovery",
            event_status=status,
            message=message,
        )

    state.mavlink_telemetry_source = MavlinkTelemetrySource(
        state.connection,
        state.connection_string,
        connection_status_callback=report_connection_status,
    )

    return True


def initialize_flight_monitoring(
    state: ExecutionState,
) -> bool:
    """Initialize resources and transition to in-flight processing."""

    state.control_consumer = ControlConsumer(
        str(state.context.flight_execution_id)
    )

    try:
        _start_flight(state.context)
    except BaseException as error:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="pre_flight",
            event_type="preflight",
            event_status="failed",
            message=f"Flight startup failed: {error}",
        )

        try:
            state.control_consumer.close()
        except Exception:
            LOGGER.exception(
                "Failed to close control consumer during startup"
            )

        if state.connection is not None:
            try:
                state.connection.close()
            except Exception:
                LOGGER.exception(
                    "Failed to close MAVLink connection during startup"
                )

        raise

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="pre_flight",
        event_type="preflight",
        event_status="completed",
        message="NAVProxy preflight processing completed.",
    )

    state.context = replace(
        state.context,
        lifecycle_phase="in_flight",
    )

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="in_flight",
        event_type="takeoff",
        event_status="completed",
        message="Aircraft departure recorded. Flight is underway.",
    )

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="in_flight",
        event_type="flight_monitoring",
        event_status="started",
        message="NAVProxy has entered in-flight processing.",
    )

    state.actual_path_sampler = ActualPathSampler(
        tolerance_ft=5.0,
    )

    state.energy_health_model = EnergyHealthModel()

    state.route_timing_model = RouteTimingModel(
        state.context.compiler_ir,
        state.commanded_cruise_speed_ft_s,
    )

    return True


def initialize_calibration(
    state: ExecutionState,
) -> bool:
    """Initialize aircraft deceleration calibration."""

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="in_flight",
        event_type="calibration_initialization",
        event_status="started",
        message="Initializing aircraft deceleration calibration.",
    )

    calibration_segment = get_route_conformance_segment(
        state.context.compiler_ir,
        1,
    )

    if calibration_segment is None:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type="calibration_initialization",
            event_status="failed",
            message="Calibration flight requires three Route segments.",
        )

        raise FlightExecutionCompileError(
            "Calibration flight requires three Route segments."
        )

    calibration_profiles, calibration_error = get_calibration_profiles(
        state.context.flight_execution["aircraft_id"],
        state.commanded_cruise_speed_ft_s,
    )

    if calibration_error:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type="calibration_initialization",
            event_status="failed",
            message=str(calibration_error),
        )

        raise FlightExecutionCompileError(calibration_error)

    if not calibration_profiles:
        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type="calibration_initialization",
            event_status="failed",
            message="Aircraft calibration profile not found.",
        )

        raise FlightExecutionCompileError(
            "Aircraft calibration profile not found."
        )

    state.calibration_request = {
        "route_id": calibration_segment["route_id"],
        "route_segment_index": calibration_segment["route_segment_index"],
        "target_speed_ft_s": state.commanded_cruise_speed_ft_s * 0.5,
        "profile_id": calibration_profiles[0]["profile_id"],
    }

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="in_flight",
        event_type="calibration_initialization",
        event_status="completed",
        message="Aircraft deceleration calibration initialized.",
        details=state.calibration_request,
    )

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="in_flight",
        event_type="calibration",
        event_status="waiting",
        message="Waiting for suitable flight conditions to begin calibration.",
        details={
            "profile_id": str(
                state.calibration_request["profile_id"]
            ),
            "route_id": str(
                state.calibration_request["route_id"]
            ),
            "route_segment_index": (
                state.calibration_request["route_segment_index"]
            ),
            "target_speed_ft_s": (
                state.calibration_request["target_speed_ft_s"]
            ),
        },
    )

    LOGGER.info(
        "FER calibration initialized: "
        "route_id=%s segment=%s cruise_speed_ft_s=%.2f "
        "target_speed_ft_s=%.2f profile_id=%s",
        state.calibration_request["route_id"],
        state.calibration_request["route_segment_index"],
        state.commanded_cruise_speed_ft_s,
        state.calibration_request["target_speed_ft_s"],
        state.calibration_request["profile_id"],
    )

    return True


def always_preflight(
    state: ExecutionState,
) -> bool:
    """Identify an unconditional preflight activity."""
    return True


def is_mavlink(
    state: ExecutionState,
) -> bool:
    """Determine whether MAVLink processing is enabled."""
    return NAVPROXY_FC_MODE == "mavlink"


def is_calibration_flight(
    state: ExecutionState,
) -> bool:
    """Determine whether aircraft calibration is required."""
    return bool(
        state.context.flight_execution["flight_calibration"]
    )


PREFLIGHT_HANDLERS = (
    (always_preflight, initialize_execution),
    (always_preflight, prepare_flight_execution),
    (always_preflight, verify_route_elevations),
    (always_preflight, assign_landing_space),
    (always_preflight, reserve_flight_slot),
    (always_preflight, compile_execution),
    (always_preflight, prepare_preflight),
    (is_mavlink, connect_flight_controller),
    (is_mavlink, verify_aircraft_configuration),
    (is_mavlink, program_flight_controller),
    (is_mavlink, authorize_and_launch),
    (always_preflight, initialize_flight_monitoring),
    (is_calibration_flight, initialize_calibration),
)


def initialize_telemetry_iterator(
    state: ExecutionState,
):
    """Establish the telemetry source for the Flight Execution."""

    if NAVPROXY_FC_MODE == "mavlink":
        return state.mavlink_telemetry_source.iter_telemetry()

    return state.simulator.run_flight(
        state.context.compiler_ir
    )


def monitor_flight(
    state: ExecutionState,
) -> FlightExecutionResult:
    """Coordinate in-flight observation processing and termination."""

    try:
        telemetry_iterable = initialize_telemetry_iterator(
            state
        )

        state.crash_detector = CrashDetector()

        for telemetry in telemetry_iterable:
            observation = ObservationState(
                telemetry=telemetry,
            )

            result = dispatch_observation(
                state,
                observation,
            )

            if result == DispatchResult.END_FLIGHT:
                break

        report_maximum_lane_offset(state)

    except (HeartbeatRecoveryExpired, AircraftCrashDetected) as exc:
        return process_abnormal_termination(
            state,
            exc,
        )

    finally:
        release_execution_resources(state)

    finalize_actual_path(state)

    return process_postflight(state)


def receive_observation(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Record the current telemetry observation and maintain crash detection state."""

    state.last_telemetry = observation.telemetry

    if (
        state.context.active_operational_element != "route"
        or not observation.telemetry.heartbeat_active
    ):
        state.crash_detector.reset()

    return DispatchResult.CONTINUE_DISPATCH


def has_pending_intersection_grant(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    """Determine whether an intersection grant requires reconciliation."""

    return (
        state.intersection_grant_delivery_tag is not None
        and state.intersection_grant_received_route_node_id is not None
    )


def reconcile_intersection_grant(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Reconcile the outstanding managed intersection grant."""

    pending_intersection_state = (
        get_flight_intersection_state(
            route_node_id=(
                state.intersection_grant_received_route_node_id
            ),
            flight_band_id=state.context.compiler_ir[
                "flight_band_id"
            ],
            assigned_relative_altitude_ft=state.context.compiler_ir[
                "assigned_relative_altitude_ft"
            ],
            flight_execution_id=state.context.flight_execution_id,
        )
    )

    if pending_intersection_state == "occupied":
        state.intersection_grant_was_occupied = True

    elif (
        pending_intersection_state is None
        and state.intersection_grant_was_occupied
    ):
        state.control_consumer.acknowledge(
            state.intersection_grant_delivery_tag
        )

        state.intersection_grant_delivery_tag = None
        state.intersection_grant_received_route_node_id = None
        state.intersection_grant_was_occupied = False

    return DispatchResult.CONTINUE_DISPATCH


def process_control_messages(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Receive and process pending Flight Execution control messages."""

    control_messages = state.control_consumer.receive()

    for control_message in control_messages:
        message = control_message["message"]

        if (
            message.get("message_type") == "intersection.granted"
            and state.intersection_grant_delivery_tag is None
        ):
            state.intersection_grant_received_route_node_id = (
                message["payload"]["route_node_id"]
            )
            state.intersection_grant_delivery_tag = (
                control_message["delivery_tag"]
            )
            state.intersection_grant_was_occupied = False

            managed_type = "intersection"

            for managed_feature in state.context.compiler_ir["mission"].get(
                "managed_intersections", []
            ):
                if str(managed_feature["route_node_id"]) == str(
                    state.intersection_grant_received_route_node_id
                ):
                    managed_type = managed_feature.get(
                        "type", "intersection"
                    )
                    break

            state.telemetry_publisher.publish_runtime(
                flight_execution_id=state.flight_execution_id,
                flight_id=state.flight_id,
                navproxy_stage="in_flight",
                event_type=f"{managed_type}_grant",
                event_status="passed",
                message=f"Managed {managed_type} authorization received.",
                details={
                    "route_node_id": str(
                        state.intersection_grant_received_route_node_id
                    ),
                },
            )

        elif message.get("message_type") == "intersection.granted":
            if (
                message["payload"]["route_node_id"]
                == state.intersection_grant_received_route_node_id
            ):
                state.control_consumer.acknowledge(
                    control_message["delivery_tag"]
                )
            else:
                raise RuntimeError(
                    "Received a conflicting intersection grant "
                    "while a previous grant is pending."
                )

        elif message.get("message_type") == "calibration.request":
            if state.calibration_request is not None:
                raise RuntimeError(
                    "A calibration request is already pending."
                )

            pending_calibration_request = message["payload"]

            state.calibration_segment_entered = False

            calibration_segment = find_requested_calibration_segment(
                state.context.compiler_ir,
                pending_calibration_request,
            )

            if calibration_segment is None:
                raise ValueError(
                    "Requested calibration segment is not "
                    "part of this Flight Execution."
                )

            target_speed_ft_s = pending_calibration_request.get(
                "target_speed_ft_s"
            )

            if (
                isinstance(target_speed_ft_s, bool)
                or not isinstance(target_speed_ft_s, (int, float))
                or not math.isfinite(target_speed_ft_s)
                or target_speed_ft_s <= 0
                or target_speed_ft_s >= state.commanded_cruise_speed_ft_s
            ):
                raise ValueError(
                    "Calibration target speed must be positive "
                    "and below the governed cruise speed."
                )

            calibration_profiles, calibration_error = get_calibration_profiles(
                state.flight_execution["aircraft_id"],
                state.commanded_cruise_speed_ft_s,
            )

            if calibration_error:
                raise ValueError(calibration_error)

            calibration_profile = (
                calibration_profiles[0]
                if calibration_profiles
                else None
            )

            if calibration_profile is None:
                raise ValueError(
                    "No calibration profile exists for this "
                    "Aircraft at the governed cruise speed."
                )

            pending_calibration_request["profile_id"] = (
                calibration_profile["profile_id"]
            )

            state.calibration_request = pending_calibration_request

            state.telemetry_publisher.publish_runtime(
                flight_execution_id=state.flight_execution_id,
                flight_id=state.flight_id,
                navproxy_stage="in_flight",
                event_type="calibration",
                event_status="waiting",
                message=(
                    "Calibration request accepted. "
                    "Waiting for suitable flight conditions."
                ),
                details={
                    "profile_id": str(
                        state.calibration_request["profile_id"]
                    ),
                    "route_id": str(
                        state.calibration_request["route_id"]
                    ),
                    "route_segment_index": (
                        state.calibration_request["route_segment_index"]
                    ),
                    "target_speed_ft_s": (
                        state.calibration_request["target_speed_ft_s"]
                    ),
                },
            )

            LOGGER.info(
                "Calibration request received: "
                "route_id=%s segment=%s target_speed_ft_s=%s",
                state.calibration_request.get("route_id"),
                state.calibration_request.get("route_segment_index"),
                state.calibration_request.get("target_speed_ft_s"),
            )

            state.control_consumer.acknowledge(
                control_message["delivery_tag"]
            )

    return DispatchResult.CONTINUE_DISPATCH


def can_process_reconnection(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    """Determine whether MAVLink reconnection processing is applicable."""

    return (
        NAVPROXY_FC_MODE == "mavlink"
        and observation.telemetry.mission_sequence is not None
        and not state.intersection_guided_requested
        and not state.intersection_auto_resume_requested
    )


def process_reconnection(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Resynchronize the active Route segment following MAVLink reconnection."""

    if state.mavlink_telemetry_source.consume_reconnect_flag():
        state.crash_detector.reset()

        route_segment_index = get_route_segment_index_for_mission_sequence(
            state.context.compiler_ir,
            observation.telemetry.mission_sequence,
        )

        if (
            route_segment_index is not None
            and not state.intersection_guided_requested
            and not state.intersection_auto_resume_requested
        ):
            state.context = replace(
                state.context,
                active_route_segment_index=route_segment_index,
            )

            LOGGER.debug(
                "Resynchronized Route segment after MAVLink reconnect: "
                "sequence=%s segment_index=%s",
                observation.telemetry.mission_sequence,
                route_segment_index,
            )

            state.telemetry_publisher.publish_runtime(
                flight_execution_id=state.flight_execution_id,
                flight_id=state.flight_id,
                navproxy_stage="in_flight",
                event_type="route_resynchronization",
                event_status="completed",
                message="Active Route segment resynchronized following reconnection.",
                details={
                    "mission_sequence": observation.telemetry.mission_sequence,
                    "route_segment_index": route_segment_index,
                },
            )

    return DispatchResult.CONTINUE_DISPATCH


def evaluate_flight_safety(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Evaluate energy health, failsafe conditions and recovery status."""

    observation.segment = get_route_conformance_segment(
        state.context.compiler_ir,
        state.context.active_route_segment_index,
    )

    if (
        observation.segment is not None
        and observation.telemetry.battery_percent is not None
    ):
        seconds_to_destination = (
            state.route_timing_model.get_seconds_to_destination(
                state.context.active_route_segment_index,
            )
        )

        seconds_to_failsafe = (
            state.route_timing_model.get_seconds_to_failsafe(
                state.context.active_route_segment_index,
            )
        )

        energy_estimate = state.energy_health_model.update(
            observed_at=observation.telemetry.observed_at,
            battery_percent=observation.telemetry.battery_percent,
            seconds_to_destination=seconds_to_destination,
            seconds_to_failsafe=seconds_to_failsafe,
        )

        observation.telemetry = replace(
            observation.telemetry,
            energy_health=energy_estimate.health,
        )

        if (
            energy_estimate.health is not None
            and energy_estimate.health != state.rms_energy_health
        ):
            energy_messages = {
                "healthy": (
                    "passed",
                    "Estimated energy reserves are sufficient "
                    "to reach the destination.",
                ),
                "degraded": (
                    "warning",
                    "Estimated energy reserves are insufficient "
                    "to reach the destination with the required reserve.",
                ),
                "critical": (
                    "warning",
                    "Estimated energy reserves are insufficient "
                    "to reach the failsafe location with the required reserve.",
                ),
            }

            event_status, message = energy_messages[energy_estimate.health]

            state.telemetry_publisher.publish_runtime(
                flight_execution_id=state.flight_execution_id,
                flight_id=state.flight_id,
                navproxy_stage="in_flight",
                event_type="energy_health",
                event_status=event_status,
                message=message,
                details={
                    "energy_health": energy_estimate.health,
                    "previous_energy_health": state.rms_energy_health,
                    "battery_percent": energy_estimate.battery_percent,
                    "estimated_destination_percent": (
                        energy_estimate.estimated_destination_percent
                    ),
                    "estimated_failsafe_percent": (
                        energy_estimate.estimated_failsafe_percent
                    ),
                    "reserve_percent": energy_estimate.reserve_percent,
                },
            )

            state.rms_energy_health = energy_estimate.health

    observation.failsafe_decision = evaluate_failsafe(
        observation.telemetry
    )

    if (
        observation.failsafe_decision.action == "continue"
        and state.context.active_failsafe_action is not None
    ):
        state.context = replace(
            state.context,
            active_failsafe_action=None,
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type="failsafe_clearance",
            event_status="completed",
            message="Active failsafe condition cleared.",
        )

    if (
        NAVPROXY_FC_MODE == "mavlink"
        and observation.telemetry.mission_sequence is not None
    ):
        normalized_sequence = (
            normalize_ardupilot_mission_sequence(
                observation.telemetry.mission_sequence
            )
        )

        if (
            state.context.active_operational_element
            != "failsafe_recovery"
            and is_failsafe_mission_sequence(
                state.context.compiler_ir,
                normalized_sequence,
            )
        ):
            state.context = replace(
                state.context,
                active_operational_element="failsafe_recovery",
            )

            LOGGER.warning(
                "Failsafe recovery mission branch active: "
                "sequence=%s",
                observation.telemetry.mission_sequence,
            )

            state.telemetry_publisher.publish_runtime(
                flight_execution_id=state.flight_execution_id,
                flight_id=state.flight_id,
                navproxy_stage="in_flight",
                event_type="failsafe_recovery",
                event_status="warning",
                message="Flight controller entered the failsafe recovery landing branch.",
                details={
                    "fc_mission_sequence": observation.telemetry.mission_sequence,
                    "dronenav_mission_sequence": normalized_sequence,
                },
            )

            append_flight_log(
                context=state.context,
                lifecycle_phase="in_flight",
                event_type="Failsafe Recovery Active",
                event_status="Warning",
                message=(
                    "Flight controller entered the preloaded "
                    "failsafe recovery LAND branch."
                ),
                details={
                    "fc_mission_sequence": (
                        observation.telemetry.mission_sequence
                    ),
                    "dronenav_mission_sequence": (
                        normalized_sequence
                    ),
                },
            )

    return DispatchResult.CONTINUE_DISPATCH


def record_actual_path(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Sample and record the aircraft's actual flight path."""

    sampled_coordinates = state.actual_path_sampler.add(
        observation.telemetry,
    )

    if len(sampled_coordinates) == 2:
        start_actual_path(
            flight_execution_id=state.context.flight_execution_id,
            flight_id=state.context.flight_id,
            coordinates=sampled_coordinates,
        )
        state.actual_path_started = True

    elif sampled_coordinates and state.actual_path_started:
        update_actual_path(
            flight_execution_id=state.context.flight_execution_id,
            flight_id=state.context.flight_id,
            coordinates=sampled_coordinates,
        )

    return DispatchResult.CONTINUE_DISPATCH


def is_reconnection_pending(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    """Determine whether MAVLink reconnection remains pending."""

    return (
        NAVPROXY_FC_MODE == "mavlink"
        and state.mavlink_telemetry_source.reconnect_pending()
    )


def evaluate_reconnection_pending(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Suspend further observation processing during reconnection."""

    return DispatchResult.NEXT_OBSERVATION


def process_network_excursion(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Manage transitions between Route authority and off-network airspace."""

    observation.excursion = state.context.compiler_ir["mission"].get(
        "drop_address_excursion"
    )

    excursion = observation.excursion
    telemetry = observation.telemetry

    if (
        excursion is not None
        and NAVPROXY_FC_MODE == "mavlink"
        and telemetry.mission_sequence is not None
        and state.context.active_operational_element == "route"
    ):
        normalized_sequence = normalize_ardupilot_mission_sequence(
            telemetry.mission_sequence
        )

        if (
            excursion["exit_sequence"]
            < normalized_sequence
            < excursion["reentry_sequence"]
        ):
            state.context = replace(
                state.context,
                active_operational_element="off_network",
            )

            LOGGER.info(
                "Transitioned from Route authority to off_network: "
                "sequence=%s",
                telemetry.mission_sequence,
            )

            state.telemetry_publisher.publish_runtime(
                flight_execution_id=state.flight_execution_id,
                flight_id=state.flight_id,
                navproxy_stage="in_flight",
                event_type="network_departure",
                event_status="completed",
                message="Aircraft exited Route authority and entered off-network airspace.",
                details={
                    "fc_mission_sequence": telemetry.mission_sequence,
                    "route_segment_index": state.context.active_route_segment_index,
                },
            )

    if (
        excursion is not None
        and NAVPROXY_FC_MODE == "mavlink"
        and telemetry.mission_sequence is not None
        and state.context.active_operational_element == "off_network"
    ):
        normalized_sequence = normalize_ardupilot_mission_sequence(
            telemetry.mission_sequence
        )

        if normalized_sequence >= excursion["reentry_sequence"]:
            transition = excursion["terminal_transition"]

            result, error = (
                evaluate_transition_point_containment_service(
                    {
                        "latitude": telemetry.latitude,
                        "longitude": telemetry.longitude,
                        "center_latitude": transition["coordinate"][1],
                        "center_longitude": transition["coordinate"][0],
                        "diameter_ft": transition["diameter_ft"],
                    }
                )
            )

            if error:
                raise RuntimeError(
                    f"Could not evaluate network reentry: {error}"
                )

            if result["inside"]:
                state.context = replace(
                    state.context,
                    active_operational_element="route",
                    active_route_segment_index=excursion[
                        "return_segment_index"
                    ],
                )

                from app.services.flight_execution_service import advance_flight_execution_route_segment

                advance_flight_execution_route_segment(
                    state.context.flight_execution_id,
                    state.context.active_route_segment_index,
                )

                LOGGER.info(
                    "Transitioned from off_network to Route authority: "
                    "sequence=%s return_segment_index=%s "
                    "total_segments=%s",
                    telemetry.mission_sequence,
                    state.context.active_route_segment_index,
                    len(
                        state.context.compiler_ir["mission"][
                            "route_conformance_segments"
                        ]
                    ),
                )

                state.telemetry_publisher.publish_runtime(
                    flight_execution_id=state.flight_execution_id,
                    flight_id=state.flight_id,
                    navproxy_stage="in_flight",
                    event_type="network_reentry",
                    event_status="completed",
                    message="Aircraft returned to Route authority.",
                    details={
                        "fc_mission_sequence": telemetry.mission_sequence,
                        "route_segment_index": state.context.active_route_segment_index,
                    },
                )

    return DispatchResult.CONTINUE_DISPATCH


def is_mavlink_observation(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    return NAVPROXY_FC_MODE == "mavlink"


def process_mission_stage(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Process mission stages or interrupt them during safety intervention."""

    telemetry = observation.telemetry

    def resume_stage_mission(sequence):
        return resume_mission(
            state.mavlink_telemetry_source.connection,
            sequence,
        )

    if (
        observation.failsafe_decision.action == "continue"
        and state.context.active_failsafe_action is None
        and state.context.active_operational_element
        != "failsafe_recovery"
    ):
        state.mission_stage_controller.process(
            telemetry,
            normalize_ardupilot_mission_sequence(
                telemetry.mission_sequence
            ) if telemetry.mission_sequence is not None
            else None,
            resume_stage_mission,
            state.context,
        )
    else:
        state.mission_stage_controller.interrupt(
            "Flight safety intervention.",
            context=state.context,
        )

    return DispatchResult.CONTINUE_DISPATCH


def publish_telemetry(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Publish the current flight telemetry observation."""

    state.telemetry_publisher.publish(
        flight_execution_id=state.context.flight_execution_id,
        flight_id=state.context.flight_id,
        telemetry=observation.telemetry,
        active_operational_element=state.context.active_operational_element,
        active_route_segment_index=state.context.active_route_segment_index,
    )

    return DispatchResult.CONTINUE_DISPATCH


def is_landing_detected(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    """Determine whether the aircraft has landed."""

    return (
        state.context.active_operational_element
        in {"arrival_transition", "failsafe_recovery"}
        and not observation.telemetry.armed
    )


def process_landing(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Record the final aircraft position and end flight monitoring."""

    telemetry = observation.telemetry

    state.context = replace(
        state.context,
        final_position=(
            telemetry.latitude,
            telemetry.longitude,
        ),
    )

    LOGGER.info(
        "Landing detected from FC disarm: "
        "lat=%s lon=%s sequence=%s",
        telemetry.latitude,
        telemetry.longitude,
        telemetry.mission_sequence,
    )

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="in_flight",
        event_type="landing",
        event_status="completed",
        message=(
            "Aircraft landing detected following failsafe recovery."
            if state.context.active_operational_element == "failsafe_recovery"
            else "Aircraft landing detected."
        ),
        details={
            "latitude": telemetry.latitude,
            "longitude": telemetry.longitude,
            "fc_mission_sequence": telemetry.mission_sequence,
            "operational_element": state.context.active_operational_element,
        },
    )

    return DispatchResult.END_FLIGHT


def is_departure_transition(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    return (
        state.context.active_operational_element
        == "departure_transition"
    )


def process_departure_transition(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Manage the transition from departure to Route authority."""

    transition = state.context.compiler_ir["mission"][
        "departure_transition"
    ]

    inside_transition = evaluate_transition_point_containment(
        observation.telemetry,
        transition,
    )

    if inside_transition:
        return DispatchResult.NEXT_OBSERVATION

    state.context = replace(
        state.context,
        active_operational_element="route",
    )

    if NAVPROXY_FC_MODE == "mavlink":
        request_ground_speed(
            state.connection,
            state.commanded_cruise_speed_ft_s * 0.3048,
        )
        state.cruise_speed_ft_s = state.commanded_cruise_speed_ft_s

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type="cruise_speed",
            event_status="completed",
            message=(
                "Governed cruise speed commanded: "
                f"{state.commanded_cruise_speed_ft_s:g} ft/s."
            ),
            details={
                "commanded_cruise_speed_ft_s": state.commanded_cruise_speed_ft_s,
            },
        )

    LOGGER.debug(
        "Transitioned from departure transition to Route authority."
    )

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="in_flight",
        event_type="departure_transition",
        event_status="completed",
        message="Departure transition completed. Aircraft entered Route authority.",
        details={
            "route_segment_index": state.context.active_route_segment_index,
        },
    )

    return DispatchResult.CONTINUE_DISPATCH


def evaluate_managed_intersection(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Evaluate managed intersection status and HOLD requirements."""

    observation.segment = get_route_conformance_segment(
        state.context.compiler_ir,
        state.context.active_route_segment_index,
    )

    observation.managed_intersection = None

    if observation.segment is not None:
        observation.managed_intersection = (
            get_managed_intersection_for_segment(
                state.context.compiler_ir,
                observation.segment,
            )
        )

    managed_intersection = observation.managed_intersection

    observation.intersection_state = None

    if managed_intersection is not None:
        observation.intersection_state = get_flight_intersection_state(
            route_node_id=managed_intersection["route_node_id"],
            flight_band_id=state.context.compiler_ir["flight_band_id"],
            assigned_relative_altitude_ft=state.context.compiler_ir[
                "assigned_relative_altitude_ft"
            ],
            flight_execution_id=state.context.flight_execution_id,
        )

    intersection_state = observation.intersection_state

    if managed_intersection is not None:
        route_node_id = managed_intersection["route_node_id"]

        if (
            state.last_logged_intersection_route_node_id == route_node_id
            and state.last_logged_intersection_state == "occupied"
            and intersection_state is None
        ):
            state.intersection_hold_completed_route_node_id = (
                route_node_id
            )

            if (
                state.intersection_grant_delivery_tag is not None
                and state.intersection_grant_received_route_node_id
                == str(route_node_id)
            ):
                state.control_consumer.acknowledge(
                    state.intersection_grant_delivery_tag
                )
                state.intersection_grant_received_route_node_id = None
                state.intersection_grant_delivery_tag = None
                state.intersection_grant_was_occupied = False

        if (
            intersection_state != state.last_logged_intersection_state
            or route_node_id
            != state.last_logged_intersection_route_node_id
        ):
            LOGGER.debug(
                "Managed intersection: route_node_id=%s "
                "state=%s flight_execution_id=%s",
                route_node_id,
                intersection_state,
                state.context.flight_execution_id,
            )

            managed_type = managed_intersection.get("type", "intersection")

            runtime_events = {
                "reserved": (
                    f"{managed_type}_reservation",
                    "completed",
                    f"Managed {managed_type} reserved.",
                ),
                "occupied": (
                    f"{managed_type}_occupancy",
                    "started",
                    f"Managed {managed_type} occupied.",
                ),
            }

            runtime_event = runtime_events.get(intersection_state)

            if runtime_event is not None:
                event_type, event_status, message = runtime_event

                state.telemetry_publisher.publish_runtime(
                    flight_execution_id=state.flight_execution_id,
                    flight_id=state.flight_id,
                    navproxy_stage="in_flight",
                    event_type=event_type,
                    event_status=event_status,
                    message=message,
                    details={
                        "route_node_id": str(route_node_id),
                        "managed_type": managed_type,
                    },
                )

            state.last_logged_intersection_state = intersection_state
            state.last_logged_intersection_route_node_id = route_node_id

    else:
        state.last_logged_intersection_state = None
        state.last_logged_intersection_route_node_id = None

    observation.intersection_hold_required = (
        managed_intersection is not None
        and should_hold_for_intersection(intersection_state)
    )

    observation.intersection_hold_position = None

    if observation.intersection_hold_required:
        observation.intersection_hold_position = (
            get_flight_intersection_hold_position(
                route_id=observation.segment["route_id"],
                sequence_number=observation.segment["route_index"] + 1,
                flight_execution_id=state.context.flight_execution_id,
            )
        )

    return DispatchResult.CONTINUE_DISPATCH


def is_intersection_test_pause_applicable(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    return (
        state.sitl_test_pause_enabled
        or state.test_pause_guided_requested
        or state.test_pause_target_sent
        or state.test_pause_auto_resume_requested
    )


def process_intersection_test_pause(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Manage the SITL intersection test pause lifecycle."""

    telemetry = observation.telemetry
    managed_intersection = observation.managed_intersection
    segment = observation.segment

    test_pause_required = (
        state.sitl_test_pause_enabled
        and managed_intersection is not None
        and managed_intersection["type"] == "intersection"
        and observation.intersection_state == "reserved"
        and not state.test_pause_completed
    )

    if (
        NAVPROXY_FC_MODE == "mavlink"
        and test_pause_required
        and not state.test_pause_guided_requested
        and telemetry.flight_mode == "AUTO"
    ):
        release_file = "/tmp/dronenav_sitl_release"

        if os.path.exists(release_file):
            os.remove(release_file)

        LOGGER.info(
            "SITL test: requesting GUIDED pause at intersection"
        )

        request_flight_mode(state.connection, "GUIDED")

        state.test_pause_guided_requested = True
        state.test_pause_guided_requested_at = time.monotonic()

    if (
        NAVPROXY_FC_MODE == "mavlink"
        and state.test_pause_guided_requested
        and not state.test_pause_target_sent
        and telemetry.flight_mode == "GUIDED"
    ):
        pause_coordinate = managed_intersection[
            "test_pause_coordinate"
        ]

        altitude_msl_m = (
            segment["ground_elevation_ft"]
            + state.context.compiler_ir["assigned_relative_altitude_ft"]
        ) * 0.3048

        request_guided_position(
            state.connection,
            longitude=pause_coordinate[0],
            latitude=pause_coordinate[1],
            altitude_msl_m=altitude_msl_m,
        )

        LOGGER.info(
            "SITL test: GUIDED pause target sent: "
            "longitude=%s latitude=%s",
            pause_coordinate[0],
            pause_coordinate[1],
        )

        state.test_pause_target_sent = True

    if (
        state.test_pause_guided_requested
        and not state.test_pause_target_sent
        and state.test_pause_guided_requested_at is not None
        and telemetry.flight_mode != "GUIDED"
        and (
            time.monotonic()
            - state.test_pause_guided_requested_at
            >= 5.0
        )
    ):
        raise RuntimeError(
            "SITL test: ArduPilot did not confirm GUIDED "
            "within 5 seconds."
        )

    if (
        state.test_pause_target_sent
        and not state.test_pause_auto_resume_requested
        and telemetry.flight_mode != "GUIDED"
    ):
        raise RuntimeError(
            "SITL test: ArduPilot unexpectedly exited GUIDED pause."
        )

    if (
        state.sitl_test_pause_enabled
        and state.test_pause_target_sent
        and not state.test_pause_auto_resume_requested
        and os.path.exists("/tmp/dronenav_sitl_release")
        and telemetry.flight_mode == "GUIDED"
    ):
        LOGGER.info("SITL test: manual release, requesting AUTO")

        request_flight_mode(state.connection, "AUTO")

        state.test_pause_auto_resume_requested = True
        state.test_pause_auto_resume_requested_at = time.monotonic()

    if (
        state.test_pause_auto_resume_requested
        and state.test_pause_auto_resume_requested_at is not None
        and telemetry.flight_mode != "AUTO"
        and (
            time.monotonic()
            - state.test_pause_auto_resume_requested_at
            >= 5.0
        )
    ):
        raise RuntimeError(
            "SITL test: ArduPilot did not confirm AUTO "
            "within 5 seconds."
        )

    if (
        state.test_pause_auto_resume_requested
        and telemetry.flight_mode == "AUTO"
    ):
        LOGGER.info(
            "SITL test: AUTO confirmed, pause completed"
        )

        state.test_pause_completed = True
        state.test_pause_auto_resume_requested = False
        state.test_pause_auto_resume_requested_at = None

        state.test_pause_guided_requested = False
        state.test_pause_target_sent = False
        state.test_pause_guided_requested_at = None

        if state.cruise_speed_ft_s is not None:
            request_ground_speed(
                state.connection,
                state.cruise_speed_ft_s * 0.3048,
            )

    return DispatchResult.CONTINUE_DISPATCH


def is_turn_test_pause_applicable(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    return (
        state.sitl_turn_pause_enabled
        or state.turn_pause_guided_requested
        or state.turn_pause_target_sent
        or state.turn_pause_auto_resume_requested
    )


def process_turn_test_pause(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Manage the SITL turn test pause lifecycle."""

    telemetry = observation.telemetry
    managed_intersection = observation.managed_intersection
    segment = observation.segment

    turn_pause_required = (
        state.sitl_turn_pause_enabled
        and managed_intersection is not None
        and managed_intersection["type"] == "turn"
        and observation.intersection_state == "reserved"
        and not state.turn_pause_completed
    )

    if (
        NAVPROXY_FC_MODE == "mavlink"
        and turn_pause_required
        and not state.turn_pause_guided_requested
        and telemetry.flight_mode == "AUTO"
    ):
        release_file = "/tmp/dronenav_sitl_turn_release"

        if os.path.exists(release_file):
            os.remove(release_file)

        LOGGER.info(
            "SITL turn test: requesting GUIDED pause"
        )

        request_flight_mode(state.connection, "GUIDED")

        state.turn_pause_guided_requested = True
        state.turn_pause_guided_requested_at = time.monotonic()

    if (
        NAVPROXY_FC_MODE == "mavlink"
        and state.turn_pause_guided_requested
        and not state.turn_pause_target_sent
        and telemetry.flight_mode == "GUIDED"
    ):
        pause_coordinate = managed_intersection[
            "test_pause_coordinate"
        ]

        altitude_msl_m = (
            segment["ground_elevation_ft"]
            + state.context.compiler_ir["assigned_relative_altitude_ft"]
        ) * 0.3048

        request_guided_position(
            state.connection,
            longitude=pause_coordinate[0],
            latitude=pause_coordinate[1],
            altitude_msl_m=altitude_msl_m,
        )

        LOGGER.info(
            "SITL turn test: GUIDED target sent: "
            "longitude=%s latitude=%s",
            pause_coordinate[0],
            pause_coordinate[1],
        )

        state.turn_pause_target_sent = True

    if (
        state.turn_pause_guided_requested
        and not state.turn_pause_target_sent
        and state.turn_pause_guided_requested_at is not None
        and telemetry.flight_mode != "GUIDED"
        and (
            time.monotonic()
            - state.turn_pause_guided_requested_at
            >= 5.0
        )
    ):
        raise RuntimeError(
            "SITL turn test: GUIDED not confirmed "
            "within 5 seconds."
        )

    if (
        state.turn_pause_target_sent
        and not state.turn_pause_auto_resume_requested
        and telemetry.flight_mode != "GUIDED"
    ):
        raise RuntimeError(
            "SITL turn test: unexpectedly exited GUIDED."
        )

    if (
        state.sitl_turn_pause_enabled
        and state.turn_pause_target_sent
        and not state.turn_pause_auto_resume_requested
        and os.path.exists(
            "/tmp/dronenav_sitl_turn_release"
        )
        and telemetry.flight_mode == "GUIDED"
    ):
        LOGGER.info(
            "SITL turn test: manual release, requesting AUTO"
        )

        request_flight_mode(state.connection, "AUTO")

        state.turn_pause_auto_resume_requested = True
        state.turn_pause_auto_resume_requested_at = time.monotonic()

    if (
        state.turn_pause_auto_resume_requested
        and state.turn_pause_auto_resume_requested_at is not None
        and telemetry.flight_mode != "AUTO"
        and (
            time.monotonic()
            - state.turn_pause_auto_resume_requested_at
            >= 5.0
        )
    ):
        raise RuntimeError(
            "SITL turn test: AUTO not confirmed "
            "within 5 seconds."
        )

    if (
        state.turn_pause_auto_resume_requested
        and telemetry.flight_mode == "AUTO"
    ):
        LOGGER.info(
            "SITL turn test: AUTO confirmed, pause completed"
        )

        state.turn_pause_completed = True
        state.turn_pause_auto_resume_requested = False
        state.turn_pause_auto_resume_requested_at = None

        state.turn_pause_guided_requested = False
        state.turn_pause_target_sent = False
        state.turn_pause_guided_requested_at = None

        if state.cruise_speed_ft_s is not None:
            request_ground_speed(
                state.connection,
                state.cruise_speed_ft_s * 0.3048,
            )

    return DispatchResult.CONTINUE_DISPATCH


def is_intersection_hold_applicable(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    return (
        NAVPROXY_FC_MODE == "mavlink"
        and (
            observation.intersection_hold_required
            or state.intersection_guided_requested
            or state.intersection_guided_target_sent
            or state.intersection_auto_resume_requested
        )
    )


def process_intersection_hold(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Manage the operational intersection HOLD lifecycle."""

    telemetry = observation.telemetry
    managed_intersection = observation.managed_intersection
    segment = observation.segment
    intersection_state = observation.intersection_state
    intersection_hold_required = observation.intersection_hold_required
    intersection_hold_position = observation.intersection_hold_position

    if (
        intersection_hold_required
        and intersection_hold_position is not None
        and not state.intersection_guided_requested
        and (
            state.intersection_hold_completed_route_node_id
            != managed_intersection["route_node_id"]
        )
        and telemetry.flight_mode == "AUTO"
    ):
        LOGGER.info(
            "Requesting GUIDED HOLD: route_node_id=%s",
            managed_intersection["route_node_id"],
        )

        request_flight_mode(state.connection, "GUIDED")

        state.intersection_guided_requested = True
        state.intersection_guided_requested_at = time.monotonic()

        managed_type = managed_intersection.get("type", "intersection")

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type=f"{managed_type}_hold",
            event_status="started",
            message=f"Initiating HOLD for managed {managed_type}.",
            details={
                "route_node_id": str(
                    managed_intersection["route_node_id"]
                ),
                "hold_position": intersection_hold_position,
            },
        )

    if (
        state.intersection_guided_requested
        and not state.intersection_guided_target_sent
        and intersection_hold_required
        and telemetry.flight_mode == "GUIDED"
    ):
        holding_coordinate = managed_intersection[
            "holding_coordinate"
        ]

        holding_coordinate = (
            calculate_intersection_queue_coordinate(
                holding_coordinate=holding_coordinate,
                hold_position=intersection_hold_position,
                route_index=segment["route_index"],
                route_segments=state.context.compiler_ir["mission"][
                    "route_conformance_segments"
                ],
            )
            if intersection_hold_position is not None
            else None
        )

        if holding_coordinate is None:
            managed_type = managed_intersection.get("type", "intersection")

            state.telemetry_publisher.publish_runtime(
                flight_execution_id=state.flight_execution_id,
                flight_id=state.flight_id,
                navproxy_stage="in_flight",
                event_type=f"{managed_type}_hold",
                event_status="failed",
                message=(
                    f"Unable to establish HOLD for managed {managed_type}. "
                    "No valid holding coordinate for assigned queue position."
                ),
                details={
                    "route_node_id": str(
                        managed_intersection["route_node_id"]
                    ),
                    "route_id": str(segment["route_id"]),
                    "hold_position": intersection_hold_position,
                },
            )

            raise RuntimeError(
                "No valid HOLD coordinate for assigned "
                f"queue position {intersection_hold_position} "
                f"on Route {segment['route_id']}."
            )

        altitude_msl_m = (
            segment["ground_elevation_ft"]
            + state.context.compiler_ir["assigned_relative_altitude_ft"]
        ) * 0.3048

        request_guided_position(
            state.connection,
            longitude=holding_coordinate[0],
            latitude=holding_coordinate[1],
            altitude_msl_m=altitude_msl_m,
        )

        LOGGER.info(
            "GUIDED HOLD target sent: longitude=%s latitude=%s "
            "altitude_msl_m=%.2f",
            holding_coordinate[0],
            holding_coordinate[1],
            altitude_msl_m,
        )

        state.intersection_guided_target_sent = True

        managed_type = managed_intersection.get("type", "intersection")

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type=f"{managed_type}_hold",
            event_status="waiting",
            message=(
                f"Holding position commanded for managed {managed_type}. "
                "Awaiting authorization to resume flight."
            ),
            details={
                "route_node_id": str(
                    managed_intersection["route_node_id"]
                ),
                "hold_position": intersection_hold_position,
                "longitude": holding_coordinate[0],
                "latitude": holding_coordinate[1],
                "altitude_msl_m": altitude_msl_m,
            },
        )

    if (
        state.intersection_guided_requested
        and not state.intersection_guided_target_sent
        and state.intersection_guided_requested_at is not None
        and telemetry.flight_mode != "GUIDED"
        and not state.intersection_auto_resume_requested
        and (
            time.monotonic()
            - state.intersection_guided_requested_at
            >= 5.0
        )
    ):
        managed_type = (managed_intersection or {}).get(
            "type", "intersection"
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type=f"{managed_type}_hold",
            event_status="failed",
            message=(
                f"Unable to establish HOLD for managed {managed_type}. "
                "Flight Controller did not confirm GUIDED mode."
            ),
            details={
                "timeout_seconds": 5.0,
                "flight_mode": telemetry.flight_mode,
            },
        )

        raise RuntimeError(
            "FC did not confirm GUIDED mode within 5 seconds."
        )

    if (
        state.intersection_guided_target_sent
        and not state.intersection_auto_resume_requested
        and telemetry.flight_mode != "GUIDED"
    ):
        managed_type = (managed_intersection or {}).get(
            "type", "intersection"
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type=f"{managed_type}_hold",
            event_status="failed",
            message=(
                f"Managed {managed_type} HOLD failed. "
                "Flight Controller unexpectedly exited GUIDED mode."
            ),
            details={
                "expected_flight_mode": "GUIDED",
                "flight_mode": telemetry.flight_mode,
            },
        )

        raise RuntimeError(
            "FC unexpectedly exited GUIDED HOLD."
        )

    if (
        state.intersection_guided_requested
        and (
            state.intersection_grant_received_route_node_id
            == str(managed_intersection["route_node_id"])
            or (
                state.intersection_guided_target_sent
                and intersection_state == "reserved"
            )
        )
        and intersection_state in ("reserved", "occupied")
        and telemetry.flight_mode == "GUIDED"
        and not state.intersection_auto_resume_requested
    ):
        LOGGER.info(
            "Intersection cleared: requesting AUTO resume"
        )

        request_flight_mode(state.connection, "AUTO")

        state.intersection_auto_resume_requested = True
        state.intersection_auto_resume_requested_at = time.monotonic()

        managed_type = managed_intersection.get("type", "intersection")

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type=f"{managed_type}_resume",
            event_status="started",
            message=(
                f"Authorized to proceed through managed {managed_type}. "
                "Requesting AUTO mode to resume flight."
            ),
            details={
                "route_node_id": str(
                    managed_intersection["route_node_id"]
                ),
                "intersection_state": intersection_state,
            },
        )

    if (
        state.intersection_auto_resume_requested
        and state.intersection_auto_resume_requested_at is not None
        and telemetry.flight_mode != "AUTO"
        and (
            time.monotonic()
            - state.intersection_auto_resume_requested_at
            >= 5.0
        )
    ):
        managed_type = (managed_intersection or {}).get(
            "type", "intersection"
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type=f"{managed_type}_resume",
            event_status="failed",
            message=(
                f"Unable to resume flight from managed {managed_type} HOLD. "
                "Flight Controller did not confirm AUTO mode."
            ),
            details={
                "timeout_seconds": 5.0,
                "expected_flight_mode": "AUTO",
                "flight_mode": telemetry.flight_mode,
            },
        )

        raise RuntimeError(
            "FC did not confirm AUTO mode within 5 seconds."
        )

    if (
        state.intersection_auto_resume_requested
        and telemetry.flight_mode == "AUTO"
        and state.cruise_speed_ft_s is not None
    ):
        request_ground_speed(
            state.connection,
            state.cruise_speed_ft_s * 0.3048,
        )

        if state.intersection_grant_delivery_tag is not None:
            state.control_consumer.acknowledge(
                state.intersection_grant_delivery_tag
            )

        state.intersection_auto_resume_requested = False
        state.intersection_auto_resume_requested_at = None
        state.intersection_guided_requested = False
        state.intersection_guided_target_sent = False
        state.intersection_guided_requested_at = None
        state.intersection_grant_received_route_node_id = None
        state.intersection_grant_delivery_tag = None
        state.intersection_grant_was_occupied = False
        state.intersection_hold_completed_route_node_id = (
            managed_intersection["route_node_id"]
        )

        managed_type = managed_intersection.get("type", "intersection")

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type=f"{managed_type}_resume",
            event_status="completed",
            message=(
                f"Flight resumed from managed {managed_type} HOLD. "
                "AUTO mode confirmed and governed cruise speed commanded."
            ),
            details={
                "route_node_id": str(
                    managed_intersection["route_node_id"]
                ),
                "cruise_speed_ft_s": state.cruise_speed_ft_s,
            },
        )

    return DispatchResult.CONTINUE_DISPATCH


def process_route_progression(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Manage Route transitions and Route segment advancement."""

    telemetry = observation.telemetry
    segment = observation.segment
    managed_intersection = observation.managed_intersection
    excursion = observation.excursion

    route_transition = None

    if (
        segment is not None
        and is_last_segment_of_route(
            state.context.compiler_ir,
            segment,
        )
    ):
        route_transition = get_route_transition_for_segment(
            state.context.compiler_ir,
            segment,
        )

    if (
        route_transition is not None
        and not state.intersection_guided_requested
        and not state.intersection_auto_resume_requested
    ):
        inside_route_transition = evaluate_transition_point_containment(
            telemetry,
            route_transition,
        )

        if inside_route_transition:
            return DispatchResult.NEXT_OBSERVATION

    if (
        state.context.active_operational_element == "route"
        and segment is not None
        and not state.intersection_guided_requested
        and not state.intersection_auto_resume_requested
    ):
        if managed_intersection is not None:
            crossed = (
                evaluate_managed_intersection_segment_advancement(
                    state.context.compiler_ir,
                    telemetry,
                    segment,
                    managed_intersection,
                )
            )
        else:
            crossed = evaluate_route_segment_boundary_crossing(
                telemetry,
                segment,
            )

        if (
            crossed
            and state.context.active_route_segment_index
            < len(
                state.context.compiler_ir["mission"][
                    "route_conformance_segments"
                ]
            ) - 1
            and (
                excursion is None
                or state.context.active_route_segment_index + 1
                != excursion["return_segment_index"]
            )
        ):
            state.context = replace(
                state.context,
                active_route_segment_index=(
                    state.context.active_route_segment_index + 1
                ),
            )

            from app.services.flight_execution_service import advance_flight_execution_route_segment

            advance_flight_execution_route_segment(
                state.context.flight_execution_id,
                state.context.active_route_segment_index,
            )

            LOGGER.debug(
                "Advanced to Route segment %s",
                state.context.active_route_segment_index,
            )

            if managed_intersection is not None:
                managed_type = managed_intersection.get(
                    "type", "intersection"
                )

                state.telemetry_publisher.publish_runtime(
                    flight_execution_id=state.flight_execution_id,
                    flight_id=state.flight_id,
                    navproxy_stage="in_flight",
                    event_type=f"{managed_type}_traversal",
                    event_status="completed",
                    message=f"Managed {managed_type} traversal completed.",
                    details={
                        "route_node_id": str(
                            managed_intersection["route_node_id"]
                        ),
                        "managed_type": managed_type,
                        "route_segment_index": (
                            state.context.active_route_segment_index
                        ),
                    },
                )

            observation.segment = get_route_conformance_segment(
                state.context.compiler_ir,
                state.context.active_route_segment_index,
            )

            state.telemetry_publisher.publish_runtime(
                flight_execution_id=state.flight_execution_id,
                flight_id=state.flight_id,
                navproxy_stage="in_flight",
                event_type="route_segment_advancement",
                event_status="completed",
                message=(
                    "Advanced to Route segment "
                    f"{state.context.active_route_segment_index}."
                ),
                details={
                    "route_segment_index": state.context.active_route_segment_index,
                },
            )

    return DispatchResult.CONTINUE_DISPATCH


def is_new_failsafe_action(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    return (
        observation.failsafe_decision.action
        in {"abort_to_failsafe", "land_now"}
        and observation.failsafe_decision.action
        != state.context.active_failsafe_action
    )


def process_failsafe_action(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Record newly observed failsafe actions."""

    failsafe_decision = observation.failsafe_decision
    segment = observation.segment

    if (
        failsafe_decision.action == "abort_to_failsafe"
        and state.context.active_failsafe_action != "abort_to_failsafe"
        and segment is not None
    ):
        failsafe_coordinate = get_failsafe_coordinate_for_segment(
            state.context.compiler_ir,
            segment,
        )

        failsafe_mission_sequence = (
            get_failsafe_mission_sequence_for_segment(
                state.context.compiler_ir,
                segment,
            )
        )

        LOGGER.warning(
            "Observed failsafe decision: "
            "action=%s reason=%s "
            "route_segment_index=%s "
            "failsafe_coordinate=%s "
            "failsafe_mission_sequence=%s",
            failsafe_decision.action,
            failsafe_decision.reason,
            state.context.active_route_segment_index,
            failsafe_coordinate,
            failsafe_mission_sequence,
        )

        append_flight_log(
            context=state.context,
            lifecycle_phase="in_flight",
            event_type="Failsafe Triggered",
            event_status="Warning",
            message=failsafe_decision.reason,
            details={
                "action": failsafe_decision.action,
                "route_segment_index": (
                    state.context.active_route_segment_index
                ),
                "failsafe_coordinate": failsafe_coordinate,
                "failsafe_mission_sequence": (
                    failsafe_mission_sequence
                ),
            },
        )

        state.context = replace(
            state.context,
            active_failsafe_action="abort_to_failsafe",
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type="failsafe_triggered",
            event_status="warning",
            message=(
                "Failsafe triggered. Abort to failsafe landing required. "
                f"Reason: {failsafe_decision.reason}"
            ),
            details={
                "action": failsafe_decision.action,
                "reason": failsafe_decision.reason,
                "route_segment_index": (
                    state.context.active_route_segment_index
                ),
                "failsafe_coordinate": failsafe_coordinate,
                "failsafe_mission_sequence": failsafe_mission_sequence,
            },
        )

    if (
        failsafe_decision.action == "land_now"
        and state.context.active_failsafe_action != "land_now"
    ):
        LOGGER.warning(
            "Observed failsafe decision: "
            "action=%s reason=%s "
            "route_segment_index=%s",
            failsafe_decision.action,
            failsafe_decision.reason,
            state.context.active_route_segment_index,
        )

        append_flight_log(
            context=state.context,
            lifecycle_phase="in_flight",
            event_type="Failsafe Triggered",
            event_status="Warning",
            message=failsafe_decision.reason,
            details={
                "action": failsafe_decision.action,
                "route_segment_index": (
                    state.context.active_route_segment_index
                ),
            },
        )

        state.context = replace(
            state.context,
            active_failsafe_action="land_now",
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type="failsafe_triggered",
            event_status="warning",
            message=(
                "Failsafe triggered. Immediate landing required. "
                f"Reason: {failsafe_decision.reason}"
            ),
            details={
                "action": failsafe_decision.action,
                "reason": failsafe_decision.reason,
                "route_segment_index": (
                    state.context.active_route_segment_index
                ),
            },
        )

    return DispatchResult.CONTINUE_DISPATCH


def is_arrival_transition_applicable(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    return (
        state.context.active_operational_element == "route"
        and observation.segment is not None
        and observation.segment["flat_segment_index"]
        == len(
            state.context.compiler_ir["mission"][
                "route_conformance_segments"
            ]
        ) - 1
    )


def process_arrival_transition(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Detect entry into the arrival transition."""

    transition = state.context.compiler_ir["mission"][
        "arrival_transition"
    ]

    inside_transition = evaluate_transition_point_containment(
        observation.telemetry,
        transition,
    )

    if inside_transition:
        state.context = replace(
            state.context,
            active_operational_element="arrival_transition",
        )

        LOGGER.debug(
            "Transitioned from Route authority to arrival transition."
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type="arrival_transition",
            event_status="started",
            message=(
                "Route traversal completed. "
                "Aircraft entered the arrival transition."
            ),
            details={
                "route_segment_index": (
                    state.context.active_route_segment_index
                ),
            },
        )

        return DispatchResult.NEXT_OBSERVATION

    return DispatchResult.CONTINUE_DISPATCH


def is_route_conformance_applicable(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    return (
        state.context.active_operational_element == "route"
        and observation.segment is not None
    )


def evaluate_horizontal_conformance(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Evaluate horizontal Route and lane conformance."""

    telemetry = observation.telemetry
    segment = observation.segment

    turn_observations = []

    if os.getenv(
        "NAVPROXY_TURN_OBSERVATION_ENABLED",
        "false",
    ).lower() == "true":
        try:
            turn_observations = observe_active_turns(
                telemetry,
                state.context.compiler_ir,
                state.context.active_route_segment_index,
            )

            for turn_observation in turn_observations:
                state.telemetry_publisher.publish_turn_observation(
                    flight_execution_id=state.context.flight_execution_id,
                    observation=turn_observation,
                )

        except Exception:
            LOGGER.exception(
                "Turn observation failed."
            )

    conformance = evaluate_route_conformance(
        telemetry,
        segment,
    )

    observation.calibration_route_conforming = bool(
        conformance["inside"]
    )

    route_conforming = bool(conformance["inside"])

    if route_conforming != state.rms_route_conforming:
        if not route_conforming or state.rms_route_conforming is False:
            state.telemetry_publisher.publish_runtime(
                flight_execution_id=state.flight_execution_id,
                flight_id=state.flight_id,
                navproxy_stage="in_flight",
                event_type="route_conformance",
                event_status="passed" if route_conforming else "violation",
                message=(
                    "Route conformance restored."
                    if route_conforming
                    else "Aircraft moved outside the authorized flight Route."
                ),
                details={
                    "route_id": str(segment["route_id"]),
                    "route_segment_index": segment["route_segment_index"],
                    "centerline_offset_ft": conformance["distance_ft"],
                    "allowed_offset_ft": conformance["half_width_ft"],
                    "latitude": telemetry.latitude,
                    "longitude": telemetry.longitude,
                },
            )

        state.rms_route_conforming = route_conforming

    if not conformance["inside"]:
        LOGGER.warning(
            "Route conformance violation: "
            "centerline_offset_ft=%s allowed_offset_ft=%s sequence=%s",
            conformance["distance_ft"],
            conformance["half_width_ft"],
            telemetry.mission_sequence,
        )

        append_flight_log(
            context=state.context,
            lifecycle_phase="in_flight",
            event_type="Route Deviation",
            event_status="Violation",
            message="Aircraft moved outside the authorized flight route.",
            details={
                "centerline_offset_ft": conformance["distance_ft"],
                "allowed_offset_ft": conformance["half_width_ft"],
                "latitude": telemetry.latitude,
                "longitude": telemetry.longitude,
            },
        )

    lane_conformance = evaluate_lane_conformance(
        telemetry,
        segment,
    )

    next_segment = get_route_conformance_segment(
        state.context.compiler_ir,
        state.context.active_route_segment_index + 1,
    )

    next_lane_conformance = None

    if (
        not lane_conformance["inside"]
        and next_segment is not None
        and next_segment["route_index"] == segment["route_index"]
    ):
        next_lane_conformance = evaluate_lane_conformance(
            telemetry,
            next_segment,
        )

        if next_lane_conformance["inside"]:
            lane_conformance = next_lane_conformance

    observation.calibration_lane_conforming = bool(
        lane_conformance["inside"]
    )

    lane_conforming = bool(lane_conformance["inside"])

    if lane_conforming != state.rms_lane_conforming:
        if not lane_conforming or state.rms_lane_conforming is False:
            state.telemetry_publisher.publish_runtime(
                flight_execution_id=state.flight_execution_id,
                flight_id=state.flight_id,
                navproxy_stage="in_flight",
                event_type="lane_conformance",
                event_status="passed" if lane_conforming else "violation",
                message=(
                    "Route lane conformance restored."
                    if lane_conforming
                    else "Aircraft moved outside the assigned Route lane."
                ),
                details={
                    "route_id": str(segment["route_id"]),
                    "lane_offset_ft": lane_conformance["distance_ft"],
                    "allowed_offset_ft": lane_conformance["half_width_ft"],
                    "latitude": telemetry.latitude,
                    "longitude": telemetry.longitude,
                },
            )

        state.rms_lane_conforming = lane_conforming

    diagnostic_lane_conformance = lane_conformance
    diagnostic_segment = segment

    if (
        next_lane_conformance is not None
        and next_lane_conformance["distance_ft"]
        < diagnostic_lane_conformance["distance_ft"]
    ):
        diagnostic_lane_conformance = next_lane_conformance
        diagnostic_segment = next_segment

    if (
        state.max_lane_offset_ft is None
        or diagnostic_lane_conformance["distance_ft"]
        > state.max_lane_offset_ft
    ):
        state.max_lane_offset_ft = (
            diagnostic_lane_conformance["distance_ft"]
        )

        state.max_lane_offset_sequence = telemetry.mission_sequence
        state.max_lane_offset_route_id = diagnostic_segment["route_id"]
        state.max_lane_offset_route_segment_index = (
            diagnostic_segment["route_segment_index"]
        )

    if not lane_conformance["inside"]:
        LOGGER.warning(
            "Route lane conformance violation: "
            "lane_offset_ft=%s allowed_offset_ft=%s "
            "segment_index=%s next_lane_offset_ft=%s "
            "next_segment_index=%s sequence=%s "
            "position=[%s,%s] "
            "segment=[%s,%s] "
            "next_segment=[%s,%s]",
            lane_conformance["distance_ft"],
            lane_conformance["half_width_ft"],
            segment["route_segment_index"],
            (
                next_lane_conformance["distance_ft"]
                if next_lane_conformance is not None
                else None
            ),
            (
                next_segment["route_segment_index"]
                if next_lane_conformance is not None
                else None
            ),
            telemetry.mission_sequence,
            telemetry.longitude,
            telemetry.latitude,
            segment["operational_start_coordinate"],
            segment["operational_end_coordinate"],
            (
                next_segment["operational_start_coordinate"]
                if next_lane_conformance is not None
                else None
            ),
            (
                next_segment["operational_end_coordinate"]
                if next_lane_conformance is not None
                else None
            ),
        )

        append_flight_log(
            context=state.context,
            lifecycle_phase="in_flight",
            event_type="Route Lane Deviation",
            event_status="Violation",
            message="Aircraft moved outside the assigned Route lane.",
            details={
                "lane_offset_ft": lane_conformance["distance_ft"],
                "allowed_offset_ft": lane_conformance["half_width_ft"],
                "latitude": telemetry.latitude,
                "longitude": telemetry.longitude,
            },
        )

    return DispatchResult.CONTINUE_DISPATCH


def is_vertical_conformance_applicable(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    segment = observation.segment

    return (
        state.context.active_operational_element == "route"
        and segment is not None
        and segment["flat_segment_index"] > 0
        and segment["flat_segment_index"]
        < len(
            state.context.compiler_ir["mission"][
                "route_conformance_segments"
            ]
        ) - 1
    )


def process_vertical_conformance(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Evaluate vertical conformance and detect aircraft ground impact."""

    telemetry = observation.telemetry
    segment = observation.segment

    previous_segment = (
        state.context.compiler_ir["mission"][
            "route_conformance_segments"
        ][
            segment["flat_segment_index"] - 1
        ]
    )

    if telemetry.absolute_altitude_ft is not None:
        progress = segment_progress(
            telemetry.latitude,
            telemetry.longitude,
            segment["start_coordinate"],
            segment["end_coordinate"],
        )

        ground_elevation_ft = interpolate_ground_elevation_ft(
            progress,
            previous_segment["ground_elevation_ft"],
            segment["ground_elevation_ft"],
        )

        actual_agl_ft = (
            telemetry.absolute_altitude_ft
            - ground_elevation_ft
        )
    else:
        actual_agl_ft = telemetry.relative_altitude_ft

    vertical_conformance = evaluate_vertical_conformance(
        state.context.compiler_ir,
        actual_agl_ft,
    )

    if (
        telemetry.absolute_altitude_ft is not None
        and telemetry.heartbeat_active
    ):
        if state.crash_detector.observe(
            observed_at=telemetry.observed_at,
            altitude_agl_ft=actual_agl_ft,
            ground_speed_ft_s=telemetry.ground_speed_ft_s,
            minimum_agl_ft=state.context.compiler_ir["mission"][
                "minimum_agl_ft"
            ],
        ):
            raise AircraftCrashDetected(
                "Aircraft ground impact detected: "
                f"altitude_agl_ft={actual_agl_ft:.2f} "
                f"ground_speed_ft_s={telemetry.ground_speed_ft_s:.2f}"
            )
    else:
        state.crash_detector.reset()

    observation.calibration_altitude_conforming = bool(
        vertical_conformance
    )

    altitude_conforming = bool(vertical_conformance)

    if altitude_conforming != state.rms_altitude_conforming:
        if not altitude_conforming or state.rms_altitude_conforming is False:
            state.telemetry_publisher.publish_runtime(
                flight_execution_id=state.flight_execution_id,
                flight_id=state.flight_id,
                navproxy_stage="in_flight",
                event_type="altitude_conformance",
                event_status="passed" if altitude_conforming else "violation",
                message=(
                    "Altitude conformance restored."
                    if altitude_conforming
                    else "Aircraft moved outside the authorized altitude range."
                ),
                details={
                    "aircraft_altitude_ft": actual_agl_ft,
                    "minimum_altitude_ft": (
                        state.context.compiler_ir["mission"]["minimum_agl_ft"]
                    ),
                    "maximum_altitude_ft": (
                        state.context.compiler_ir["mission"]["maximum_agl_ft"]
                    ),
                    "latitude": telemetry.latitude,
                    "longitude": telemetry.longitude,
                },
            )

        state.rms_altitude_conforming = altitude_conforming

    if not vertical_conformance:
        LOGGER.warning(
            "Vertical conformance violation: "
            "altitude_ft=%s minimum_agl_ft=%s maximum_agl_ft=%s "
            "sequence=%s lat=%s lon=%s",
            actual_agl_ft,
            state.context.compiler_ir["mission"]["minimum_agl_ft"],
            state.context.compiler_ir["mission"]["maximum_agl_ft"],
            telemetry.mission_sequence,
            telemetry.latitude,
            telemetry.longitude,
        )

        append_flight_log(
            context=state.context,
            lifecycle_phase="in_flight",
            event_type="Altitude Deviation",
            event_status="Violation",
            message="Aircraft moved outside the authorized altitude range.",
            details={
                "aircraft_altitude_ft": actual_agl_ft,
                "minimum_altitude_ft": (
                    state.context.compiler_ir["mission"]["minimum_agl_ft"]
                ),
                "maximum_altitude_ft": (
                    state.context.compiler_ir["mission"]["maximum_agl_ft"]
                ),
                "latitude": telemetry.latitude,
                "longitude": telemetry.longitude,
            },
        )

    return DispatchResult.CONTINUE_DISPATCH

def process_calibration(
    state: ExecutionState,
    observation: ObservationState,
) -> DispatchResult:
    """Manage aircraft deceleration calibration."""

    telemetry = observation.telemetry
    segment = observation.segment

    calibration_intersection_clear = (
        is_calibration_intersection_clear(
            observation.intersection_hold_required,
            state.intersection_guided_requested,
            state.intersection_auto_resume_requested,
            state.test_pause_guided_requested,
            state.test_pause_auto_resume_requested,
        )
    )

    calibration_operationally_ready = (
        is_calibration_operationally_ready(
            active_operational_element=(
                state.context.active_operational_element
            ),
            active_failsafe_action=state.context.active_failsafe_action,
            flight_mode=telemetry.flight_mode,
            route_conforming=observation.calibration_route_conforming,
            lane_conforming=observation.calibration_lane_conforming,
            altitude_conforming=observation.calibration_altitude_conforming,
            intersection_clear=calibration_intersection_clear,
        )
    )

    if (
        state.calibration_request is not None
        and is_requested_calibration_segment(
            segment,
            state.calibration_request,
        )
    ):
        state.calibration_segment_entered = True

    if (
        state.calibration_request is not None
        and not state.calibration_active
        and is_requested_calibration_segment(
            segment,
            state.calibration_request,
        )
        and calibration_operationally_ready
        and has_calibration_distance(
            segment,
            [telemetry.longitude, telemetry.latitude],
            state.commanded_cruise_speed_ft_s,
        )
        and telemetry.ground_speed_ft_s is not None
        and abs(
            telemetry.ground_speed_ft_s
            - state.commanded_cruise_speed_ft_s
        ) <= 1.0
    ):
        state.calibration_cruise_stable_samples += 1
    else:
        state.calibration_cruise_stable_samples = 0

    if (
        state.calibration_request is not None
        and not state.calibration_active
        and is_requested_calibration_segment(
            segment,
            state.calibration_request,
        )
    ):
        LOGGER.debug(
            "Calibration readiness: "
            "ground_speed=%s commanded_speed=%s "
            "stable_samples=%s operationally_ready=%s "
            "distance_ok=%s",
            telemetry.ground_speed_ft_s,
            state.commanded_cruise_speed_ft_s,
            state.calibration_cruise_stable_samples,
            calibration_operationally_ready,
            has_calibration_distance(
                segment,
                [telemetry.longitude, telemetry.latitude],
                state.commanded_cruise_speed_ft_s,
            ),
        )

    if (
        state.calibration_request is not None
        and not state.calibration_active
        and is_requested_calibration_segment(
            segment,
            state.calibration_request,
        )
        and is_calibration_route_eligible(
            state.context.compiler_ir,
            segment,
        )
        and calibration_operationally_ready
        and has_calibration_distance(
            segment,
            [telemetry.longitude, telemetry.latitude],
            state.commanded_cruise_speed_ft_s,
        )
        and state.calibration_cruise_stable_samples >= 15
        and state.calibration_attempt_count < 10
    ):
        state.calibration_active = True
        state.calibration_attempt_count += 1
        state.calibration_started_at = time.monotonic()
        state.calibration_samples = [(0.0, telemetry.ground_speed_ft_s)]
        state.calibration_stable_samples = 0

        if NAVPROXY_FC_MODE == "mavlink":
            request_ground_speed(
                state.connection,
                state.calibration_request["target_speed_ft_s"] * 0.3048,
            )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type="calibration_attempt",
            event_status="started",
            message="Aircraft deceleration calibration attempt started.",
            details={
                "attempt_number": state.calibration_attempt_count,
                "maximum_attempts": 10,
                "route_id": str(state.calibration_request["route_id"]),
                "route_segment_index": state.calibration_request["route_segment_index"],
                "target_speed_ft_s": state.calibration_request["target_speed_ft_s"],
            },
        )

        LOGGER.info(
            "Calibration activated: "
            "route_id=%s segment=%s target_speed_ft_s=%s",
            state.calibration_request["route_id"],
            state.calibration_request["route_segment_index"],
            state.calibration_request["target_speed_ft_s"],
        )

    if (
        state.calibration_request is not None
        and (
            (
                state.calibration_segment_entered
                and not is_requested_calibration_segment(
                    segment,
                    state.calibration_request,
                )
            )
            or (
                state.calibration_segment_entered
                and not calibration_operationally_ready
            )
            or (
                state.calibration_active
                and get_remaining_calibration_distance_ft(
                    segment,
                    [telemetry.longitude, telemetry.latitude],
                ) <= 100.0
            )
        )
    ):
        LOGGER.warning(
            "Calibration interrupted: "
            "route segment changed or operational readiness lost."
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="in_flight",
            event_type="calibration",
            event_status="failed",
            message=(
                "Aircraft deceleration calibration interrupted: "
                "route segment changed, operational readiness lost, "
                "or insufficient remaining calibration distance."
            ),
            details={
                "attempt_count": state.calibration_attempt_count,
                "route_id": str(state.calibration_request["route_id"]),
                "route_segment_index": state.calibration_request["route_segment_index"],
            },
        )

        result, error = patch_calibration_profile(
            aircraft_id=state.flight_execution["aircraft_id"],
            profile_id=state.calibration_request["profile_id"],
            data={
                "calibration_success": False,
                "updated_by": "dronenav",
            },
            calibration_result=True,
        )

        if error:
            LOGGER.error(
                "Failed to report interrupted calibration: %s",
                error,
            )

        state.calibration_active = False
        state.calibration_segment_entered = False
        state.calibration_request = None
        state.calibration_started_at = None
        state.calibration_samples = []
        state.calibration_stable_samples = 0
        state.calibration_cruise_stable_samples = 0

        if (
            state.context.active_operational_element == "route"
            and state.context.active_failsafe_action is None
            and telemetry.flight_mode == "AUTO"
            and calibration_intersection_clear
            and NAVPROXY_FC_MODE == "mavlink"
            and state.cruise_speed_ft_s is not None
        ):
            request_ground_speed(
                state.connection,
                state.cruise_speed_ft_s * 0.3048,
            )

    if (
        state.calibration_active
        and state.calibration_started_at is not None
    ):
        calibration_elapsed_seconds = (
            time.monotonic() - state.calibration_started_at
        )

        if telemetry.ground_speed_ft_s is not None:
            state.calibration_samples.append(
                (
                    calibration_elapsed_seconds,
                    telemetry.ground_speed_ft_s,
                )
            )

            if abs(
                telemetry.ground_speed_ft_s
                - state.calibration_request["target_speed_ft_s"]
            ) <= 1.0:
                state.calibration_stable_samples += 1
            else:
                state.calibration_stable_samples = 0
        else:
            state.calibration_stable_samples = 0

        if (
            state.calibration_stable_samples >= 15
            or calibration_elapsed_seconds >= 10.0
        ):
            LOGGER.info(
                "Calibration measurement ended: "
                "elapsed_seconds=%.2f "
                "stable_samples=%s "
                "sample_count=%s",
                calibration_elapsed_seconds,
                state.calibration_stable_samples,
                len(state.calibration_samples),
            )

            calibration_success = (
                state.calibration_stable_samples >= 15
            )

            if not calibration_success:
                LOGGER.warning(
                    "Calibration timed out before target speed stabilized."
                )

            if calibration_success and len(state.calibration_samples) >= 2:
                initial_time, initial_speed = state.calibration_samples[0]
                final_time, final_speed = next(
                    (
                        sample_time,
                        sample_speed,
                    )
                    for sample_time, sample_speed in state.calibration_samples
                    if abs(
                        sample_speed
                        - state.calibration_request["target_speed_ft_s"]
                    ) <= 1.0
                )

                elapsed_seconds = final_time - initial_time

                if (
                    elapsed_seconds > 0
                    and initial_speed > final_speed
                ):
                    measured_deceleration_ft_s2 = (
                        initial_speed - final_speed
                    ) / elapsed_seconds

                    if (
                        math.isfinite(measured_deceleration_ft_s2)
                        and measured_deceleration_ft_s2 > 0
                    ):
                        state.calibration_measurements.append(
                            measured_deceleration_ft_s2
                        )

                    LOGGER.info(
                        "Calibration measured deceleration: "
                        "%.3f ft/s^2",
                        measured_deceleration_ft_s2,
                    )

            if (
                NAVPROXY_FC_MODE == "mavlink"
                and calibration_operationally_ready
                and state.cruise_speed_ft_s is not None
            ):
                request_ground_speed(
                    state.connection,
                    state.cruise_speed_ft_s * 0.3048,
                )

            state.telemetry_publisher.publish_runtime(
                flight_execution_id=state.flight_execution_id,
                flight_id=state.flight_id,
                navproxy_stage="in_flight",
                event_type="calibration_attempt",
                event_status=(
                    "completed" if calibration_success else "failed"
                ),
                message=(
                    "Calibration attempt completed."
                    if calibration_success
                    else "Calibration timed out before target speed stabilized."
                ),
                details={
                    "attempt_number": state.calibration_attempt_count,
                    "maximum_attempts": 10,
                    "valid_measurements": len(state.calibration_measurements),
                    "elapsed_seconds": calibration_elapsed_seconds,
                },
            )

            converged_deceleration = (
                get_converged_deceleration(
                    state.calibration_measurements
                )
            )

            if converged_deceleration is not None:
                LOGGER.info(
                    "Calibration converged: "
                    "deceleration=%.3f ft/s^2 "
                    "valid_measurements=%s attempts=%s",
                    converged_deceleration,
                    len(state.calibration_measurements),
                    state.calibration_attempt_count,
                )

                result, error = patch_calibration_profile(
                    aircraft_id=state.flight_execution["aircraft_id"],
                    profile_id=state.calibration_request["profile_id"],
                    data={
                        "calibration_success": True,
                        "planned_deceleration_ft_s2": converged_deceleration,
                        "calibration_flight_execution_id": str(
                            state.flight_execution["flight_execution_id"]
                        ),
                        "sample_count": len(state.calibration_measurements),
                        "updated_by": "dronenav",
                    },
                    calibration_result=True,
                )

                if error:
                    LOGGER.error(
                        "Failed to save converged calibration "
                        "result: %s",
                        error,
                    )

                    state.telemetry_publisher.publish_runtime(
                        flight_execution_id=state.flight_execution_id,
                        flight_id=state.flight_id,
                        navproxy_stage="in_flight",
                        event_type="calibration",
                        event_status="failed",
                        message=(
                            "Calibration converged but the aircraft "
                            "calibration profile could not be updated."
                        ),
                        details={
                            "profile_id": str(state.calibration_request["profile_id"]),
                            "planned_deceleration_ft_s2": converged_deceleration,
                            "error": str(error),
                        },
                    )
                else:
                    state.telemetry_publisher.publish_runtime(
                        flight_execution_id=state.flight_execution_id,
                        flight_id=state.flight_id,
                        navproxy_stage="in_flight",
                        event_type="calibration",
                        event_status="completed",
                        message="Aircraft deceleration calibration completed successfully.",
                        details={
                            "profile_id": str(state.calibration_request["profile_id"]),
                            "planned_deceleration_ft_s2": converged_deceleration,
                            "valid_measurements": len(state.calibration_measurements),
                            "attempt_count": state.calibration_attempt_count,
                        },
                    )

                    LOGGER.info(
                        "Aircraft calibration profile updated: "
                        "profile_id=%s deceleration=%.3f ft/s^2",
                        state.calibration_request["profile_id"],
                        converged_deceleration,
                    )

                state.calibration_segment_entered = False
                state.calibration_request = None

            elif state.calibration_attempt_count >= 10:
                LOGGER.warning(
                    "Calibration failed to converge after "
                    "%s attempts (%s valid measurements).",
                    state.calibration_attempt_count,
                    len(state.calibration_measurements),
                )

                state.telemetry_publisher.publish_runtime(
                    flight_execution_id=state.flight_execution_id,
                    flight_id=state.flight_id,
                    navproxy_stage="in_flight",
                    event_type="calibration",
                    event_status="failed",
                    message="Aircraft deceleration calibration failed to converge.",
                    details={
                        "profile_id": str(state.calibration_request["profile_id"]),
                        "attempt_count": state.calibration_attempt_count,
                        "valid_measurements": len(state.calibration_measurements),
                    },
                )

                result, error = patch_calibration_profile(
                    aircraft_id=state.flight_execution["aircraft_id"],
                    profile_id=state.calibration_request["profile_id"],
                    data={
                        "calibration_success": False,
                        "updated_by": "dronenav",
                    },
                    calibration_result=True,
                )

                if error:
                    LOGGER.error(
                        "Failed to report nonconvergent calibration: %s",
                        error,
                    )

                state.calibration_segment_entered = False
                state.calibration_request = None

            state.calibration_active = False
            state.calibration_started_at = None
            state.calibration_samples = []
            state.calibration_stable_samples = 0
            state.calibration_cruise_stable_samples = 0

    return DispatchResult.CONTINUE_DISPATCH


def always_observation(
    state: ExecutionState,
    observation: ObservationState,
) -> bool:
    return True


OBSERVATION_HANDLERS = (
    # Observation initialization and control.
    (always_observation, receive_observation),
    (has_pending_intersection_grant, reconcile_intersection_grant),
    (always_observation, process_control_messages),
    (can_process_reconnection, process_reconnection),

    # Flight safety and telemetry.
    (always_observation, evaluate_flight_safety),
    (always_observation, record_actual_path),
    (is_reconnection_pending, evaluate_reconnection_pending),
    (always_observation, process_network_excursion),
    (is_mavlink_observation, process_mission_stage),
    (always_observation, publish_telemetry),

    # Operational transitions.
    (is_landing_detected, process_landing),
    (is_departure_transition, process_departure_transition),

    # Managed intersections and turns.
    (always_observation, evaluate_managed_intersection),
    (is_intersection_test_pause_applicable, process_intersection_test_pause),
    (is_turn_test_pause_applicable, process_turn_test_pause),
    (is_intersection_hold_applicable, process_intersection_hold),

    # Route progression and failsafe processing.
    (always_observation, process_route_progression),
    (is_new_failsafe_action, process_failsafe_action),
    (is_arrival_transition_applicable, process_arrival_transition),

    # Conformance and calibration.
    (is_route_conformance_applicable, evaluate_horizontal_conformance),
    (is_vertical_conformance_applicable, process_vertical_conformance),
    (always_observation, process_calibration),
)


def report_maximum_lane_offset(
    state: ExecutionState,
) -> None:
    """Report maximum Route lane offset observed during flight."""

    if state.max_lane_offset_ft is not None:
        LOGGER.info(
            "Maximum Route lane offset: "
            "lane_offset_ft=%.2f "
            "route_id=%s route_segment_index=%s "
            "sequence=%s",
            state.max_lane_offset_ft,
            state.max_lane_offset_route_id,
            state.max_lane_offset_route_segment_index,
            state.max_lane_offset_sequence,
        )


def process_abnormal_termination(
    state: ExecutionState,
    exc: HeartbeatRecoveryExpired | AircraftCrashDetected,
) -> FlightExecutionResult:
    """Record and complete an abnormally terminated Flight Execution."""

    crash_detected = isinstance(exc, AircraftCrashDetected)
    details: dict[str, Any] = {}

    if state.last_telemetry is not None:
        details = {
            "latitude": state.last_telemetry.latitude,
            "longitude": state.last_telemetry.longitude,
            "relative_altitude_ft": (
                state.last_telemetry.relative_altitude_ft
            ),
            "absolute_altitude_ft": (
                state.last_telemetry.absolute_altitude_ft
            ),
            "armed": state.last_telemetry.armed,
            "mission_sequence": (
                state.last_telemetry.mission_sequence
            ),
        }

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="in_flight",
        event_type="flight_monitoring",
        event_status="failed",
        message=(
            "NAVProxy monitoring terminated following aircraft crash detection."
            if crash_detected
            else "NAVProxy monitoring terminated following loss of communications."
        ),
        details={
            **details,
            "reason": str(exc),
            "crash_detected": crash_detected,
        },
    )

    append_flight_log(
        context=state.context,
        lifecycle_phase="in_flight",
        event_type=(
            "aircraft_crash"
            if crash_detected
            else "communications_lost"
        ),
        event_status="failed",
        message=(
            str(exc)
            if crash_detected
            else (
                "Flight-controller heartbeat was lost "
                "and did not recover."
            )
        ),
        details=details or None,
    )

    LOGGER.warning(
        "NAVProxy monitoring terminated: "
        "execution=%s flight=%s reason=%s",
        state.context.flight_execution_id,
        state.context.flight_id,
        str(exc) if crash_detected else "Heartbeat loss",
    )

    finalize_actual_path(state)

    complete_scheduled_flight_execution(
        state.context.flight_execution_id,
        datetime.now(timezone.utc),
    )

    notify_flight_plan_status(
        flight_execution_id=state.context.flight_execution_id,
        status=(
            FLIGHT_PLAN_STATUS_COMPLETED
            if state.is_final_flight_execution
            else FLIGHT_PLAN_STATUS_ACTIVE
        ),
    )

    return FlightExecutionResult(
        completed=False,
    )


def release_execution_resources(
    state: ExecutionState,
) -> None:
    """Release flight monitoring resources."""

    try:
        state.control_consumer.close()
    except Exception:
        LOGGER.exception(
            "Failed to close control consumer"
        )

    if state.connection is not None:
        try:
            state.connection.close()
        except Exception:
            LOGGER.exception(
                "Failed to close MAVLink connection"
            )


def finalize_actual_path(
    state: ExecutionState,
) -> None:
    """Complete the recorded actual flight path."""

    final_coordinates = state.actual_path_sampler.finish()

    if state.actual_path_started:
        complete_actual_path(
            flight_execution_id=state.context.flight_execution_id,
            flight_id=state.context.flight_id,
            coordinates=final_coordinates or None,
        )


def process_postflight(
    state: ExecutionState,
) -> FlightExecutionResult:
    """Process postflight assertions and determine the execution outcome."""

    state.context = replace(
        state.context,
        lifecycle_phase="post_flight",
    )

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="in_flight",
        event_type="flight_monitoring",
        event_status="completed",
        message="NAVProxy flight monitoring completed.",
    )

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="post_flight",
        event_type="postflight",
        event_status="started",
        message="Postflight processing started.",
    )

    postflight_result = execute_postflight(
        state.context
    )

    record_postflight_result(
        state.context,
        postflight_result,
    )

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="post_flight",
        event_type="postflight",
        event_status=(
            "completed"
            if postflight_result.status in (
                constants.PostflightStatus.PASSED,
                constants.PostflightStatus.RECOVERED,
            )
            else "failed"
        ),
        message=(
            "Postflight processing passed."
            if postflight_result.status == constants.PostflightStatus.PASSED
            else (
                "Postflight processing confirmed failsafe recovery."
                if postflight_result.status == constants.PostflightStatus.RECOVERED
                else "Postflight processing failed."
            )
        ),
    )

    if (
        postflight_result.status
        == constants.PostflightStatus.RECOVERED
    ):
        complete_scheduled_flight_execution(
            state.context.flight_execution_id,
            datetime.now(timezone.utc),
        )

        notify_flight_plan_status(
            flight_execution_id=state.context.flight_execution_id,
            status=(
                FLIGHT_PLAN_STATUS_COMPLETED
                if state.is_final_flight_execution
                else FLIGHT_PLAN_STATUS_ACTIVE
            ),
        )

        LOGGER.warning(
            "NAVProxy execution completed via failsafe recovery: "
            "execution=%s flight=%s",
            state.context.flight_execution_id,
            state.context.flight_id,
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="post_flight",
            event_type="flight_execution",
            event_status="completed",
            message="Flight Execution completed via failsafe recovery.",
            details={
                "outcome": "recovered",
            },
        )

        return FlightExecutionResult(
            completed=True,
        )

    if (
        postflight_result.status
        != constants.PostflightStatus.PASSED
    ):
        notify_flight_plan_status(
            flight_execution_id=state.context.flight_execution_id,
            status=FLIGHT_PLAN_STATUS_COMPLETED,
        )

        LOGGER.warning(
            "NAVProxy execution stopped during post-flight: "
            "execution=%s flight=%s",
            state.context.flight_execution_id,
            state.context.flight_id,
        )

        state.telemetry_publisher.publish_runtime(
            flight_execution_id=state.flight_execution_id,
            flight_id=state.flight_id,
            navproxy_stage="post_flight",
            event_type="flight_execution",
            event_status="failed",
            message="Flight Execution stopped due to postflight failure.",
            details={
                "outcome": "failed",
            },
        )

        return FlightExecutionResult(
            completed=False,
        )

    flight_log_id = append_flight_log(
        context=state.context,
        lifecycle_phase="post_flight",
        event_type="flight_completed",
        event_status="completed",
        message="The flight completed normally.",
    )

    LOGGER.debug(
        "Flight Log entry created: %s",
        flight_log_id,
    )

    if state.requested_departure_datetime is None:
        callback_status = FLIGHT_PLAN_STATUS_SUBMITTED
    elif state.is_final_flight_execution:
        callback_status = FLIGHT_PLAN_STATUS_COMPLETED
    else:
        callback_status = FLIGHT_PLAN_STATUS_HOLDING

    notify_flight_plan_status(
        flight_execution_id=state.context.flight_execution_id,
        status=callback_status,
    )

    LOGGER.info(
        "NAVProxy execution completed: execution=%s flight=%s",
        state.context.flight_execution_id,
        state.context.flight_id,
    )

    state.telemetry_publisher.publish_runtime(
        flight_execution_id=state.flight_execution_id,
        flight_id=state.flight_id,
        navproxy_stage="post_flight",
        event_type="flight_execution",
        event_status="completed",
        message="Flight Execution completed normally.",
        details={
            "outcome": "normal",
        },
    )

    return FlightExecutionResult(
        completed=True,
    )


def wait_for_via_resume(
    root_flight_execution_id: str,
    current_flight_execution_id: str,
    deadline: datetime,
) -> dict[str, Any] | None:
    """Wait for the next VIA Flight Execution to be resumed."""

    while datetime.now(timezone.utc) < deadline:
        next_flight_execution = load_next_flight_execution(
            root_flight_execution_id=root_flight_execution_id,
            current_flight_execution_id=current_flight_execution_id,
        )

        if next_flight_execution is None:
            return None

        if next_flight_execution["via_status"] == "resumed":
            return next_flight_execution

        time.sleep(VIA_RESUME_POLL_SECONDS)

    return None


def run_navproxy_process(
    flight_execution_id: str,
    flight_id: str,
    preflight_seconds: int = DEFAULT_PREFLIGHT_SECONDS,
    flight_seconds: int = DEFAULT_FLIGHT_SECONDS,
    connection_string: str | None = None,
    peripheral_manager: PeripheralManager | None = None,
) -> None:
    """Run one NAVProxy-controlled scheduled flight."""

    root_flight_execution_id = flight_execution_id
    current_flight_execution_id = flight_execution_id
    current_flight_id = flight_id

    while True:
        telemetry_publisher = None

        try:
            telemetry_publisher = TelemetryPublisher()

            next_flight_execution = load_next_flight_execution(
                root_flight_execution_id=root_flight_execution_id,
                current_flight_execution_id=current_flight_execution_id,
            )

            result = _execute_flight_execution(
                root_flight_execution_id=root_flight_execution_id,
                flight_execution_id=current_flight_execution_id,
                flight_id=current_flight_id,
                is_final_flight_execution=(
                    next_flight_execution is None
                ),
                telemetry_publisher=telemetry_publisher,
                preflight_seconds=preflight_seconds,
                flight_seconds=flight_seconds,
                connection_string=connection_string,
                peripheral_manager=peripheral_manager,
            )

        except Exception as error:
            if telemetry_publisher is not None:
                telemetry_publisher.publish_runtime(
                    flight_execution_id=current_flight_execution_id,
                    flight_id=current_flight_id,
                    navproxy_stage="execution",
                    event_type="flight_execution",
                    event_status="failed",
                    message=f"Flight Execution terminated unexpectedly: {error}",
                    details={
                        "exception_type": type(error).__name__,
                    },
                )

            raise

        finally:
            if telemetry_publisher is not None:
                try:
                    telemetry_publisher.close()
                except Exception:
                    LOGGER.exception("Failed to close telemetry publisher")

            try:
                released_count = release_route_slot(
                    flight_execution_id=current_flight_execution_id,
                )

                LOGGER.info(
                    "Route slot termination cleanup: "
                    "execution=%s released=%s",
                    current_flight_execution_id,
                    released_count,
                )
            except RouteSlotReservationError:
                LOGGER.exception(
                    "Route slot termination cleanup failed: "
                    "execution=%s",
                    current_flight_execution_id,
                )

        if not result.completed:
            return

        if next_flight_execution is None:
            return

        via_resume_deadline = (
            datetime.now(timezone.utc)
            + timedelta(
                minutes=SCHEDULER_EXPIRATION_GRACE_MINUTES
            )
        )

        next_flight_execution = wait_for_via_resume(
            root_flight_execution_id=root_flight_execution_id,
            current_flight_execution_id=current_flight_execution_id,
            deadline=via_resume_deadline,
        )

        if next_flight_execution is None:
            notify_flight_plan_status(
                flight_execution_id=root_flight_execution_id,
                status=FLIGHT_PLAN_STATUS_EXPIRED,
            )
            LOGGER.info(
                "VIA continuation was not resumed before expiration: "
                "root=%s current=%s",
                root_flight_execution_id,
                current_flight_execution_id,
            )
            return

        next_flight = dispatch_child_flight_execution(
            flight_execution_id=next_flight_execution[
                "flight_execution_id"
            ],
            aviator_id=next_flight_execution["aviator_id"],
            aircraft_id=next_flight_execution["aircraft_id"],
        )

        if next_flight is None:
            LOGGER.error(
                "Could not dispatch child Flight Execution: "
                "root=%s current=%s child=%s",
                root_flight_execution_id,
                current_flight_execution_id,
                next_flight_execution["flight_execution_id"],
            )
            return

        current_flight_execution_id = next_flight_execution[
            "flight_execution_id"
        ]
        current_flight_id = str(next_flight["flight_id"])




def _start_flight(context: FlightProcessContext) -> None:
    """Record takeoff and notify Drupal that the flight is active."""

    update_requested_departure_datetime(
        context.flight_execution_id,
        datetime.now(timezone.utc),
    )

    flight_log_id = append_flight_log(
        context=context,
        lifecycle_phase="in_flight",
        event_type="takeoff",
        event_status="started",
        message="The aircraft departed and the flight is underway.",
    )

    LOGGER.info(
        "Takeoff recorded: flight=%s log_entry=%s",
        context.flight_id,
        flight_log_id,
    )

    notify_flight_plan_status(
        flight_execution_id=context.flight_execution_id,
        status=FLIGHT_PLAN_STATUS_ACTIVE,
    )


def _validate_wait_seconds(name: str, value: Any) -> int:
    """Validate and normalize a simulator wait duration."""

    try:
        normalized_value = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer.") from exc

    if normalized_value < 0:
        raise ValueError(f"{name} must not be negative.")

    return normalized_value


def get_route_conformance_segment(
    compiler_ir: dict[str, Any],
    active_route_segment_index: int,
) -> dict[str, Any] | None:
    """Return the Route conformance segment for a mission sequence."""

    mission = compiler_ir.get("mission")

    if not isinstance(mission, dict):
        return None

    conformance_segments = mission.get(
        "route_conformance_segments"
    )

    if not isinstance(conformance_segments, list):
        return None

    segment_index = active_route_segment_index

    if segment_index < 0:
        return None

    if segment_index >= len(conformance_segments):
        return None

    return {
        "flat_segment_index": segment_index,
        **conformance_segments[segment_index],
    }


def get_departing_managed_intersection(
    compiler_ir: dict[str, Any],
    active_route_segment_index: int,
) -> dict[str, Any] | None:
    """Return the intersection at the end of the preceding segment."""

    previous_segment = get_route_conformance_segment(
        compiler_ir,
        active_route_segment_index - 1,
    )

    if previous_segment is None:
        return None

    return get_managed_intersection_for_segment(
        compiler_ir,
        previous_segment,
    )


def is_requested_calibration_segment(
    segment: dict[str, Any] | None,
    calibration_request: dict[str, Any] | None,
) -> bool:
    """Check whether the active segment matches a calibration request."""

    if segment is None or calibration_request is None:
        return False

    return (
        str(segment["route_id"])
        == str(calibration_request["route_id"])
        and segment["route_segment_index"]
        == calibration_request["route_segment_index"]
    )


def find_requested_calibration_segment(
    compiler_ir: dict[str, Any],
    calibration_request: dict[str, Any],
) -> dict[str, Any] | None:
    """Find the requested calibration segment in the compiled flight."""

    segments = compiler_ir["mission"]["route_conformance_segments"]

    for index, segment in enumerate(segments):
        candidate = {
            "flat_segment_index": index,
            **segment,
        }

        if is_requested_calibration_segment(
            candidate,
            calibration_request,
        ):
            return candidate

    return None


def is_calibration_intersection_clear(
    intersection_hold_required: bool,
    intersection_guided_requested: bool,
    intersection_auto_resume_requested: bool,
    test_pause_guided_requested: bool,
    test_pause_auto_resume_requested: bool,
) -> bool:
    """Return whether intersection control is inactive."""

    return not any((
        intersection_hold_required,
        intersection_guided_requested,
        intersection_auto_resume_requested,
        test_pause_guided_requested,
        test_pause_auto_resume_requested,
    ))


def is_calibration_route_eligible(
    compiler_ir: dict[str, Any],
    segment: dict[str, Any],
) -> bool:
    """Exclude Route segments ending at managed intersections."""

    return get_managed_intersection_for_segment(
        compiler_ir,
        segment,
    ) is None


def is_calibration_operationally_ready(
    active_operational_element: str,
    active_failsafe_action: str | None,
    flight_mode: str,
    route_conforming: bool,
    lane_conforming: bool,
    altitude_conforming: bool,
    intersection_clear: bool,
) -> bool:
    """Require normal, conforming flight before calibration."""

    return (
        active_operational_element == "route"
        and active_failsafe_action is None
        and flight_mode == "AUTO"
        and route_conforming
        and lane_conforming
        and altitude_conforming
        and intersection_clear
    )


def get_route_segment_index_for_mission_sequence(
    compiler_ir: dict[str, Any],
    mission_sequence: int,
) -> int | None:
    """Map an ArduPilot mission sequence to a Route segment index."""

    normalized_sequence = normalize_ardupilot_mission_sequence(
        mission_sequence
    )

    mission_items = compiler_ir["mission"]["mission_items"]

    if (
        normalized_sequence < 0
        or normalized_sequence >= len(mission_items)
    ):
        return None

    mission_item = mission_items[normalized_sequence]

    waypoint_index = mission_item.get("waypoint_index")

    if not isinstance(waypoint_index, int):
        return None

    route_waypoint_ranges = compiler_ir["mission"][
        "route_waypoint_ranges"
    ]

    conformance_segments = compiler_ir["mission"][
        "route_conformance_segments"
    ]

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

            for flat_segment_index, segment in enumerate(
                conformance_segments
            ):
                if (
                    segment["route_index"] == route_index
                    and segment["route_segment_index"]
                    == route_segment_index
                ):
                    return flat_segment_index

    return None


def get_route_transition_for_segment(
    compiler_ir: dict[str, Any],
    segment: dict[str, Any],
) -> dict[str, Any] | None:
    """Return the Route-to-Route transition after this segment, if any."""

    route_transitions = compiler_ir["mission"]["route_transitions"]

    for transition in route_transitions:
        if transition["from_route_index"] == segment["route_index"]:
            return transition

    return None


def is_last_segment_of_route(
    compiler_ir: dict[str, Any],
    segment: dict[str, Any],
) -> bool:
    """Return whether this is the final segment of its Route."""

    next_flat_index = segment["flat_segment_index"] + 1
    segments = compiler_ir["mission"]["route_conformance_segments"]

    if next_flat_index >= len(segments):
        return True

    return (
        segments[next_flat_index]["route_index"]
        != segment["route_index"]
    )


def evaluate_managed_intersection_segment_advancement(
    compiler_ir: dict[str, Any],
    telemetry: TelemetryReading,
    segment: dict[str, Any],
    managed_intersection: dict[str, Any],
) -> bool:
    """Determine whether the aircraft has entered the outgoing lane."""

    if telemetry.mission_sequence is None:
        return False

    next_index = segment["flat_segment_index"] + 1

    next_segment = get_route_conformance_segment(
        compiler_ir,
        next_index,
    )

    if next_segment is None:
        return False

    if (
        next_segment["route_index"]
        != managed_intersection["to_route_index"]
        or next_segment["route_segment_index"]
        != managed_intersection["to_route_segment_index"]
    ):
        return False

    mission_segment_index = get_route_segment_index_for_mission_sequence(
        compiler_ir,
        telemetry.mission_sequence,
    )

    if mission_segment_index != next_index:
        return False

    reversed_segment = {
        **next_segment,
        "operational_start_coordinate": (
            next_segment["operational_end_coordinate"]
        ),
        "operational_end_coordinate": (
            next_segment["operational_start_coordinate"]
        ),
    }

    if evaluate_route_segment_boundary_crossing(
        telemetry,
        reversed_segment,
    ):
        return False

    return evaluate_lane_conformance(
        telemetry,
        next_segment,
    )["inside"]


def evaluate_route_segment_boundary_crossing(
    telemetry: TelemetryReading,
    segment: dict[str, Any],
) -> bool:
    """Return whether telemetry crossed the segment's forward boundary."""

    start_coordinate = segment["operational_start_coordinate"]
    end_coordinate = segment["operational_end_coordinate"]

    result, error = evaluate_route_segment_boundary_crossing_service({
        "latitude": telemetry.latitude,
        "longitude": telemetry.longitude,
        "start_latitude": start_coordinate[1],
        "start_longitude": start_coordinate[0],
        "end_latitude": end_coordinate[1],
        "end_longitude": end_coordinate[0],
    })

    if error:
        raise RuntimeError(
            f"Could not evaluate Route segment boundary crossing: {error}"
        )

    return bool(result["crossed"])


def evaluate_transition_point_containment(
    telemetry: TelemetryReading,
    transition: dict[str, Any],
) -> bool:
    """Determine whether telemetry is inside a derived transition area."""

    coordinate = transition["coordinate"]

    endpoint = (
        f"{DEFAULT_API_BASE_URL.rstrip('/')}"
        f"/api/routes/transition-point-containment"
    )

    try:
        response = requests.post(
            endpoint,
            json={
                "latitude": telemetry.latitude,
                "longitude": telemetry.longitude,
                "center_latitude": coordinate[1],
                "center_longitude": coordinate[0],
                "diameter_ft": transition["diameter_ft"],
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
        raise RuntimeError(
            f"Could not evaluate transition containment: {exc}"
        ) from exc

    except requests.JSONDecodeError as exc:
        raise RuntimeError(
            "Transition containment API returned invalid JSON."
        ) from exc

    inside = result.get("inside")

    if not isinstance(inside, bool):
        raise RuntimeError(
            "Transition containment API response is missing inside."
        )

    return inside


def evaluate_route_conformance(
    telemetry: TelemetryReading,
    segment: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate one telemetry position against one Route segment."""

    start_coordinate = segment["start_coordinate"]
    end_coordinate = segment["end_coordinate"]
    route_width_ft = segment["route_width_ft"]

    result, error = evaluate_route_segment_conformance(
        {
            "latitude": telemetry.latitude,
            "longitude": telemetry.longitude,
            "start_latitude": start_coordinate[1],
            "start_longitude": start_coordinate[0],
            "end_latitude": end_coordinate[1],
            "end_longitude": end_coordinate[0],
            "route_width_ft": route_width_ft,
        }
    )

    if error:
        raise RuntimeError(
            f"Could not evaluate Route conformance: {error}"
        )

    return result


def evaluate_lane_conformance(
    telemetry: TelemetryReading,
    segment: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate one telemetry position against its operational Route lane."""

    start_coordinate = segment["operational_start_coordinate"]
    end_coordinate = segment["operational_end_coordinate"]
    route_width_ft = segment["route_width_ft"]

    lane_conformance_width_ft = (
        (route_width_ft / 2.0)
        - MIN_OPPOSING_LANE_CLEARANCE_FT
    )

    result, error = evaluate_route_segment_conformance(
        {
            "latitude": telemetry.latitude,
            "longitude": telemetry.longitude,
            "start_latitude": start_coordinate[1],
            "start_longitude": start_coordinate[0],
            "end_latitude": end_coordinate[1],
            "end_longitude": end_coordinate[0],
            "route_width_ft": lane_conformance_width_ft,
        }
    )

    if error:
        raise RuntimeError(
            f"Could not evaluate Route lane conformance: {error}"
        )

    return result


def evaluate_vertical_conformance(
    compiler_ir: dict[str, Any],
    altitude_agl_ft: float,
) -> bool:
    """Evaluate one telemetry altitude against the Flight Band."""

    mission = compiler_ir.get("mission")

    if not isinstance(mission, dict):
        return False

    minimum_agl_ft = mission.get("minimum_agl_ft")
    maximum_agl_ft = mission.get("maximum_agl_ft")

    altitude_ft = altitude_agl_ft

    return (
        minimum_agl_ft
        <= altitude_ft
        <= maximum_agl_ft
    )


def execute_preflight(
    context: FlightProcessContext,
    telemetry_publisher: TelemetryPublisher | None = None,
) -> PreflightResult:
    """Execute all preflight assertions in compiler IR order."""

    if context.flight_execution is None:
        raise ValueError(
            "Flight process context is missing the Flight Execution Record."
        )

    if context.compiler_ir is None:
        raise ValueError(
            "Flight process context is missing the compiler IR."
        )

    assertion_results: list[AssertionResult] = []

    for assertion in get_preflight_assertions(context.compiler_ir):
        if telemetry_publisher is not None:
            telemetry_publisher.publish_runtime(
                flight_execution_id=context.flight_execution_id,
                flight_id=context.flight_id,
                navproxy_stage="pre_flight",
                event_type="preflight_assertion",
                event_status="started",
                message="Executing preflight assertion.",
                details={
                    "assertion": assertion,
                },
            )

        result = execute_assertion(
            context,
            assertion,
        )

        if telemetry_publisher is not None:
            telemetry_publisher.publish_runtime(
                flight_execution_id=context.flight_execution_id,
                flight_id=context.flight_id,
                navproxy_stage="pre_flight",
                event_type="preflight_assertion",
                event_status=(
                    "completed" if result.passed else "failed"
                ),
                message=result.message,
                details={
                    "command": result.command,
                },
            )

        assertion_results.append(result)

        if not result.passed:
            return PreflightResult(
                flight_execution_uuid=context.flight_execution_id,
                status=constants.PreflightStatus.FAILED,
                assertion_results=tuple(assertion_results),
            )

    return PreflightResult(
        flight_execution_uuid=context.flight_execution_id,
        status=constants.PreflightStatus.PASSED,
        assertion_results=tuple(assertion_results),
    )


def execute_postflight(
    context: FlightProcessContext,
) -> PostflightResult:
    """Execute all post-flight assertions in compiler IR order."""

    if context.flight_execution is None:
        raise ValueError(
            "Flight process context is missing the Flight Execution Record."
        )

    if context.compiler_ir is None:
        raise ValueError(
            "Flight process context is missing the compiler IR."
        )

    if context.active_operational_element == "failsafe_recovery":
        return PostflightResult(
            flight_execution_uuid=context.flight_execution_id,
            status=constants.PostflightStatus.RECOVERED,
            assertion_results=(),
        )

    assertion_results: list[AssertionResult] = []

    for assertion in get_postflight_assertions(
        context.compiler_ir
    ):
        result = execute_assertion(
            context,
            assertion,
        )

        assertion_results.append(result)

        if not result.passed:
            return PostflightResult(
                flight_execution_uuid=context.flight_execution_id,
                status=constants.PostflightStatus.FAILED,
                assertion_results=tuple(assertion_results),
            )

    return PostflightResult(
        flight_execution_uuid=context.flight_execution_id,
        status=constants.PostflightStatus.PASSED,
        assertion_results=tuple(assertion_results),
    )


def get_preflight_assertions(
    compiler_ir: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return executable preflight assertions in compiler sequence order."""

    compiler_assertions = compiler_ir.get("assertions")

    if not isinstance(compiler_assertions, list):
        raise ValueError(
            "Compiler IR is missing the assertions array."
        )

    supported_preflight_commands = {
        constants.NAV_ASSERT_POSITION_IN_GEOMETRY,
        constants.NAV_ASSERT_ARRIVAL_IN_GEOMETRY,
        constants.NAV_ASSERT_DEPARTURE_TIME,
        constants.NAV_ASSERT_FLIGHT_BAND,
    }

    assertions: list[dict[str, Any]] = []

    for assertion in compiler_assertions:
        if not isinstance(assertion, dict):
            raise ValueError(
                "Each compiler IR assertion must be an object."
            )

        if assertion.get("assertion_type") in supported_preflight_commands:
            assertions.append(assertion)

    return assertions


def get_postflight_assertions(
    compiler_ir: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return executable post-flight assertions in sequence order."""

    compiler_assertions = compiler_ir.get("assertions")

    if not isinstance(compiler_assertions, list):
        raise ValueError(
            "Compiler IR is missing the assertions array."
        )

    assertions: list[dict[str, Any]] = []

    for assertion in compiler_assertions:
        if not isinstance(assertion, dict):
            raise ValueError(
                "Each compiler IR assertion must be an object."
            )

        if (
            assertion.get("assertion_type")
            == constants.NAV_ASSERT_ARRIVAL_IN_GEOMETRY
        ):
            assertions.append(assertion)

    return assertions


def execute_assertion(
    context: FlightProcessContext,
    assertion: dict[str, Any],
) -> AssertionResult:
    """Dispatch one assertion to its implementation procedure."""

    command = assertion.get("assertion_type")

    if command == constants.NAV_ASSERT_POSITION_IN_GEOMETRY:
        return assert_position_in_geometry(
            context,
            assertion,
        )

    if command == constants.NAV_ASSERT_ARRIVAL_IN_GEOMETRY:
        return assert_arrival_in_geometry(
            context,
            assertion,
        )

    if command == constants.NAV_ASSERT_DEPARTURE_TIME:
        return assert_departure_time(
            context,
            assertion,
        )

    if command == constants.NAV_ASSERT_FLIGHT_BAND:
        return assert_flight_band(assertion)

    raise ValueError(
        f"Unsupported NAVProxy assertion: {command}"
    )


def get_current_position(
    context: FlightProcessContext,
) -> tuple[float, float]:
    """Return the aircraft position appropriate to the flight stage."""

    if context.lifecycle_phase == "pre_flight":
        for assertion in context.compiler_ir["assertions"]:
            if (
                assertion["assertion_type"]
                == constants.NAV_ASSERT_POSITION_IN_GEOMETRY
            ):
                coordinate = assertion["parameters"]["coordinate"]

                return (
                    coordinate[1],
                    coordinate[0],
                )

        raise RuntimeError(
            "Compiler IR is missing the departure position assertion."
        )

    if context.lifecycle_phase == "in_flight":
        raise NotImplementedError(
            "In-flight position retrieval is not implemented."
        )

    if context.lifecycle_phase == "post_flight":
        if context.final_position is None:
            raise ValueError(
                "Flight process context is missing the final aircraft position."
            )

        return context.final_position

    raise ValueError(
        f"Unknown flight lifecycle phase: {context.lifecycle_phase}"
    )


def assert_position_in_geometry(
    context: FlightProcessContext,
    assertion: dict[str, Any],
) -> AssertionResult:
    """Confirm that the aircraft is inside its authorized departure geometry."""

    if context.flight_execution is None:
        raise ValueError(
            "Flight process context is missing the Flight Execution Record."
        )

    latitude, longitude = get_current_position(context)

    if isinstance(latitude, bool) or not isinstance(latitude, (int, float)):
        raise ValueError(
            "Flight controller returned an invalid latitude."
        )

    if isinstance(longitude, bool) or not isinstance(longitude, (int, float)):
        raise ValueError(
            "Flight controller returned an invalid longitude."
        )

    flight_execution = context.flight_execution

    departure_droneport_id = flight_execution.get(
        "departure_droneport_id"
    )

    if departure_droneport_id:
        if not isinstance(departure_droneport_id, str):
            raise ValueError(
                "departure_droneport_id must be a string or null."
            )

        endpoint = (
            f"{DEFAULT_API_BASE_URL.rstrip('/')}"
            f"/api/droneports/{departure_droneport_id}"
            f"/point-containment"
        )
    else:
        origin_site_id = flight_execution.get("origin_site_id")

        if not isinstance(origin_site_id, str) or not origin_site_id:
            raise ValueError(
                "Flight Execution Record is missing origin_site_id."
            )

        endpoint = (
            f"{DEFAULT_API_BASE_URL.rstrip('/')}"
            f"/api/sites/{origin_site_id}"
            f"/point-containment"
        )

    try:
        response = requests.post(
            endpoint,
            json={
                "latitude": latitude,
                "longitude": longitude,
            },
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            timeout=DEFAULT_API_TIMEOUT_SECONDS,
        )

        response.raise_for_status()
        containment = response.json()
    except requests.RequestException as exc:
        raise RuntimeError(
            f"Could not evaluate departure point containment: {exc}"
        ) from exc
    except requests.JSONDecodeError as exc:
        raise RuntimeError(
            "Point-containment API returned invalid JSON."
        ) from exc

    inside = containment.get("inside")

    if not isinstance(inside, bool):
        raise RuntimeError(
            "Point-containment API response is missing inside."
        )

    return AssertionResult(
        command=constants.NAV_ASSERT_POSITION_IN_GEOMETRY,
        passed=inside,
        message=(
            "Aircraft is inside the authorized departure geometry."
            if inside
            else "Aircraft is outside the authorized departure geometry."
        ),
    )


def assert_arrival_in_geometry(
    context: FlightProcessContext,
    assertion: dict[str, Any],
) -> AssertionResult:
    """Confirm that the authorized destination remains operational."""

    if context.flight_execution is None:
        raise ValueError(
            "Flight process context is missing the Flight Execution Record."
        )

    if context.lifecycle_phase == "post_flight":
        return assert_arrival_position_in_geometry(
            context,
            assertion,
        )

    flight_execution = context.flight_execution

    arrival_droneport_id = flight_execution.get(
        "arrival_droneport_id"
    )

    if arrival_droneport_id:
        if not isinstance(arrival_droneport_id, str):
            raise ValueError(
                "arrival_droneport_id must be a string or null."
            )

        destination_type = "arrival DronePort"
        endpoint = (
            f"{DEFAULT_API_BASE_URL.rstrip('/')}"
            f"/api/droneports/{arrival_droneport_id}"
        )
    else:
        destination_site_id = flight_execution.get(
            "destination_site_id"
        )

        if (
            not isinstance(destination_site_id, str)
            or not destination_site_id
        ):
            raise ValueError(
                "Flight Execution Record is missing destination_site_id."
            )

        destination_type = "destination Site"
        endpoint = (
            f"{DEFAULT_API_BASE_URL.rstrip('/')}"
            f"/api/sites/{destination_site_id}"
        )

    try:
        response = requests.get(
            endpoint,
            headers={
                "Accept": "application/json",
            },
            timeout=DEFAULT_API_TIMEOUT_SECONDS,
        )

        response.raise_for_status()
        destination = response.json()
    except requests.RequestException as exc:
        raise RuntimeError(
            f"Could not retrieve the {destination_type}: {exc}"
        ) from exc
    except requests.JSONDecodeError as exc:
        raise RuntimeError(
            f"The {destination_type} API returned invalid JSON."
        ) from exc

    operational_status = destination.get("operational_status")

    if not isinstance(operational_status, str):
        raise RuntimeError(
            f"The {destination_type} API response is missing "
            "operational_status."
        )

    is_operational = operational_status == "active"

    return AssertionResult(
        command=constants.NAV_ASSERT_ARRIVAL_IN_GEOMETRY,
        passed=is_operational,
        message=(
            f"The {destination_type} is operational and available "
            "for arrival."
            if is_operational
            else (
                f"The {destination_type} is not operational and "
                "is unavailable for arrival."
            )
        ),
    )


def assert_arrival_position_in_geometry(
    context: FlightProcessContext,
    assertion: dict[str, Any],
) -> AssertionResult:
    """Confirm that the aircraft landed inside its authorized arrival geometry."""

    if context.flight_execution is None:
        raise ValueError(
            "Flight process context is missing the Flight Execution Record."
        )

    latitude, longitude = get_current_position(context)

    if isinstance(latitude, bool) or not isinstance(latitude, (int, float)):
        raise ValueError(
            "Flight controller returned an invalid latitude."
        )

    if isinstance(longitude, bool) or not isinstance(longitude, (int, float)):
        raise ValueError(
            "Flight controller returned an invalid longitude."
        )

    flight_execution = context.flight_execution

    arrival_droneport_id = flight_execution.get(
        "arrival_droneport_id"
    )

    if arrival_droneport_id:
        endpoint = (
            f"{DEFAULT_API_BASE_URL.rstrip('/')}"
            f"/api/droneports/{arrival_droneport_id}"
            "/point-containment"
        )
    else:
        destination_site_id = flight_execution.get(
            "destination_site_id"
        )

        endpoint = (
            f"{DEFAULT_API_BASE_URL.rstrip('/')}"
            f"/api/sites/{destination_site_id}"
            "/point-containment"
        )

    response = requests.post(
        endpoint,
        json={
            "latitude": latitude,
            "longitude": longitude,
        },
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        timeout=DEFAULT_API_TIMEOUT_SECONDS,
    )

    response.raise_for_status()

    inside = response.json()["inside"]

    return AssertionResult(
        command=constants.NAV_ASSERT_ARRIVAL_IN_GEOMETRY,
        passed=inside,
        message=(
            "Aircraft landed inside the authorized arrival geometry."
            if inside
            else "Aircraft landed outside the authorized arrival geometry."
        ),
    )


def assert_route_elevations_resolved(
    flight_execution: dict[str, Any],
) -> AssertionResult:
    """Confirm that all required Route elevations can be resolved."""

    passed, message = resolve_required_route_elevations(
        flight_execution
    )

    return AssertionResult(
        command=constants.NAV_ASSERT_ROUTE_ELEVATIONS_RESOLVED,
        passed=passed,
        message=message,
    )


def assert_departure_time(
    context: FlightProcessContext,
    assertion: dict[str, Any],
) -> AssertionResult:
    """Confirm that preflight is inside the permitted launch window."""

    if context.flight_execution is None:
        raise ValueError(
            "Flight process context is missing the Flight Execution Record."
        )

    parameters = assertion.get("parameters")

    if not isinstance(parameters, dict):
        raise ValueError(
            "Departure-time assertion is missing its parameters object."
        )

    departure_date = parameters.get("departure_date")
    departure_time = parameters.get("departure_time")

    if not isinstance(departure_date, str) or not departure_date:
        raise ValueError(
            "Departure-time assertion is missing departure_date."
        )

    if not isinstance(departure_time, str) or not departure_time:
        raise ValueError(
            "Departure-time assertion is missing departure_time."
        )

    operational_timezone = context.flight_execution.get(
        "operational_timezone"
    )

    if (
        not isinstance(operational_timezone, str)
        or not operational_timezone
    ):
        raise ValueError(
            "Flight Execution Record is missing operational_timezone."
        )

    try:
        timezone_info = ZoneInfo(operational_timezone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(
            "Flight Execution Record contains an invalid "
            "operational_timezone."
        ) from exc

    try:
        requested_departure = datetime.fromisoformat(
            f"{departure_date}T{departure_time}"
        ).replace(
            tzinfo=timezone_info
        )
    except ValueError as exc:
        raise ValueError(
            "Departure-time assertion contains an invalid date or time."
        ) from exc

    launch_window_opens = requested_departure - timedelta(
        minutes=LAUNCH_WINDOW_PREFLIGHT_MINUTES,
    )

    launch_window_expires = requested_departure + timedelta(
        minutes=LAUNCH_WINDOW_EXPIRES_MINUTES,
    )

    current_datetime = datetime.now(
        timezone_info
    ).replace(
        microsecond=0
    )

    passed = (
        launch_window_opens
        <= current_datetime
        <= launch_window_expires
    )

    if passed:
        message = (
            "Current time is inside the permitted launch window: "
            f"{launch_window_opens.isoformat()} through "
            f"{launch_window_expires.isoformat()}."
        )
    elif current_datetime < launch_window_opens:
        message = (
            "Preflight began before the permitted launch window. "
            "The launch window opens at "
            f"{launch_window_opens.isoformat()}."
        )
    else:
        message = (
            "The permitted launch window has expired. "
            "The launch window expired at "
            f"{launch_window_expires.isoformat()}."
        )

    return AssertionResult(
        command=constants.NAV_ASSERT_DEPARTURE_TIME,
        passed=passed,
        message=message,
    )


def assert_flight_band(
    assertion: dict[str, Any],
) -> AssertionResult:
    """
    Confirm that a currently active Flight Band permits the flight.

    Flight Band eligibility is evaluated using the current day and time
    in the Flight Execution's operational timezone.
    """

    parameters = assertion.get("parameters")

    if not isinstance(parameters, dict):
        raise ValueError(
            "Flight Band assertion is missing its parameters object."
        )

    flight_class = parameters.get("flight_class")
    operational_timezone = parameters.get(
        "operational_timezone"
    )

    if not isinstance(flight_class, str) or not flight_class:
        raise ValueError(
            "Flight Band assertion is missing flight_class."
        )

    if (
        not isinstance(operational_timezone, str)
        or not operational_timezone
    ):
        raise ValueError(
            "Flight Band assertion is missing operational_timezone."
        )

    try:
        timezone_info = ZoneInfo(operational_timezone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(
            "Flight Band assertion contains an invalid "
            "operational_timezone."
        ) from exc

    current_datetime = datetime.now(
        timezone_info
    )

    flight_bands = load_flight_bands(
        flight_class=flight_class,
    )

    applicable_flight_band = resolve_applicable_flight_band(
        flight_bands=flight_bands,
        operational_timezone=operational_timezone,
        current_datetime=current_datetime,
    )

    if applicable_flight_band is not None:
        return AssertionResult(
            command=constants.NAV_ASSERT_FLIGHT_BAND,
            passed=True,
            message=(
                "An active Flight Band permits this flight "
                "at the current operational day and time."
            ),
        )


    return AssertionResult(
        command=constants.NAV_ASSERT_FLIGHT_BAND,
        passed=False,
        message=(
            "No active Flight Band permits this flight at the "
            "current operational day and time."
        ),
    )


def record_preflight_result(
    context: FlightProcessContext,
    preflight_result: PreflightResult,
) -> None:
    """Append the final preflight outcome to the Flight Log."""

    if preflight_result.status == constants.PreflightStatus.PASSED:
        flight_log_id = append_flight_log(
            context=context,
            lifecycle_phase="pre_flight",
            event_type="preflight_completed",
            event_status="passed",
            message="All preflight assertions passed.",
            details={
                "assertion_count": len(
                    preflight_result.assertion_results
                ),
            },
        )

        LOGGER.info(
            "Preflight completed: flight=%s log_entry=%s",
            context.flight_id,
            flight_log_id,
        )

        return

    failed_assertion = next(
        (
            assertion_result
            for assertion_result in reversed(
                preflight_result.assertion_results
            )
            if not assertion_result.passed
        ),
        None,
    )

    details: dict[str, Any] = {
        "assertion_count": len(
            preflight_result.assertion_results
        ),
    }

    message = "Preflight validation failed."

    if failed_assertion is not None:
        details["failed_command"] = failed_assertion.command
        details["failure_message"] = failed_assertion.message
        message = failed_assertion.message

    flight_log_id = append_flight_log(
        context=context,
        lifecycle_phase="pre_flight",
        event_type="preflight_failed",
        event_status="failed",
        message=message,
        details=details,
    )

    LOGGER.warning(
        "Preflight failed: flight=%s log_entry=%s",
        context.flight_id,
        flight_log_id,
    )


def record_postflight_result(
    context: FlightProcessContext,
    result: PostflightResult,
) -> str:
    """Append the final post-flight assertion result."""

    if result.status == constants.PostflightStatus.RECOVERED:
        flight_log_id = append_flight_log(
            context=context,
            lifecycle_phase="post_flight",
            event_type="postflight_recovered",
            event_status="completed",
            message=(
                "Flight completed via failsafe recovery landing."
            ),
            details={
                "assertion_count": 0,
            },
        )

        LOGGER.info(
            "Post-flight recovered: flight=%s log_entry=%s",
            context.flight_id,
            flight_log_id,
        )

        return flight_log_id

    passed = (
        result.status
        == constants.PostflightStatus.PASSED
    )

    failed_result = next(
        (
            assertion_result
            for assertion_result in result.assertion_results
            if not assertion_result.passed
        ),
        None,
    )

    details = {
        "assertion_count": len(
            result.assertion_results
        ),
    }

    if failed_result is not None:
        details.update({
            "failed_command": failed_result.command,
            "failure_message": failed_result.message,
        })

    flight_log_id = append_flight_log(
        context=context,
        lifecycle_phase="post_flight",
        event_type=(
            "postflight_completed"
            if passed
            else "postflight_failed"
        ),
        event_status=(
            "completed"
            if passed
            else "failed"
        ),
        message=(
            "Post-flight assertions completed successfully."
            if passed
            else failed_result.message
        ),
        details=details,
    )

    LOGGER.info(
        "Post-flight %s: flight=%s log_entry=%s",
        "completed" if passed else "failed",
        context.flight_id,
        flight_log_id,
    )

    return flight_log_id


def release_flight_execution(
    flight_execution_id: str,
) -> None:
    """Return a preflight-failed scheduled FER to active status."""

    endpoint = (
        f"{DEFAULT_API_BASE_URL.rstrip('/')}"
        f"/api/flight-executions/{flight_execution_id}/release"
    )

    response = requests.post(
        endpoint,
        headers={
            "Accept": "application/json",
        },
        timeout=DEFAULT_API_TIMEOUT_SECONDS,
    )

    response.raise_for_status()
