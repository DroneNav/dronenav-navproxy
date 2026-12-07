"""Independent MAVLink communications for the Peripheral Manager."""

from __future__ import annotations

import select
import socket

from importlib import import_module
from typing import Any

from pymavlink import mavutil

from app.navproxy.peripheral.models import (
    PeripheralCommunicationConfiguration,
)

from app.navproxy.peripheral.transport_writer import (
    PeripheralTransportWriter,
    PeripheralTransportUnavailableError,
)


def resolve_peripheral_dialect():
    """Resolve the MAVLink 2.0 dialect without changing global state."""

    return import_module(
        f"pymavlink.dialects.v20.{mavutil.current_dialect}"
    )


class PeripheralCommunication:
    """Manage an independent MAVLink connection."""

    def __init__(
        self,
        configuration: PeripheralCommunicationConfiguration,
    ) -> None:
        self._configuration = configuration
        self._connection: mavutil.mavfile | None = None
        self._target_system: int | None = None
        self._target_component: int | None = None

    def open(self) -> None:
        """Establish the independent MAVLink transport."""

        if self._connection is not None:
            raise RuntimeError(
                "Peripheral communication is already open."
            )

        dialect = resolve_peripheral_dialect()

        connection = mavutil.mavlink_connection(
            self._configuration.connection_string,
            source_system=self._configuration.source_system,
            source_component=self._configuration.source_component,
            autoreconnect=False,
            retries=1,
        )

        try:
            connection.mav = dialect.MAVLink(
                PeripheralTransportWriter(connection),
                srcSystem=self._configuration.source_system,
                srcComponent=self._configuration.source_component,
            )

            connection.mav.robust_parsing = (
                connection.robust_parsing
            )

            connection.WIRE_PROTOCOL_VERSION = (
                dialect.WIRE_PROTOCOL_VERSION
            )

            connection.first_byte = False

        except Exception:
            try:
                connection.close()
            except OSError:
                pass

            raise

        self._connection = connection


    def close(self) -> None:
        """Release the independent MAVLink connection."""

        connection = self._connection
        self._connection = None

        if connection is not None:
            connection.close()

    def is_open(self) -> bool:
        """Return whether a transport connection is established."""

        return self._connection is not None

    def transmit_command(
        self,
        native_command: dict[str, Any],
    ) -> None:
        """Transmit a prepared native MAVLink command."""

        if self._connection is None:
            raise PeripheralTransportUnavailableError(
                "Peripheral communication is not open."
            )

        if self._connection.WIRE_PROTOCOL_VERSION != "2.0":
            raise PeripheralTransportUnavailableError(
                "Peripheral transmission requires MAVLink 2."
            )

        if native_command.get("message") != "COMMAND_LONG":
            raise ValueError(
                "Unsupported native peripheral command message."
            )

        self._connection.mav.command_long_send(
            target_system=native_command["target_system"],
            target_component=native_command["target_component"],
            command=native_command["command"],
            confirmation=native_command["confirmation"],
            param1=native_command["param1"],
            param2=native_command["param2"],
            param3=native_command["param3"],
            param4=native_command["param4"],
            param5=native_command["param5"],
            param6=native_command["param6"],
            param7=native_command["param7"],
        )

    def receive_message(self) -> mavutil.mavlink.MAVLink_message | None:
        """Receive the next available MAVLink message without blocking."""

        if self._connection is None:
            return None

        return self._connection.recv_match(
            blocking=False,
        )

    def connection_closed(self) -> bool:
        """Detect whether the communications transport has closed."""

        if self._connection is None:
            return True

        port = getattr(
            self._connection,
            "port",
            None,
        )

        if not isinstance(port, socket.socket):
            return False

        try:
            readable, _, _ = select.select(
                [port],
                [],
                [],
                0,
            )

            if not readable:
                return False

            data = port.recv(
                1,
                socket.MSG_PEEK,
            )

        except BlockingIOError:
            return False

        except (OSError, ValueError):
            return True

        return data == b""


    def is_flight_controller_heartbeat(
        self,
        message: mavutil.mavlink.MAVLink_message,
    ) -> bool:
        """Identify a heartbeat originating from a flight controller."""

        if message.get_type() != "HEARTBEAT":
            return False

        return (
            message.autopilot
            != mavutil.mavlink.MAV_AUTOPILOT_INVALID
            and message.get_srcComponent()
            == mavutil.mavlink.MAV_COMP_ID_AUTOPILOT1
        )


    def accept_heartbeat(
        self,
        message: mavutil.mavlink.MAVLink_message,
    ) -> bool:
        """Accept a heartbeat from the identified flight controller."""

        if not self.is_flight_controller_heartbeat(message):
            return False

        source_system = message.get_srcSystem()
        source_component = message.get_srcComponent()

        if self._target_system is None:
            self._target_system = source_system
            self._target_component = source_component

        return (
            source_system == self._target_system
            and source_component == self._target_component
        )

    def get_target_identity(self) -> tuple[int, int] | None:
        """Return the established flight controller identity."""

        if (
            self._target_system is None
            or self._target_component is None
        ):
            return None

        return (
            self._target_system,
            self._target_component,
        )

    def is_target_system_message(
        self,
        message: mavutil.mavlink.MAVLink_message,
    ) -> bool:
        """Determine whether a message originates from the target aircraft."""

        if self._target_system is None:
            return False

        return message.get_srcSystem() == self._target_system


