"""Independent MAVLink communications for the Peripheral Manager."""

from __future__ import annotations

import select
import socket

from pymavlink import mavutil

from app.navproxy.peripheral.models import (
    PeripheralCommunicationConfiguration,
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

        self._connection = mavutil.mavlink_connection(
            self._configuration.connection_string,
            source_system=self._configuration.source_system,
            source_component=self._configuration.source_component,
            autoreconnect=False,
            retries=1,
        )

    def close(self) -> None:
        """Release the independent MAVLink connection."""

        connection = self._connection
        self._connection = None

        if connection is not None:
            connection.close()

    def is_open(self) -> bool:
        """Return whether a transport connection is established."""

        return self._connection is not None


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


    def is_target_system_message(
        self,
        message: mavutil.mavlink.MAVLink_message,
    ) -> bool:
        """Determine whether a message originates from the target aircraft."""

        if self._target_system is None:
            return False

        return message.get_srcSystem() == self._target_system


