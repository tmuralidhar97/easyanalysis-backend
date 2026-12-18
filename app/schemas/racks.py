from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool

from app.devices.commands import Identifier
from app.devices.status import Axis, Position

RackTeachingMode = Literal["live", "simulation"]


class RackSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    name: Identifier
    rack_type: Identifier
    rows: Annotated[int, Field(gt=0)]
    columns: Annotated[int, Field(gt=0)]


class RackReferences(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    a1: Position | None = None
    a2: Position | None = None
    b1: Position | None = None


class RackToolheadCapture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    device_id: Literal["p1"] = "p1"
    mode: RackTeachingMode
    coordinate_frame: Literal["klipper_machine", "simulated_machine"]
    coordinates: Position
    homed_axes: list[Axis]
    captured_at: AwareDatetime
    firmware_state: Literal["ready"] = "ready"
    stationary: Literal[True] = True
    job_state: str
    physically_verified: Literal[False] = False


class RackReferenceSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    a1: Position | RackToolheadCapture | None = None
    a2: Position | RackToolheadCapture | None = None
    b1: Position | RackToolheadCapture | None = None
    manual_machine_coordinates: StrictBool = False


class RackConfiguration(RackSettings):
    rack_id: Identifier
    references: RackReferences = Field(default_factory=RackReferences)
    revision: Annotated[int, Field(ge=1)] = 1
    taught: bool = False
    physically_verified: bool = False
    reference_mode: RackTeachingMode | None = None


class RackPosition(BaseModel):
    rack_id: str
    revision: int
    position_id: str
    coordinates: Position
    physically_verified: Literal[False] = False
