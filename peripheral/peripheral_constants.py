"""State and status constants for the Peripheral Manager."""

from enum import StrEnum


class ManagerState(StrEnum):
    INITIALIZED = "initialized"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class CommunicationState(StrEnum):
    NOT_REQUIRED = "not_required"
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"


class ConfigurationStatus(StrEnum):
    CONFIGURED = "configured"
    INVALID = "invalid"


class AvailabilityStatus(StrEnum):
    UNKNOWN = "unknown"
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    NOT_APPLICABLE = "not_applicable"


class VerificationStatus(StrEnum):
    UNKNOWN = "unknown"
    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    NOT_SUPPORTED = "not_supported"
    NOT_APPLICABLE = "not_applicable"


class OperationStatus(StrEnum):
    REQUESTED = "requested"
    QUEUED = "queued"
    TRANSMITTED = "transmitted"
    ACKNOWLEDGED = "acknowledged"
    RETRY_PENDING = "retry_pending"
    COMPLETED = "completed"
    REJECTED = "rejected"
    FAILED = "failed"
    INDETERMINATE = "indeterminate"
    CANCELLED = "cancelled"


