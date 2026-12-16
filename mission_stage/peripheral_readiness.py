import time

from ..peripheral.manager import PeripheralManager
from ..peripheral.peripheral_constants import ManagerState


INITIALIZATION_TIMEOUT_SECONDS = 10.0
INITIALIZATION_POLL_INTERVAL_SECONDS = 0.1


def wait_for_peripheral_manager(
    peripheral_manager: PeripheralManager,
) -> None:
    """Wait for Peripheral Manager initialization."""

    deadline = time.monotonic() + INITIALIZATION_TIMEOUT_SECONDS

    while True:
        status = peripheral_manager.get_status()

        if status.manager_state == ManagerState.RUNNING:
            return

        if status.manager_state not in (
            ManagerState.INITIALIZED,
            ManagerState.STARTING,
        ):
            raise RuntimeError(
                "Peripheral Manager initialization failed: "
                f"{status.manager_state.value}. "
                f"{status.diagnostic_message or ''}"
            )

        remaining = deadline - time.monotonic()

        if remaining <= 0:
            raise RuntimeError(
                "Peripheral Manager initialization timed out."
            )

        time.sleep(
            min(INITIALIZATION_POLL_INTERVAL_SECONDS, remaining)
        )
