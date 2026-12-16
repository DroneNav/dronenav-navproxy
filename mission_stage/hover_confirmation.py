from math import isfinite

from ..energy_health import FEET_PER_METER, distance_ft
from ..simulator import TelemetryReading


HORIZONTAL_TOLERANCE_FT = 3.0
VERTICAL_TOLERANCE_FT = 3.0
MAXIMUM_GROUND_SPEED_FT_S = 0.5
CONFIRMATION_SECONDS = 2.0


class HoverConfirmation:
    """Confirm sustained hover at a designated position."""

    def __init__(self) -> None:
        self.conforming_since = None

    def reset(self) -> None:
        self.conforming_since = None

    def evaluate(
        self,
        telemetry: TelemetryReading,
        normalized_sequence: int | None,
        hold_sequence: int,
        hold_parameters: dict,
    ) -> bool:
        if (
            not telemetry.armed
            or not telemetry.heartbeat_active
            or telemetry.flight_mode != "AUTO"
            or normalized_sequence != hold_sequence
            or telemetry.absolute_altitude_ft is None
            or telemetry.ground_speed_ft_s is None
        ):
            self.reset()
            return False

        if not all(
            isfinite(value)
            for value in (
                telemetry.latitude,
                telemetry.longitude,
                telemetry.absolute_altitude_ft,
                telemetry.ground_speed_ft_s,
            )
        ):
            self.reset()
            return False

        horizontal_distance_ft = distance_ft(
            telemetry.latitude,
            telemetry.longitude,
            hold_parameters["latitude"],
            hold_parameters["longitude"],
        )

        target_altitude_ft = (
            hold_parameters["altitude_meters"]
            * FEET_PER_METER
        )

        altitude_deviation_ft = abs(
            telemetry.absolute_altitude_ft
            - target_altitude_ft
        )

        if (
            horizontal_distance_ft > HORIZONTAL_TOLERANCE_FT
            or altitude_deviation_ft > VERTICAL_TOLERANCE_FT
            or not (
                0 <= telemetry.ground_speed_ft_s
                <= MAXIMUM_GROUND_SPEED_FT_S
            )
        ):
            self.reset()
            return False

        if self.conforming_since is None:
            self.conforming_since = telemetry.observed_at
            return False

        elapsed_seconds = (
            telemetry.observed_at - self.conforming_since
        ).total_seconds()

        if elapsed_seconds < 0:
            self.reset()
            return False

        return elapsed_seconds >= CONFIRMATION_SECONDS


