from enum import StrEnum


class ControlErrorCode(StrEnum):
    DISCONNECTED = "device_disconnected"
    FIRMWARE_NOT_READY = "firmware_not_ready"
    STALE_TELEMETRY = "stale_telemetry"
    INVALID_TELEMETRY = "invalid_telemetry"
    CONTROL_DISABLED = "machine_control_disabled"
    INVALID_STATE = "invalid_machine_state"
    INVALID_COMMAND = "invalid_command"
    CONCURRENT_OPERATION = "concurrent_operation"
    UNVALIDATED_HARDWARE = "unvalidated_hardware"
    UNSAFE_CONDITIONS = "unsafe_conditions"
    UNKNOWN_OUTCOME = "unknown_operation_outcome"
    HOMING_FAILED = "homing_failed"
    HOMING_TIMEOUT = "homing_timeout"
    MOONRAKER_COMMUNICATION = "moonraker_communication_failure"
    OPERATION_NOT_FOUND = "operation_not_found"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    INHIBIT_UNAVAILABLE = "homing_inhibit_unavailable"
    RACK_NOT_FOUND = "rack_not_found"
    RACK_UNTAUGHT = "rack_not_taught"
    RACK_REVISION_CONFLICT = "rack_revision_conflict"
    RACK_STORAGE_UNAVAILABLE = "rack_storage_unavailable"
    TIP_INVENTORY_CONFLICT = "tip_inventory_conflict"
    TIP_INVENTORY_UNAVAILABLE = "tip_inventory_unavailable"
    TIP_ATTACHMENT_CONFLICT = "tip_attachment_conflict"
    AUTOMATION_CONFLICT = "automation_conflict"
    AUTOMATION_STORAGE_UNAVAILABLE = "automation_storage_unavailable"


class ControlError(Exception):
    def __init__(self, code: ControlErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


class MotionStopRequested(Exception):
    """An automation stop was observed at a verified command boundary."""
