from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.homing import ErrorDetail
from app.schemas.racks import RackTeachingMode

AutomationStep = Literal[
    "pickup",
    "confirm_attachment",
    "retract_after_pickup",
    "approach_sample",
    "aspiration",
    "retract_after_sample",
    "approach_cuvette",
    "dispensing",
    "retract_after_cuvette",
    "return_tip",
    "confirm_return",
]


class AutomationPosition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    position_id: Annotated[str, Field(min_length=1)]
    expected_revision: Annotated[int, Field(ge=1)]


class AutomationPositions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    tu: AutomationPosition
    u: AutomationPosition
    q: AutomationPosition


class StartAutomation(AutomationPositions):
    operator_confirmed: bool


class AutomationStatus(BaseModel):
    run_id: UUID
    positions: AutomationPositions
    mode: RackTeachingMode
    state: Literal["running", "completed", "stopped", "failed", "unresolved"] = "running"
    current_step: AutomationStep | None = None
    completed_steps: list[AutomationStep] = Field(default_factory=list)
    skipped_steps: list[AutomationStep] = Field(default_factory=list)
    confirmation_operation_id: UUID | None = None
    waiting_for_confirmation: bool = False
    stop_requested: bool = False
    motion_may_be_active: bool = False
    error: ErrorDetail | None = None
