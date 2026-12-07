"""Reliable transport writes for peripheral communications."""

from __future__ import annotations

import socket


class PeripheralTransportUnavailableError(ConnectionError):
    """Raised when transmission cannot be attempted."""


class PeripheralTransmissionUncertainError(ConnectionError):
    """Raised when a transmission outcome cannot be established."""


class PeripheralTransportWriter:
    """Provide controlled writes to an independent MAVLink transport."""

    def __init__(self, connection) -> None:
        self._connection = connection

    def write(self, buffer: bytes) -> int:
        """Write a complete MAVLink packet without automatic retry."""

        port = getattr(
            self._connection,
            "port",
            None,
        )

        if (
            not isinstance(port, socket.socket)
            or port.fileno() < 0
            or port.type != socket.SOCK_STREAM
        ):
            raise PeripheralTransportUnavailableError(
                "Peripheral TCP transport is unavailable."
            )

        if port.gettimeout() != 0.0:
            raise PeripheralTransportUnavailableError(
                "Peripheral TCP transport is not nonblocking."
            )

        try:
            bytes_written = port.send(buffer)

        except OSError as exc:
            raise PeripheralTransmissionUncertainError(
                f"Peripheral transport write failed: {exc}"
            ) from exc

        if bytes_written != len(buffer):
            raise PeripheralTransmissionUncertainError(
                "Incomplete peripheral transport write: "
                f"{bytes_written} of {len(buffer)} bytes."
            )

        return bytes_written


