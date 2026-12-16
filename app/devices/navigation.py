from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from math import hypot, isfinite

from app.devices.errors import ControlError, ControlErrorCode
from app.devices.jog import JogObservation
from app.devices.safety import TravelLimits
from app.devices.status import Position

PIPETTE_TRANSFER_CLEARANCE_MM = 10.0


@dataclass(frozen=True)
class PositionTravel:
    start: Position
    raised: Position
    traverse: Position
    final: Position


@dataclass(frozen=True)
class RackNavigation:
    safe_z: float
    xy_speed: float
    z_speed: float
    tolerance: float
    observe: Callable[[], Awaitable[JogObservation]] | None = None
    submit: Callable[[Position, float], Awaitable[None]] | None = None
    submit_vertical: Callable[[float, float], Awaitable[None]] | None = None

    def vertical_target(
        self, start: Position, target_z: float, limits: TravelLimits | None
    ) -> Position:
        target = Position(x=start.x, y=start.y, z=target_z)
        if limits is not None and (
            not limits.minimum.z <= self.safe_z <= limits.maximum.z
            or not limits.contains(start)
            or not limits.contains(target)
        ):
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS, "The vertical path exceeds P1 travel limits."
            )
        if not isfinite(self.z_speed * 60) or not isfinite(abs(target.z - start.z) / self.z_speed):
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS, "Vertical rack travel is out of range."
            )
        return target

    def travel_targets(
        self, start: Position, rack: Position, limits: TravelLimits | None
    ) -> tuple[Position, Position]:
        if self.safe_z <= rack.z:
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS,
                "The configured safe travel height must be above the selected rack position.",
            )
        travel_z = max(start.z, self.safe_z)
        raised = Position(x=start.x, y=start.y, z=travel_z)
        target = Position(x=rack.x, y=rack.y, z=travel_z)
        # Both straight segments stay inside the rectangular limits if their endpoints do.
        if limits is not None and (
            not limits.minimum.z <= self.safe_z <= limits.maximum.z
            or not all(limits.contains(point) for point in (start, rack, raised, target))
        ):
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS,
                "The rack position or travel path exceeds P1 travel limits.",
            )
        if not all(
            isfinite(value)
            for value in (
                self.xy_speed * 60,
                self.z_speed * 60,
                hypot(rack.x - start.x, rack.y - start.y) / self.xy_speed,
                (travel_z - start.z) / self.z_speed,
            )
        ):
            raise ControlError(ControlErrorCode.UNSAFE_CONDITIONS, "Rack travel is out of range.")
        return raised, target
