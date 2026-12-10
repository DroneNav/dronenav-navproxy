"""Process-level Peripheral Manager initialization."""

from __future__ import annotations

import logging

from app.services.flight_execution_service import get_flight_by_id

from ..exceptions import NavproxyShutdown

from ..settings import (
    PERIPHERAL_CONNECTION,
    PERIPHERAL_SOURCE_SYSTEM,
    PERIPHERAL_SOURCE_COMPONENT,
)

from .manager import PeripheralManager
from .control_worker import PeripheralControlWorker
from .models import PeripheralCommunicationConfiguration


LOGGER = logging.getLogger(__name__)


def initialize_peripheral_manager(
    flight_id: str,
) -> PeripheralManager | None:
    """Initialize the Peripheral Manager for the owning Flight."""

    try:
        flight = get_flight_by_id(flight_id)

        if flight is None:
            LOGGER.error(
                "Cannot initialize Peripheral Manager: "
                "Flight %s was not found.",
                flight_id,
            )
            return None

        aircraft_id = flight.get("aircraft_id")

        if aircraft_id is None:
            LOGGER.error(
                "Cannot initialize Peripheral Manager: "
                "Flight %s has no aircraft identity.",
                flight_id,
            )
            return None

        configuration = None

        if PERIPHERAL_CONNECTION:
            configuration = PeripheralCommunicationConfiguration(
                connection_string=PERIPHERAL_CONNECTION,
                source_system=PERIPHERAL_SOURCE_SYSTEM,
                source_component=PERIPHERAL_SOURCE_COMPONENT,
            )

        return PeripheralManager(
            aircraft_id=str(aircraft_id),
            communication_configuration=configuration,
        )

    except NavproxyShutdown:
        raise

    except Exception:
        LOGGER.exception(
            "Peripheral Manager initialization failed: flight=%s",
            flight_id,
        )
        return None


def initialize_peripheral_control_worker(
    flight_execution_id: str,
    manager: PeripheralManager,
) -> PeripheralControlWorker:
    """Initialize peripheral control for the root FER."""

    return PeripheralControlWorker(
        flight_execution_id=flight_execution_id,
        manager=manager,
    )


