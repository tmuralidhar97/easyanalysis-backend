from datetime import UTC, datetime
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StrictBool, StrictStr

Axis = Literal["x", "y", "z"]
AXES: frozenset[Axis] = frozenset(("x", "y", "z"))


class Position(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    x: FiniteFloat
    y: FiniteFloat
    z: FiniteFloat


class DeviceStatus(BaseModel):
    device_id: Literal["p1"] = "p1"
    mode: Literal["simulation", "live"]
    connected: bool
    firmware_state: str | None = None
    homed_axes: list[Axis] = Field(default_factory=list)
    position: Position | None = None
    job_state: str | None = None
    observed_at: datetime
    detail: str
    motion_enabled: Literal[False] = False


class Device(Protocol):
    async def status(self) -> DeviceStatus: ...


def now() -> datetime:
    return datetime.now(UTC)


class SimulatedDevice:
    def __init__(self) -> None:
        self._position = Position(x=0.0, y=0.0, z=0.0)
        self._homed_axes: set[Axis] = set()

    def apply_simulated_operation(
        self, *, position: Position | None, homed_axes: frozenset[Axis]
    ) -> None:
        if position is not None:
            self._position = position
        self._homed_axes.update(homed_axes)

    async def status(self) -> DeviceStatus:
        return DeviceStatus(
            mode="simulation",
            connected=True,
            firmware_state="ready",
            position=self._position,
            homed_axes=sorted(self._homed_axes),
            job_state="standby",
            observed_at=now(),
            detail="Synthetic telemetry. No physical device connected.",
        )


class PrinterInfo(BaseModel):
    state: StrictStr


class Toolhead(BaseModel):
    model_config = ConfigDict(strict=True)
    homed_axes: StrictStr
    position: list[FiniteFloat]


class PrintStats(BaseModel):
    state: StrictStr


class ObjectStatus(BaseModel):
    toolhead: Toolhead
    print_stats: PrintStats


class TeachingToolhead(Toolhead):
    print_time: FiniteFloat
    estimated_print_time: FiniteFloat
    axis_minimum: list[FiniteFloat] | None = None
    axis_maximum: list[FiniteFloat] | None = None


class MotionReport(BaseModel):
    model_config = ConfigDict(strict=True)

    live_velocity: FiniteFloat


class GcodeMovement(BaseModel):
    model_config = ConfigDict(strict=True)

    position: list[FiniteFloat]


class ActiveMesh(BaseModel):
    model_config = ConfigDict(strict=True)

    mesh_matrix: list[list[FiniteFloat]]


class ThermalAdjustment(BaseModel):
    enabled: StrictBool | None = None


class FirmwareConfig(BaseModel):
    settings: dict[str, object]


class TeachingObjectStatus(ObjectStatus):
    toolhead: TeachingToolhead
    webhooks: PrinterInfo
    idle_timeout: PrinterInfo
    motion_report: MotionReport


class NavigationObjectStatus(TeachingObjectStatus):
    gcode_move: GcodeMovement | None = None
    bed_mesh: ActiveMesh | None = None
    z_thermal_adjust: ThermalAdjustment | None = None
    configfile: FirmwareConfig | None = None


class TeachingTelemetry(BaseModel):
    model_config = ConfigDict(strict=True)

    eventtime: FiniteFloat = Field(ge=0)
    status: TeachingObjectStatus


class NavigationTelemetry(TeachingTelemetry):
    status: NavigationObjectStatus
