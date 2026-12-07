"""Regression tests for reliable peripheral transport writes."""

import socket
import unittest

from unittest.mock import Mock

from app.navproxy.peripheral.transport_writer import (
    PeripheralTransportWriter,
    PeripheralTransportUnavailableError,
    PeripheralTransmissionUncertainError,
)


class TransportWriterRegressionTests(unittest.TestCase):

    def setUp(self):
        self.connection = Mock()

        self.port = Mock(spec=socket.socket)
        self.port.type = socket.SOCK_STREAM
        self.port.fileno.return_value = 10
        self.port.gettimeout.return_value = 0.0

        self.connection.port = self.port

        self.writer = PeripheralTransportWriter(
            self.connection
        )

        self.packet = b"test-mavlink-packet"

        self.port.send.return_value = len(self.packet)

    def test_complete_write(self):
        result = self.writer.write(self.packet)

        self.assertEqual(result, len(self.packet))
        self.port.send.assert_called_once_with(self.packet)

    def test_missing_socket(self):
        self.connection.port = None

        with self.assertRaises(
            PeripheralTransportUnavailableError
        ):
            self.writer.write(self.packet)

        self.port.send.assert_not_called()

    def test_unsupported_transport(self):
        self.connection.port = object()

        with self.assertRaises(
            PeripheralTransportUnavailableError
        ):
            self.writer.write(self.packet)

        self.port.send.assert_not_called()

    def test_datagram_socket_rejected(self):
        self.port.type = socket.SOCK_DGRAM

        with self.assertRaises(
            PeripheralTransportUnavailableError
        ):
            self.writer.write(self.packet)

        self.port.send.assert_not_called()


    def test_closed_socket(self):
        self.port.fileno.return_value = -1

        with self.assertRaises(
            PeripheralTransportUnavailableError
        ):
            self.writer.write(self.packet)

        self.port.send.assert_not_called()

    def test_blocking_socket(self):
        self.port.gettimeout.return_value = None

        with self.assertRaises(
            PeripheralTransportUnavailableError
        ):
            self.writer.write(self.packet)

        self.port.send.assert_not_called()

    def test_socket_with_timeout(self):
        self.port.gettimeout.return_value = 1.0

        with self.assertRaises(
            PeripheralTransportUnavailableError
        ):
            self.writer.write(self.packet)

        self.port.send.assert_not_called()

    def test_partial_write(self):
        self.port.send.return_value = 5

        with self.assertRaises(
            PeripheralTransmissionUncertainError
        ):
            self.writer.write(self.packet)

        self.port.send.assert_called_once_with(self.packet)

    def test_zero_byte_write(self):
        self.port.send.return_value = 0

        with self.assertRaises(
            PeripheralTransmissionUncertainError
        ):
            self.writer.write(self.packet)

        self.port.send.assert_called_once_with(self.packet)

    def test_socket_write_failure(self):
        self.port.send.side_effect = OSError(
            "Connection lost"
        )

        with self.assertRaises(
            PeripheralTransmissionUncertainError
        ):
            self.writer.write(self.packet)

        self.port.send.assert_called_once_with(self.packet)

    def test_socket_would_block(self):
        self.port.send.side_effect = BlockingIOError(
            "Transport temporarily unavailable"
        )

        with self.assertRaises(
            PeripheralTransmissionUncertainError
        ):
            self.writer.write(self.packet)

        self.port.send.assert_called_once_with(self.packet)

    def test_no_automatic_recovery(self):
        self.port.send.side_effect = OSError(
            "Connection lost"
        )

        with self.assertRaises(
            PeripheralTransmissionUncertainError
        ):
            self.writer.write(self.packet)

        self.port.send.assert_called_once_with(self.packet)
        self.port.close.assert_not_called()
        self.connection.close.assert_not_called()
        self.connection.reconnect.assert_not_called()


if __name__ == "__main__":
    unittest.main()


