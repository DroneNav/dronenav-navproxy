"""Detect abnormal aircraft ground termination."""

from datetime import datetime
from math import isfinite


CRASH_MAXIMUM_AGL_FT = 2.0
CRASH_MAXIMUM_GROUND_SPEED_FT_S = 0.5
CRASH_CONFIRMATION_SECONDS = 2.0


class AircraftCrashDetected(RuntimeError):
    """An abnormal aircraft ground termination was detected."""


class CrashDetector:
    """Detect ground termination following an altitude violation."""

    def __init__(self):
        self.below_minimum_observed = False
        self.ground_condition_since = None

    def reset(self):
        self.below_minimum_observed = False
        self.ground_condition_since = None

    def observe(
        self,
        observed_at: datetime,
        altitude_agl_ft: float,
        ground_speed_ft_s: float | None,
        minimum_agl_ft: float,
    ) -> bool:

        if not isfinite(altitude_agl_ft):
            self.reset()
            return False

        if altitude_agl_ft >= minimum_agl_ft:
            self.reset()
            return False

        self.below_minimum_observed = True

        if (
            ground_speed_ft_s is None
            or not isfinite(ground_speed_ft_s)
            or not self.below_minimum_observed
            or abs(altitude_agl_ft) > CRASH_MAXIMUM_AGL_FT
            or not (
                0 <= ground_speed_ft_s
                < CRASH_MAXIMUM_GROUND_SPEED_FT_S
            )
        ):
            self.ground_condition_since = None
            return False

        if self.ground_condition_since is None:
            self.ground_condition_since = observed_at
            return False

        elapsed_seconds = (
            observed_at - self.ground_condition_since
        ).total_seconds()

        if elapsed_seconds < 0:
            self.ground_condition_since = observed_at
            return False

        return elapsed_seconds >= CRASH_CONFIRMATION_SECONDS


