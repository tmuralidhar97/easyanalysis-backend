from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.devices.errors import ControlErrorCode
from app.devices.status import Position


class MoveAboveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_revision: Annotated[int, Field(ge=1)]
    operator_confirmed: bool


class MoveAbovePreview(BaseModel):
    rack_id: str
    position_id: str
    revision: int
    mode: Literal["live", "simulation"]
    allowed: bool
    reason: str | None
    reason_code: ControlErrorCode | None
    safe_z_mm: float | None
    current_position: Position | None
    target: Position | None
    lift_required: bool | None
    physically_verified: Literal[False] = False


class MoveAboveResult(BaseModel):
    rack_id: str
    position_id: str
    revision: int
    mode: Literal["live", "simulation"]
    target: Position
    position: Position
    completed_at: datetime
    physically_verified: Literal[False] = False


class RaiseToSafeHeightRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operator_confirmed: bool


class LowerToPositionRequest(RaiseToSafeHeightRequest):
    expected_revision: Annotated[int, Field(ge=1)]


class VerticalMovePreview(BaseModel):
    mode: Literal["live", "simulation"]
    allowed: bool
    reason: str | None
    reason_code: ControlErrorCode | None
    safe_z_mm: float | None
    current_position: Position | None
    target: Position | None
    movement_required: bool | None
    physically_verified: Literal[False] = False


class LowerToPositionPreview(VerticalMovePreview):
    rack_id: str
    position_id: str
    revision: int


class VerticalMoveResult(BaseModel):
    mode: Literal["live", "simulation"]
    target: Position
    position: Position
    moved: bool
    completed_at: datetime
    physically_verified: Literal[False] = False


class LowerToPositionResult(VerticalMoveResult):
    rack_id: str
    position_id: str
    revision: int


class MoveToPositionRequest(LowerToPositionRequest):
    from_position_id: str | None = None


class MoveToPositionPreview(LowerToPositionPreview):
    travel_z_mm: float | None


class MoveToPositionResult(LowerToPositionResult):
    travel_z_mm: float
