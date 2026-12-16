from pathlib import Path
from typing import Any

import yaml


DEFINITIONS_DIRECTORY = Path(__file__).parent / "definitions"


def load_stage_definition(
    stage_name: str,
) -> dict[str, Any]:
    """Load and validate a Mission Stage definition."""

    if not stage_name.isidentifier():
        raise ValueError("Invalid Mission Stage name.")

    path = DEFINITIONS_DIRECTORY / f"{stage_name}.yaml"

    with path.open("r", encoding="utf-8") as stream:
        definition = yaml.safe_load(stream)

    if not isinstance(definition, dict):
        raise ValueError(
            "Mission Stage definition must be a mapping."
        )

    if definition.get("mission_stage") != stage_name:
        raise ValueError(
            "Mission Stage name does not match definition."
        )

    sequence = definition.get("sequence")

    if not isinstance(sequence, list) or not sequence:
        raise ValueError(
            "Mission Stage requires a nonempty operation sequence."
        )

    for index, operation in enumerate(sequence):
        if not isinstance(operation, dict):
            raise ValueError(
                f"Invalid operation at index {index}."
            )

        if operation.get("type") not in ("flight", "peripheral"):
            raise ValueError(
                f"Invalid operation type at index {index}."
            )

        if operation["type"] == "peripheral":
            peripheral = operation.get("peripheral")

            if (
                not isinstance(peripheral, str)
                or not peripheral.isidentifier()
            ):
                raise ValueError(
                    f"Invalid peripheral identifier at index {index}."
                )

        elif "peripheral" in operation:
            raise ValueError(
                f"Flight Operation cannot specify a peripheral at index {index}."
            )

        operation_name = operation.get("operation")

        if (
            not isinstance(operation_name, str)
            or not operation_name.strip()
        ):
            raise ValueError(
                f"Invalid operation name at index {index}."
            )

        parameters = operation.get("parameters", {})

        if not isinstance(parameters, dict):
            raise ValueError(
                f"Invalid operation parameters at index {index}."
            )

    return definition


