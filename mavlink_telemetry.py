from __future__ import annotations

import time
import math
import select
import socket

from typing import Callable, Iterator

from pymavlink import mavutil

from datetime import datetime, timezone

from app.navproxy.simulator import TelemetryReading

from app.config.constants import (
    HEARTBEAT_LOSS_TIMEOUT_SECONDS,
    HEARTBEAT_RECOVERY_WINDOW_SECONDS,
)

from app.navproxy.fc_adapters.ardupilot import (
    battery_percent_from_sys_status,
    is_flight_controller_heartbeat,
    navigation_health_from_gps,
    vehicle_health_from_sys_status,
)


class HeartbeatRecoveryExpired(RuntimeError):
    """Raised when flight-controller heartbeat does not recover in time."""


def request_message_interval(
    connection: mavutil.mavfile,
    *,
    message_id: int,
    frequency_hz: float,
) -> None:
    """Request a MAVLink message at a specific frequency."""

    interval_us = int(
        1_000_000 / frequency_hz
    )

    connection.mav.command_long_send(
        connection.target_system,
        connection.target_component,
        mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL,
        0,
        message_id,
        interval_us,
        0,
        0,
        0,
        0,
        0,
    )


def request_ground_speed(
    connection: mavutil.mavfile,
    speed_m_s: float,
) -> None:
    """Request a ground-speed change during AUTO flight."""

    connection.mav.command_long_send(
        connection.target_system,
        connection.target_component,
        mavutil.mavlink.MAV_CMD_DO_CHANGE_SPEED,
        0,
        1,          # Ground speed
        speed_m_s,  # Meters per second
        -1,         # No throttle change
        0,
        0,
        0,
        0,
    )


def request_flight_mode(
    connection: mavutil.mavfile,
    mode_name: str,
) -> None:
    """Request a flight-mode change without reading MAVLink messages."""

    mode_mapping = connection.mode_mapping()

    if mode_name not in mode_mapping:
        raise ValueError(
            f"Flight controller does not support mode '{mode_name}'."
        )

    connection.set_mode(mode_mapping[mode_name])


def request_guided_position(
    connection: mavutil.mavfile,
    *,
    longitude: float,
    latitude: float,
    altitude_msl_m: float,
) -> None:
    """Command an ArduPilot GUIDED destination using MSL altitude."""

    connection.mav.set_position_target_global_int_send(
        0,
        connection.target_system,
        connection.target_component,
        mavutil.mavlink.MAV_FRAME_GLOBAL_INT,
        0x0DF8,  # Position only; ignore velocity, acceleration, yaw.
        int(latitude * 1e7),
        int(longitude * 1e7),
        altitude_msl_m,
        0, 0, 0,
        0, 0, 0,
        0, 0,
    )


class MavlinkTelemetrySource:
    """Produce normalized NAVProxy telemetry from a MAVLink flight controller."""

    def __init__(
        self,
        connection: mavutil.mavfile,
        connection_string: str,
        connection_status_callback: Callable[[str, str], None] | None = None,
    ) -> None:
        self.connection = connection
        self.connection_string = connection_string
        self.just_reconnected = False
        self.connection_status_callback = connection_status_callback

        request_message_interval(
            connection,
            message_id=mavutil.mavlink.MAVLINK_MSG_ID_GLOBAL_POSITION_INT,
            frequency_hz=5.0,
        )

        request_message_interval(
            connection,
            message_id=mavutil.mavlink.MAVLINK_MSG_ID_ATTITUDE,
            frequency_hz=5.0,
        )

        request_message_interval(
            connection,
            message_id=mavutil.mavlink.MAVLINK_MSG_ID_MISSION_CURRENT,
            frequency_hz=2.0,
        )

        request_message_interval(
            connection,
            message_id=mavutil.mavlink.MAVLINK_MSG_ID_SYS_STATUS,
            frequency_hz=1.0,
        )

        request_message_interval(
            connection,
            message_id=mavutil.mavlink.MAVLINK_MSG_ID_GPS_RAW_INT,
            frequency_hz=1.0,
        )


    def notify_connection_status(
        self,
        status: str,
        message: str,
    ) -> None:
        """Notify the caller of a significant connection event."""

        if self.connection_status_callback is not None:
            self.connection_status_callback(status, message)


    def reconnect(self) -> bool:
        """Attempt to reestablish the MAVLink connection."""

        try:
            connection = mavutil.mavlink_connection(
                self.connection_string,
                autoreconnect=False,
            )

            heartbeat = connection.wait_heartbeat(
                timeout=1.0,
            )

            if heartbeat is None:
                connection.close()
                return False

            self.connection = connection
            self.just_reconnected = True

            request_message_interval(
                connection,
                message_id=mavutil.mavlink.MAVLINK_MSG_ID_GLOBAL_POSITION_INT,
                frequency_hz=5.0,
            )

            request_message_interval(
                connection,
                message_id=mavutil.mavlink.MAVLINK_MSG_ID_ATTITUDE,
                frequency_hz=5.0,
            )

            request_message_interval(
                connection,
                message_id=mavutil.mavlink.MAVLINK_MSG_ID_MISSION_CURRENT,
                frequency_hz=2.0,
            )

            request_message_interval(
                connection,
                message_id=mavutil.mavlink.MAVLINK_MSG_ID_SYS_STATUS,
                frequency_hz=1.0,
            )

            request_message_interval(
                connection,
                message_id=mavutil.mavlink.MAVLINK_MSG_ID_GPS_RAW_INT,
                frequency_hz=1.0,
            )

            return True

        except (ConnectionError, OSError):
            return False


    def consume_reconnect_flag(self) -> bool:
        """Return and clear the one-time reconnect indicator."""

        reconnected = self.just_reconnected
        self.just_reconnected = False

        return reconnected


    def reconnect_pending(self) -> bool:
        """Return whether post-reconnect mission resynchronization is pending."""

        return self.just_reconnected


    def connection_closed(self) -> bool:
        """Return True when the MAVLink TCP peer has closed the connection."""

        port = getattr(
            self.connection,
            "port",
            None,
        )

        if not isinstance(port, socket.socket):
            return False

        readable, _, _ = select.select(
            [port],
            [],
            [],
            0,
        )

        if not readable:
            return False

        try:
            data = port.recv(
                1,
                socket.MSG_PEEK,
            )
        except BlockingIOError:
            return False
        except OSError:
            return True

        return data == b""


    def iter_telemetry(self) -> Iterator[TelemetryReading]:
        """Yield normalized telemetry readings from the flight controller."""

        armed = False
        flight_mode: str | None = None
        mission_sequence: int | None = None
        last_heartbeat_at = time.monotonic()
        heartbeat_lost_at: float | None = None
        battery_percent: float | None = None
        gps_fix_type: int | None = None
        gps_satellites_visible: int | None = None
        gps_eph: int | None = None
        gps_epv: int | None = None
        navigation_health: str | None = None
        vehicle_health: str | None = None
        roll_degrees: float | None = None
        pitch_degrees: float | None = None
        yaw_degrees: float | None = None
        last_attitude_at: float | None = None

        while True:
            if heartbeat_lost_at is not None:
                if self.reconnect():
                    last_heartbeat_at = time.monotonic()
                    heartbeat_lost_at = None
                    mission_sequence = None
                    battery_percent = None
                    navigation_health = None
                    vehicle_health = None
                    roll_degrees = None
                    pitch_degrees = None
                    yaw_degrees = None
                    last_attitude_at = None

                    self.notify_connection_status(
                        "completed",
                        "MAVLink connection successfully reestablished.",
                    )

                    continue

                recovery_age = (
                    time.monotonic()
                    - heartbeat_lost_at
                )

                if recovery_age >= HEARTBEAT_RECOVERY_WINDOW_SECONDS:
                    self.notify_connection_status(
                        "failed",
                        "Flight-controller heartbeat recovery window expired.",
                    )

                    raise HeartbeatRecoveryExpired(
                        "Flight-controller heartbeat recovery window expired."
                    )

                time.sleep(1.0)
                continue

            if self.connection_closed():
                heartbeat_lost_at = time.monotonic()

                self.notify_connection_status(
                    "waiting",
                    "MAVLink connection closed. Attempting reconnection.",
                )

                continue

            try:
                message = self.connection.recv_match(
                    type=[
                        "HEARTBEAT",
                        "GLOBAL_POSITION_INT",
                        "MISSION_CURRENT",
                        "SYS_STATUS",
                        "GPS_RAW_INT",
                        "ATTITUDE",
                    ],
                    blocking=False,
                )

            except (ConnectionError, OSError) as error:
                message = None

                if heartbeat_lost_at is None:
                    heartbeat_lost_at = time.monotonic()

                    self.notify_connection_status(
                        "waiting",
                        f"MAVLink connection read failed: {error}. "
                        "Attempting reconnection.",
                    )

            heartbeat_age = (
                time.monotonic()
                - last_heartbeat_at
            )

            if (
                heartbeat_age >= HEARTBEAT_LOSS_TIMEOUT_SECONDS
                and heartbeat_lost_at is None
            ):
                heartbeat_lost_at = time.monotonic()

                self.notify_connection_status(
                    "waiting",
                    "Flight-controller heartbeat lost. Attempting reconnection.",
                )

                continue

            if message is None:
                time.sleep(0.1)
                continue

            message_type = message.get_type()

            if message_type == "ATTITUDE":
                roll_degrees = math.degrees(float(message.roll))
                pitch_degrees = math.degrees(float(message.pitch))
                yaw_degrees = math.degrees(float(message.yaw))
                last_attitude_at = time.monotonic()
                continue

            if message_type == "HEARTBEAT":
                if not is_flight_controller_heartbeat(
                    message,
                    target_system=self.connection.target_system,
                ):
                    continue

                last_heartbeat_at = time.monotonic()
                heartbeat_lost_at = None
                armed = bool(
                    int(message.base_mode)
                    & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED
                )
                flight_mode = mavutil.mode_string_v10(message)
                continue

            if message_type == "MISSION_CURRENT":
                mission_sequence = int(message.seq)
                continue

            if message_type == "SYS_STATUS":
                battery_percent = battery_percent_from_sys_status(
                    message
                )
                vehicle_health = vehicle_health_from_sys_status(
                    message
                )
                continue

            if message_type == "GPS_RAW_INT":
                gps_fix_type = int(message.fix_type)
                gps_satellites_visible = int(message.satellites_visible)
                gps_eph = int(message.eph)
                gps_epv = int(message.epv)

                navigation_health = navigation_health_from_gps(
                    fix_type=gps_fix_type,
                    satellites_visible=gps_satellites_visible,
                    eph=gps_eph,
                    epv=gps_epv,
                )

                continue

            if message_type != "GLOBAL_POSITION_INT":
                continue

            attitude_is_fresh = (
                last_attitude_at is not None
                and time.monotonic() - last_attitude_at <= 2.0
            )

            yield TelemetryReading(
                ground_speed_ft_s=(
                    math.hypot(
                        float(message.vx),
                        float(message.vy),
                    ) / 100.0 / 0.3048
                ),
                observed_at=datetime.now(timezone.utc),
                latitude=int(message.lat) / 10_000_000,
                longitude=int(message.lon) / 10_000_000,
                relative_altitude_ft=(
                    float(message.relative_alt) / 1000.0 / 0.3048
                ),
                absolute_altitude_ft=(
                    float(message.alt) / 1000.0 / 0.3048
                ),
                armed=armed,
                heartbeat_active=True,
                mission_sequence=mission_sequence,
                battery_percent=battery_percent,
                navigation_health=navigation_health,
                vehicle_health=vehicle_health,
                flight_mode=flight_mode,
                roll_degrees=(
                    roll_degrees if attitude_is_fresh else None
                ),
                pitch_degrees=(
                    pitch_degrees if attitude_is_fresh else None
                ),
                yaw_degrees=(
                    yaw_degrees if attitude_is_fresh else None
                ),
            )

