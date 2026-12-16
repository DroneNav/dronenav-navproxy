from math import isfinite
from typing import Any


def validate_mission_sequence(
    value: Any,
    name: str,
) -> None:
    if type(value) is not int or not 0 <= value <= 65535:
        raise ValueError(
            f"Invalid Mission Stage {name}."
        )


def validate_numeric_parameter(
    value: Any,
    name: str,
) -> None:
    if type(value) not in (int, float) or not isfinite(value):
        raise ValueError(
            f"Invalid Mission Stage parameter: {name}."
        )


def validate_stage_parameters(
    stage: dict[str, Any],
    definition: dict[str, Any],
) -> None:
    """Validate compiler-generated Mission Stage parameters."""

    validate_mission_sequence(
        stage.get("mission_sequence"),
        "mission_sequence",
    )

    parameters = stage.get("parameters", {})

    if not isinstance(parameters, dict):
        raise ValueError(
            "Invalid Mission Stage parameters."
        )

    for operation in definition["sequence"]:
        if operation["type"] != "flight":
            continue

        operation_name = operation["operation"]

        if operation_name == "establish_hover":
            hold_position = parameters.get("hold_position")

            if not isinstance(hold_position, dict):
                raise ValueError(
                    "Mission Stage requires a hold position."
                )

            for name in (
                "latitude",
                "longitude",
                "altitude_meters",
            ):
                validate_numeric_parameter(
                    hold_position.get(name),
                    name,
                )

            if not -90 <= hold_position["latitude"] <= 90:
                raise ValueError(
                    "Invalid hold position latitude."
                )

            if not -180 <= hold_position["longitude"] <= 180:
                raise ValueError(
                    "Invalid hold position longitude."
                )

        elif operation_name == "resume_mission":
            validate_mission_sequence(
                parameters.get("resume_sequence"),
                "resume_sequence",
            )

            if (
                parameters["resume_sequence"]
                == stage["mission_sequence"]
            ):
                raise ValueError(
                    "Resume sequence cannot equal hold sequence."
                )

