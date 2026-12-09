"""Integrated NAVProxy and Peripheral Manager SITL test utility."""

from __future__ import annotations

import argparse
import logging
import signal

from threading import Event, Thread
from time import monotonic

from sqlalchemy import text

from app.config.database import engine

from app.models.flight_execution_model import (
    select_flight_execution,
    select_next_flight_execution,
    claim_scheduled_flight_execution,
)

from app.services.flight_execution_service import (
    release_scheduled_flight_execution_service,
)

from app.services.aircraft_peripheral_service import (
    get_aircraft_peripheral_by_id,
)

from app.navproxy.__main__ import handle_shutdown_signal
from app.navproxy.execution_service import run_navproxy_process
from app.navproxy.peripheral.lifecycle import (
    initialize_peripheral_manager,
)

from app.navproxy.peripheral.manager import PeripheralManager

from app.navproxy.settings import (
    DEFAULT_PREFLIGHT_SECONDS,
    DEFAULT_FLIGHT_SECONDS,
    PERIPHERAL_CONNECTION,
)

from app.navproxy.tooling.test_peripheral_manager import (
    wait_for_connection,
    wait_for_peripheral,
    execute_operation,
)


LOGGER = logging.getLogger(__name__)


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Test peripheral operations during a scheduled SITL flight."
        ),
    )

    parser.add_argument(
        "--flight-execution-id",
        required=True,
    )

    parser.add_argument(
        "--peripheral-id",
        required=True,
    )

    parser.add_argument(
        "--connection",
        required=True,
    )

    parser.add_argument(
        "--preflight-seconds",
        type=int,
        default=DEFAULT_PREFLIGHT_SECONDS,
    )

    parser.add_argument(
        "--flight-seconds",
        type=int,
        default=DEFAULT_FLIGHT_SECONDS,
    )

    return parser.parse_args()


def validate_test_configuration(
    arguments: argparse.Namespace,
) -> dict:

    if not PERIPHERAL_CONNECTION:
        raise RuntimeError(
            "Peripheral connection is not configured."
        )

    if arguments.connection == PERIPHERAL_CONNECTION:
        raise RuntimeError(
            "Primary and peripheral endpoints must be distinct."
        )

    for endpoint in (
        arguments.connection,
        PERIPHERAL_CONNECTION,
    ):
        if not endpoint.startswith("tcp:127.0.0.1:"):
            raise RuntimeError(
                f"Expected a local SITL endpoint: {endpoint}"
            )

    execution = select_flight_execution(
        arguments.flight_execution_id,
    )

    if execution is None:
        raise RuntimeError(
            "Flight Execution was not found."
        )

    if execution["requested_departure_datetime"] is None:
        raise RuntimeError(
            "A scheduled Flight Execution is required."
        )

    if execution["flight_calibration"]:
        raise RuntimeError(
            "Calibration flights are not supported."
        )

    if execution["root_flight_execution_id"] is not None:
        raise RuntimeError(
            "Child Flight Executions are not supported."
        )

    next_execution = select_next_flight_execution(
        arguments.flight_execution_id,
        arguments.flight_execution_id,
    )

    if next_execution is not None:
        raise RuntimeError(
            "Multi-leg Flight Executions are not supported."
        )

    peripheral = get_aircraft_peripheral_by_id(
        arguments.peripheral_id,
    )

    if peripheral is None:
        raise RuntimeError(
            "Aircraft Peripheral was not found."
        )

    if str(peripheral["aircraft_id"]) != str(
        execution["aircraft_id"]
    ):
        raise RuntimeError(
            "Peripheral does not belong to the assigned aircraft."
        )

    if peripheral["operational_status"] != "active":
        raise RuntimeError(
            "Peripheral must be active."
        )

    if peripheral["profile_id"] != "generic_relay":
        raise RuntimeError(
            "The test requires a generic relay peripheral."
        )

    if peripheral["safety_critical"]:
        raise RuntimeError(
            "Safety-critical peripherals are not supported."
        )

    return execution


def claim_test_flight(
    flight_execution_id: str,
    execution: dict,
) -> dict:

    flight = claim_scheduled_flight_execution(
        flight_execution_id,
        execution["aviator_id"],
        execution["aircraft_id"],
    )

    if flight is None:
        raise RuntimeError(
            "Flight Execution could not be claimed."
        )

    LOGGER.info(
        "Integrated test flight claimed: execution=%s flight=%s",
        flight_execution_id,
        flight["flight_id"],
    )

    return flight


def get_flight_log_state(flight_id: str) -> dict:

    with engine.connect() as connection:
        result = connection.execute(
            text("""
                SELECT
                    COALESCE(
                        BOOL_OR(
                            lifecycle_phase = 'in_flight'
                            AND event_type = 'takeoff'
                            AND event_status = 'started'
                        ),
                        FALSE
                    ) AS takeoff_recorded,
                    COALESCE(
                        BOOL_OR(
                            lifecycle_phase = 'post_flight'
                        ),
                        FALSE
                    ) AS postflight_recorded
                FROM flight_log
                WHERE flight_id = :flight_id
            """),
            {
                "flight_id": flight_id,
            },
        )

        return dict(result.mappings().one())


def wait_for_takeoff(
    flight_id: str,
    stop_event: Event,
    timeout: float = 120.0,
) -> None:

    deadline = monotonic() + timeout

    while monotonic() < deadline:

        if stop_event.is_set():
            raise RuntimeError(
                "Flight execution ended before peripheral testing."
            )

        state = get_flight_log_state(flight_id)

        if state["postflight_recorded"]:
            raise RuntimeError(
                "Flight entered post-flight before peripheral testing."
            )

        if state["takeoff_recorded"]:
            LOGGER.info(
                "Integrated test detected takeoff: flight=%s",
                flight_id,
            )
            return

        stop_event.wait(0.25)

    raise RuntimeError(
        "Timed out waiting for recorded takeoff."
    )


def assert_test_flight_active(
    flight_id: str,
    stop_event: Event,
) -> None:

    if stop_event.is_set():
        raise RuntimeError(
            "Flight execution has ended."
        )

    state = get_flight_log_state(flight_id)

    if (
        not state["takeoff_recorded"]
        or state["postflight_recorded"]
    ):
        raise RuntimeError(
            "Flight is outside the peripheral test window."
        )


def run_peripheral_test(
    manager: PeripheralManager,
    flight_id: str,
    peripheral_id: str,
    stop_event: Event,
    test_result: dict,
) -> None:

    try:
        wait_for_connection(manager)

        wait_for_peripheral(
            manager,
            peripheral_id,
        )

        wait_for_takeoff(
            flight_id,
            stop_event,
        )

        for operation_name in (
            "activate",
            "deactivate",
        ):
            assert_test_flight_active(
                flight_id,
                stop_event,
            )

            LOGGER.info(
                "Integrated peripheral operation: "
                "flight=%s operation=%s",
                flight_id,
                operation_name,
            )

            record = execute_operation(
                manager,
                peripheral_id,
                operation_name,
            )

            test_result["operations"].append(record)

            if (
                record.transmitted_at is None
                or record.acknowledged_at is None
                or record.completed_at is None
            ):
                raise RuntimeError(
                    "Operation lifecycle timestamps are incomplete."
                )

            if not (
                record.request.requested_at
                <= record.transmitted_at
                <= record.acknowledged_at
                <= record.completed_at
            ):
                raise RuntimeError(
                    "Operation lifecycle timestamps are inconsistent."
                )

            if record.attempt_count != 1:
                raise RuntimeError(
                    "Expected successful operation on first attempt."
                )

            assert_test_flight_active(
                flight_id,
                stop_event,
            )

        test_result["passed"] = True

        LOGGER.info(
            "Integrated peripheral operations PASSED: flight=%s",
            flight_id,
        )

    except Exception as error:

        test_result["passed"] = False
        test_result["error"] = str(error)

        LOGGER.exception(
            "Integrated peripheral operations FAILED: flight=%s",
            flight_id,
        )


def main() -> None:

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    logging.getLogger(
        "app.navproxy.execution_service"
    ).setLevel(logging.DEBUG)

    logging.getLogger("pika").setLevel(logging.WARNING)

    shutdown_signals = {
        signal.SIGINT,
        signal.SIGTERM,
        signal.SIGHUP,
        signal.SIGQUIT,
    }

    for shutdown_signal in shutdown_signals:
        signal.signal(
            shutdown_signal,
            handle_shutdown_signal,
        )

    arguments = parse_arguments()

    execution = validate_test_configuration(arguments)

    manager = None
    test_thread = None
    flight = None
    execution_started = False

    stop_event = Event()

    test_result = {
        "passed": False,
        "error": None,
        "operations": [],
    }

    try:
        previous_signal_mask = signal.pthread_sigmask(
            signal.SIG_BLOCK,
            shutdown_signals,
        )

        try:
            flight = claim_test_flight(
                arguments.flight_execution_id,
                execution,
            )

            flight_id = str(flight["flight_id"])

            manager = initialize_peripheral_manager(
                flight_id=flight_id,
            )

            if manager is None:
                raise RuntimeError(
                    "Peripheral Manager initialization failed."
                )

            manager.start()

            test_thread = Thread(
                target=run_peripheral_test,
                name="IntegratedPeripheralTest",
                kwargs={
                    "manager": manager,
                    "flight_id": flight_id,
                    "peripheral_id": arguments.peripheral_id,
                    "stop_event": stop_event,
                    "test_result": test_result,
                },
                daemon=False,
            )

            test_thread.start()

        finally:
            signal.pthread_sigmask(
                signal.SIG_SETMASK,
                previous_signal_mask,
            )

        LOGGER.info(
            "Starting normal NAVProxy flight execution."
        )

        execution_started = True

        run_navproxy_process(
            flight_execution_id=arguments.flight_execution_id,
            flight_id=flight_id,
            preflight_seconds=arguments.preflight_seconds,
            flight_seconds=arguments.flight_seconds,
            connection_string=arguments.connection,
            peripheral_manager=manager,
        )

    finally:
        for shutdown_signal in shutdown_signals:
            signal.signal(
                shutdown_signal,
                signal.SIG_IGN,
            )

        stop_event.set()

        try:
            if test_thread is not None:
                if test_thread.ident is not None:
                    test_thread.join()

        finally:
            try:
                if manager is not None:
                    manager.stop()

            finally:
                if flight is not None and not execution_started:

                    response, status_code = (
                        release_scheduled_flight_execution_service(
                            arguments.flight_execution_id,
                        )
                    )

                    if status_code != 200:
                        LOGGER.error(
                            "Unable to release claimed execution: %s",
                            response,
                        )
                    else:
                        LOGGER.info(
                            "Claimed Flight Execution released."
                        )

    LOGGER.info(
        "Integrated peripheral test results: "
        "passed=%s operations=%s error=%s",
        test_result["passed"],
        len(test_result["operations"]),
        test_result["error"],
    )

    if not test_result["passed"]:
        raise RuntimeError(
            test_result["error"]
            or "Integrated peripheral test did not complete."
        )

    if len(test_result["operations"]) != 2:
        raise RuntimeError(
            "Expected two completed peripheral operations."
        )

    with engine.connect() as connection:
        flight_completed = connection.execute(
            text("""
                SELECT EXISTS (
                    SELECT 1
                    FROM flight_log
                    WHERE flight_id = :flight_id
                      AND lifecycle_phase = 'post_flight'
                      AND event_type = 'flight_completed'
                      AND event_status = 'completed'
                )
            """),
            {
                "flight_id": flight_id,
            },
        ).scalar_one()

    if not flight_completed:
        raise RuntimeError(
            "Normal flight completion was not recorded."
        )

    manager_status = manager.get_status()

    LOGGER.info(
        "Final Peripheral Manager status: %s",
        manager_status,
    )

    if manager_status.manager_state.value != "stopped":
        raise RuntimeError(
            "Peripheral Manager did not stop normally."
        )

    if manager_status.diagnostic_message is not None:
        raise RuntimeError(
            manager_status.diagnostic_message
        )

    LOGGER.info(
        "INTEGRATED PERIPHERAL FLIGHT TEST PASSED"
    )


if __name__ == "__main__":
    main()

