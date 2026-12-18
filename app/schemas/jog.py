from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from app.devices.status import Axis, Position

JOG_STEPS_MM = (0.1, 1, 10)


class JogRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    axis: Axis
    direction: Literal["negative", "positive"]
    step_mm: float = Field(json_schema_extra={"enum": list(JOG_STEPS_MM)})
    operator_confirmed: StrictBool = False

    @field_validator("step_mm", mode="before")
    @classmethod
    def numeric_step(cls, step: object) -> object:
        if type(step) not in {int, float} or step not in JOG_STEPS_MM:
            raise ValueError("Jog step must be 0.1, 1, or 10 mm")
        return step

    @property
    def distance(self) -> float:
        return -self.step_mm if self.direction == "negative" else self.step_mm


class JogAvailability(BaseModel):
    allowed: bool
    reason: str | None = None
    operator_confirmation_required: bool


class JogResult(BaseModel):
    mode: Literal["simulation", "live"]
    position: Position
