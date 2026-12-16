from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from app.devices.commands import (
    Command,
    HomeAll,
    HomeAxes,
    MoveAbsolute,
    MoveRelative,
    MoveToSafeHeight,
    MoveToStation,
)
from app.devices.errors import ControlError, ControlErrorCode
from app.devices.state import MachineState, observed_state
from app.devices.status import AXES, Axis, DeviceStatus, Position


class TravelLimits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    minimum: Position
    maximum: Position

    @model_validator(mode="after")
    def check_limits(self) -> Self:
        low, high = self.minimum, self.maximum
        if low.x >= high.x or low.y >= high.y or low.z >= high.z:
            raise ValueError("Each minimum coordinate must be below its maximum")
        return self

    def contains(self, point: Position) -> bool:
        low, high = self.minimum, self.maximum
        return (
            low.x <= point.x <= high.x and low.y <= point.y <= high.y and low.z <= point.z <= high.z
        )


@dataclass(frozen=True)
class Station:
    name: str
    position: Position


@dataclass(frozen=True)
class ValidatedHardware:
    limits: TravelLimits | None = None
    safe_travel_height: float | None = None
    homing_procedures: frozenset[frozenset[Axis]] = frozenset()
    stations: tuple[Station, ...] = ()


@dataclass(frozen=True)
class SafetyEvidence:
    hardware: ValidatedHardware | None = None
    physical_conditions_safe: bool | None = None
    path_is_clear: Callable[[Position, Position], bool | None] | None = None


@dataclass(frozen=True)
class OperationPlan:
    target: Position | None = None
    homing_axes: frozenset[Axis] = frozenset()


def telemetry_is_fresh(status: DeviceStatus, *, now: datetime, max_age: timedelta) -> bool:
    if status.observed_at.utcoffset() is None or now.utcoffset() is None:
        return False
    return timedelta(0) <= now - status.observed_at <= max_age


def require_simulation_authorization(mode: str, *, authorized: bool) -> None:
    if mode != "simulation" or not authorized:
        raise ControlError(
            ControlErrorCode.CONTROL_DISABLED,
            "Command handling requires explicit authorization in simulation mode.",
        )


def validate_ready_telemetry(
    status: DeviceStatus, *, fresh: bool, mode: Literal["live", "simulation"] = "simulation"
) -> None:
    if not status.connected:
        raise ControlError(ControlErrorCode.DISCONNECTED, "P1 telemetry is unavailable.")
    if not fresh:
        raise ControlError(ControlErrorCode.STALE_TELEMETRY, "P1 telemetry is stale or undated.")
    if status.firmware_state != "ready":
        raise ControlError(ControlErrorCode.FIRMWARE_NOT_READY, "P1 firmware is not ready.")
    if status.mode != mode:
        raise ControlError(ControlErrorCode.CONTROL_DISABLED, "P1 telemetry mode does not match.")


def validate_telemetry(
    status: DeviceStatus, *, fresh: bool, mode: Literal["live", "simulation"] = "simulation"
) -> None:
    validate_ready_telemetry(status, fresh=fresh, mode=mode)
    if observed_state(status, fresh=fresh) == MachineState.NOT_READY:
        raise ControlError(
            ControlErrorCode.INVALID_STATE, "P1 position or standby state is unconfirmed."
        )


def validate_operation(
    command: Command,
    status: DeviceStatus,
    *,
    state: MachineState,
    fresh: bool,
    evidence: SafetyEvidence,
) -> OperationPlan:
    validate_telemetry(status, fresh=fresh)
    if state not in {MachineState.IDLE, MachineState.UNHOMED}:
        raise ControlError(
            ControlErrorCode.INVALID_STATE, f"P1 cannot start an operation while {state.value}."
        )

    homing = isinstance(command, (HomeAll, HomeAxes))
    if not homing and (state != MachineState.IDLE or not AXES.issubset(status.homed_axes)):
        raise ControlError(
            ControlErrorCode.INVALID_STATE, "This operation requires X, Y and Z homed."
        )

    hardware = evidence.hardware
    if hardware is None:
        raise ControlError(ControlErrorCode.UNVALIDATED_HARDWARE, "P1 hardware is unvalidated.")

    if homing:
        axes = frozenset(command.axes) if isinstance(command, HomeAxes) else AXES
        if axes not in hardware.homing_procedures:
            raise ControlError(
                ControlErrorCode.UNVALIDATED_HARDWARE,
                "The homing procedure for the requested axes is unvalidated.",
            )
        require_physical_safety(evidence.physical_conditions_safe)
        return OperationPlan(homing_axes=axes)

    if not isinstance(command, (MoveAbsolute, MoveRelative, MoveToSafeHeight, MoveToStation)):
        raise ControlError(
            ControlErrorCode.UNVALIDATED_HARDWARE, "This operation has no validated procedure."
        )

    start = status.position
    if start is None:
        raise ControlError(ControlErrorCode.INVALID_STATE, "P1 position is unknown.")
    limits, height = hardware.limits, hardware.safe_travel_height
    if (
        limits is None
        or height is None
        or not isfinite(height)
        or not limits.minimum.z <= height <= limits.maximum.z
    ):
        raise ControlError(
            ControlErrorCode.UNVALIDATED_HARDWARE,
            "P1 travel limits or safe height are unvalidated.",
        )
    require_physical_safety(evidence.physical_conditions_safe)
    target = movement_target(command, start, height=height, stations=hardware.stations)
    if not limits.contains(start) or not limits.contains(target):
        raise ControlError(ControlErrorCode.UNSAFE_CONDITIONS, "Travel exceeds coordinate limits.")
    if (start.x, start.y) != (target.x, target.y) and min(start.z, target.z) < height:
        raise ControlError(
            ControlErrorCode.UNSAFE_CONDITIONS, "Horizontal travel requires validated Z clearance."
        )
    if evidence.path_is_clear is None or evidence.path_is_clear(start, target) is not True:
        raise ControlError(
            ControlErrorCode.UNSAFE_CONDITIONS, "Travel path clearance is unconfirmed."
        )
    return OperationPlan(target=target)


def require_physical_safety(confirmed: bool | None) -> None:
    if confirmed is not True:
        raise ControlError(
            ControlErrorCode.UNSAFE_CONDITIONS,
            "Required physical safety conditions are unconfirmed.",
        )


def movement_target(
    command: MoveAbsolute | MoveRelative | MoveToSafeHeight | MoveToStation,
    start: Position,
    *,
    height: float,
    stations: tuple[Station, ...],
) -> Position:
    if isinstance(command, MoveAbsolute):
        return command.target
    if isinstance(command, MoveToSafeHeight):
        return Position(x=start.x, y=start.y, z=height)
    if isinstance(command, MoveRelative):
        offset = command.offset
        x, y, z = start.x + offset.x, start.y + offset.y, start.z + offset.z
        if not all(isfinite(value) for value in (x, y, z)):
            raise ControlError(ControlErrorCode.INVALID_COMMAND, "Relative target is out of range.")
        return Position(x=x, y=y, z=z)
    matches = [station.position for station in stations if station.name == command.station]
    if len(matches) != 1:
        raise ControlError(
            ControlErrorCode.UNVALIDATED_HARDWARE, "Station coordinates are unvalidated."
        )
    return matches[0]
