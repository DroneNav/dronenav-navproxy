"""Standalone Peripheral Manager SITL test utility."""

from __future__ import annotations

import argparse

from time import monotonic, sleep

from app.navproxy.peripheral.manager import PeripheralManager

from app.navproxy.peripheral.models import (
    PeripheralCommunicationConfiguration,
    PeripheralOperationRecord,
)

from app.navproxy.peripheral.peripheral_constants import (
    ManagerState,
    CommunicationState,
    ConfigurationStatus,
    AvailabilityStatus,
    OperationStatus,
)


def wait_for_connection(
    manager: PeripheralManager,
    timeout: float = 30.0,
) -> None:
    deadline = monotonic() + timeout

    while monotonic() < deadline:
        status = manager.get_status()

        if status.manager_state == ManagerState.FAILED:
            raise RuntimeError(status.diagnostic_message)

        if (
            status.manager_state == ManagerState.RUNNING
            and status.communication_state
            == CommunicationState.CONNECTED
        ):
            print("Peripheral Manager connected.")
            return

        sleep(0.1)

    status = manager.get_status()

    raise RuntimeError(
        "Connection timeout: "
        f"{status.communication_diagnostic_message}"
    )


def wait_for_peripheral(
    manager: PeripheralManager,
    peripheral_id: str,
    timeout: float = 10.0,
) -> None:
    deadline = monotonic() + timeout

    while monotonic() < deadline:
        status = manager.get_peripheral_status(
            peripheral_id
        )

        if status is None:
            raise RuntimeError(
                "Peripheral installation not found."
            )

        if status.configuration_status != (
            ConfigurationStatus.CONFIGURED
        ):
            raise RuntimeError(
                f"Invalid peripheral configuration: {status}"
            )

        if status.availability_status == (
            AvailabilityStatus.AVAILABLE
        ):
            print(f"Peripheral available: {peripheral_id}")
            print(status)
            return

        sleep(0.1)

    raise RuntimeError(
        f"Peripheral availability timeout: {peripheral_id}"
    )


def submit_operation(
    manager: PeripheralManager,
    peripheral_id: str,
    operation_name: str,
) -> str:
    operation_id = manager.submit_operation(
        aircraft_peripheral_id=peripheral_id,
        operation_name=operation_name,
        operation_parameters={},
    )

    print(f"\nOperation requested: {operation_name}")
    print(f"Peripheral ID: {peripheral_id}")
    print(f"Operation ID: {operation_id}")

    return operation_id


def wait_for_operation(
    manager: PeripheralManager,
    operation_id: str,
    timeout: float = 15.0,
) -> PeripheralOperationRecord:
    deadline = monotonic() + timeout
    previous_status = None

    terminal_states = {
        OperationStatus.COMPLETED,
        OperationStatus.REJECTED,
        OperationStatus.FAILED,
        OperationStatus.INDETERMINATE,
        OperationStatus.CANCELLED,
    }

    while monotonic() < deadline:
        manager_status = manager.get_status()

        if manager_status.manager_state == ManagerState.FAILED:
            raise RuntimeError(
                manager_status.diagnostic_message
            )

        record = manager.get_operation_status(
            operation_id
        )

        if record is None:
            raise RuntimeError(
                "Operation record not found."
            )

        if record.status != previous_status:
            print(
                f"Operation {operation_id}: "
                f"{record.status}"
            )

            previous_status = record.status

        if record.status in terminal_states:
            print(record)

            if record.status != OperationStatus.COMPLETED:
                raise RuntimeError(
                    f"Operation unsuccessful: "
                    f"{record.diagnostic_message}"
                )

            return record

        sleep(0.1)

    raise RuntimeError(
        f"Operation observation timeout: {operation_id}"
    )


def execute_operation(
    manager: PeripheralManager,
    peripheral_id: str,
    operation_name: str,
    timeout: float = 15.0,
) -> PeripheralOperationRecord:
    operation_id = submit_operation(
        manager,
        peripheral_id,
        operation_name,
    )

    return wait_for_operation(
        manager,
        operation_id,
        timeout,
    )


def verify_serialization(
    first: PeripheralOperationRecord,
    second: PeripheralOperationRecord,
) -> None:
    if first.request.operation_id == second.request.operation_id:
        raise RuntimeError(
            "Operations have identical identifiers."
        )

    if (
        first.request.aircraft_peripheral_id
        == second.request.aircraft_peripheral_id
    ):
        raise RuntimeError(
            "Operations reference the same peripheral."
        )

    for record in (first, second):
        if (
            record.transmitted_at is None
            or record.acknowledged_at is None
            or record.completed_at is None
        ):
            raise RuntimeError(
                "Operation timestamps are incomplete."
            )

        if record.attempt_count != 1:
            raise RuntimeError(
                "Unexpected transmission attempt count."
            )

        if not (
            record.request.requested_at
            <= record.transmitted_at
            <= record.acknowledged_at
            <= record.completed_at
        ):
            raise RuntimeError(
                "Invalid operation timestamp ordering."
            )

    if second.request.requested_at >= first.acknowledged_at:
        raise RuntimeError(
            "Concurrent submission was not demonstrated."
        )

    if second.transmitted_at < first.acknowledged_at:
        raise RuntimeError(
            "Acknowledgment serialization violated."
        )

    delay_seconds = (
        second.transmitted_at - first.acknowledged_at
    ).total_seconds()

    print("\nAcknowledgment serialization verified.")

    print(
        "First operation acknowledged: "
        f"{first.acknowledged_at}"
    )

    print(
        "Second operation requested: "
        f"{second.request.requested_at}"
    )

    print(
        "Second operation transmitted: "
        f"{second.transmitted_at}"
    )

    print(
        "Serialization interval: "
        f"{delay_seconds:.6f} seconds"
    )


def execute_concurrent_operations(
    manager: PeripheralManager,
    first_peripheral_id: str,
    second_peripheral_id: str,
    operation_name: str,
) -> None:
    print(
        f"\nConcurrent operation test: {operation_name}"
    )

    first_operation_id = submit_operation(
        manager,
        first_peripheral_id,
        operation_name,
    )

    second_operation_id = submit_operation(
        manager,
        second_peripheral_id,
        operation_name,
    )

    first_record = wait_for_operation(
        manager,
        first_operation_id,
    )

    second_record = wait_for_operation(
        manager,
        second_operation_id,
    )

    verify_serialization(
        first_record,
        second_record,
    )

def wait_for_communication_loss(
    manager: PeripheralManager,
    peripheral_ids: list[str],
    timeout: float = 120.0,
) -> None:
    deadline = monotonic() + timeout

    while monotonic() < deadline:
        status = manager.get_status()

        if status.manager_state == ManagerState.FAILED:
            raise RuntimeError(status.diagnostic_message)

        if (
            status.manager_state == ManagerState.RUNNING
            and status.communication_state in (
                CommunicationState.DISCONNECTED,
                CommunicationState.RECONNECTING,
            )
        ):
            peripheral_statuses = [
                manager.get_peripheral_status(peripheral_id)
                for peripheral_id in peripheral_ids
            ]

            if all(
                peripheral_status is not None
                and peripheral_status.availability_status
                == AvailabilityStatus.UNAVAILABLE
                for peripheral_status in peripheral_statuses
            ):
                print("\nCommunication loss verified.")
                print(status)

                for peripheral_status in peripheral_statuses:
                    print(peripheral_status)

                return

        sleep(0.1)

    raise RuntimeError(
        "Communication loss observation timeout."
    )


def execute_recovery_test(
    manager: PeripheralManager,
    peripheral_ids: list[str],
) -> None:
    print("\nStarting communication recovery test.")

    original_record = execute_operation(
        manager,
        peripheral_ids[0],
        "deactivate",
    )

    operation_id = original_record.request.operation_id

    print("\nSTOP SITL NOW.")
    print("Leave the SSH tunnel running.")

    wait_for_communication_loss(
        manager,
        peripheral_ids,
    )

    print("\nRESTART SITL NOW.")

    wait_for_connection(
        manager,
        timeout=120.0,
    )

    for peripheral_id in peripheral_ids:
        wait_for_peripheral(
            manager,
            peripheral_id,
        )

    recovered_record = manager.get_operation_status(
        operation_id
    )

    if recovered_record != original_record:
        raise RuntimeError(
            "Completed operation changed during recovery."
        )

    print("\nCompleted operation preserved.")
    print("Original operation was not retransmitted "
          "according to its operation record.")

    for peripheral_id in peripheral_ids:
        execute_operation(
            manager,
            peripheral_id,
            "activate",
        )

        execute_operation(
            manager,
            peripheral_id,
            "deactivate",
        )

    print("\nCommunication recovery test passed.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Standalone Peripheral Manager SITL test."
    )

    parser.add_argument(
        "--aircraft-id",
        required=True,
    )

    parser.add_argument(
        "--peripheral-id",
        required=True,
    )

    parser.add_argument(
        "--second-peripheral-id",
    )

    parser.add_argument(
        "--connection",
        required=True,
    )

    parser.add_argument(
        "--test-recovery",
        action="store_true",
    )

    args = parser.parse_args()

    if args.second_peripheral_id == args.peripheral_id:
        parser.error(
            "Two distinct peripheral installations are required."
        )

    configuration = PeripheralCommunicationConfiguration(
        connection_string=args.connection,
        source_system=255,
        source_component=191,
    )

    manager = PeripheralManager(
        aircraft_id=args.aircraft_id,
        communication_configuration=configuration,
    )

    test_failed = False

    try:
        print("Starting Peripheral Manager.")

        manager.start()

        wait_for_connection(manager)

        wait_for_peripheral(
            manager,
            args.peripheral_id,
        )

        if args.second_peripheral_id is not None:
            wait_for_peripheral(
                manager,
                args.second_peripheral_id,
            )

            execute_concurrent_operations(
                manager,
                args.peripheral_id,
                args.second_peripheral_id,
                "activate",
            )

            execute_concurrent_operations(
                manager,
                args.peripheral_id,
                args.second_peripheral_id,
                "deactivate",
            )

            print("\nConcurrent operation tests passed.")

        else:
            execute_operation(
                manager,
                args.peripheral_id,
                "activate",
            )

            execute_operation(
                manager,
                args.peripheral_id,
                "deactivate",
            )

            print("\nPeripheral operation tests passed.")

        if args.test_recovery:
            peripheral_ids = [args.peripheral_id]

            if args.second_peripheral_id is not None:
                peripheral_ids.append(
                    args.second_peripheral_id
                )

            execute_recovery_test(
                manager,
                peripheral_ids,
            )

    except BaseException:
        test_failed = True
        raise

    finally:
        print("\nStopping Peripheral Manager.")

        manager.stop()

        status = manager.get_status()

        print(status)

        if status.manager_state != ManagerState.STOPPED:
            diagnostic_message = (
                "Peripheral Manager shutdown unsuccessful: "
                f"{status.diagnostic_message}"
            )

            if test_failed:
                print(diagnostic_message)
            else:
                raise RuntimeError(diagnostic_message)


if __name__ == "__main__":
    main()
