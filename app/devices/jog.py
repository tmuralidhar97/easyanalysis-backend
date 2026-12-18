from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.devices.homing import HomingObservation
from app.devices.safety import TravelLimits
from app.devices.status import Axis


@dataclass(frozen=True)
class JogObservation(HomingObservation):
    limits: TravelLimits | None = None


@dataclass(frozen=True)
class JogControl:
    observe: Callable[[], Awaitable[JogObservation]]
    submit: Callable[[Axis, float, float], Awaitable[None]]
    xy_speed: float
    z_speed: float
    safe_z: float | None = None
