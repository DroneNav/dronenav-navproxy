"""Acknowledgment correlation for peripheral operations."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AcknowledgmentCorrelationKey:
    """Identity shared by a command and its acknowledgment."""

    target_system: int
    target_component: int
    command_id: int

def resolve_acknowledgment_key(
    message,
    *,
    source_system: int,
    source_component: int,
) -> AcknowledgmentCorrelationKey | None:
    """Resolve the correlation key of an addressed acknowledgment."""

    if message.get_type() != "COMMAND_ACK":
        return None

    message_buffer = message.get_msgbuf()

    if not message_buffer or message_buffer[0] != 0xFD:
        return None

    if (
        getattr(message, "target_system", 0) != source_system
        or getattr(message, "target_component", 0)
        != source_component
    ):
        return None

    if source_system == 0 or source_component == 0:
        return None

    return AcknowledgmentCorrelationKey(
        target_system=message.get_srcSystem(),
        target_component=message.get_srcComponent(),
        command_id=message.command,
    )



@dataclass(frozen=True, slots=True)
class AcknowledgmentCorrelationOwner:
    """Ownership of an outstanding acknowledgment correlation."""

    operation_id: str
    quarantined: bool = False


class AcknowledgmentCorrelationRegistry:
    """Manage acknowledgment ownership and quarantine."""

    def __init__(self) -> None:
        self._owners: dict[
            AcknowledgmentCorrelationKey,
            AcknowledgmentCorrelationOwner,
        ] = {}

    def get_owner(
        self,
        key: AcknowledgmentCorrelationKey,
    ) -> AcknowledgmentCorrelationOwner | None:
        """Return the current correlation owner."""

        return self._owners.get(key)

    def acquire(
        self,
        key: AcknowledgmentCorrelationKey,
        operation_id: str,
    ) -> bool:
        """Acquire an unoccupied correlation key."""

        if key in self._owners:
            return False

        self._owners[key] = AcknowledgmentCorrelationOwner(
            operation_id=operation_id,
        )

        return True

    def release(
        self,
        key: AcknowledgmentCorrelationKey,
        operation_id: str,
    ) -> bool:
        """Release normal ownership following resolution."""

        owner = self._owners.get(key)

        if (
            owner is None
            or owner.operation_id != operation_id
            or owner.quarantined
        ):
            return False

        del self._owners[key]

        return True

    def quarantine(
        self,
        key: AcknowledgmentCorrelationKey,
        operation_id: str,
    ) -> bool:
        """Quarantine a key while retaining original ownership."""

        owner = self._owners.get(key)

        if (
            owner is None
            or owner.operation_id != operation_id
        ):
            return False

        self._owners[key] = AcknowledgmentCorrelationOwner(
            operation_id=operation_id,
            quarantined=True,
        )

        return True

    def is_quarantined(
        self,
        key: AcknowledgmentCorrelationKey,
    ) -> bool:
        """Determine whether a correlation key is quarantined."""

        owner = self._owners.get(key)

        return owner is not None and owner.quarantined


