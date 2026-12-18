from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StrictBool

from app.devices.commands import HomingAxes
from app.devices.errors import ControlErrorCode
from app.devices.status import Position


class HomeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    axes: HomingAxes
    operator_confirmed: StrictBool = False


class OperationStatus(StrEnum):
    ACCEPTED = "accepted"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    UNKNOWN = "unknown"


class HomingAccepted(BaseModel):
    operation_id: UUID
    device_id: Literal["p1"] = "p1"
    axes: HomingAxes
    status: Literal[OperationStatus.ACCEPTED] = OperationStatus.ACCEPTED
    message: str = "Homing request accepted"


class HomingOperation(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: UUID
    device_id: Literal["p1"] = "p1"
    axes: HomingAxes
    status: OperationStatus
    accepted_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    message: str
    error_code: ControlErrorCode | None = None


class HomingAvailability(BaseModel):
    allowed: bool
    reason: str | None = None


class ControlStatus(BaseModel):
    device_id: Literal["p1"] = "p1"
    machine_control_enabled: bool
    operator_confirmation_required: bool
    operation_in_progress: bool
    homing: dict[HomingAxes, HomingAvailability]


class OperationReconciliation(BaseModel):
    operation_id: UUID | None
    position: Position
    observed_at: datetime


class OperationReconciliationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: UUID | None
    operator_confirmed: StrictBool


class ErrorDetail(BaseModel):
    code: ControlErrorCode
    message: str


class ControlErrorResponse(BaseModel):
    detail: ErrorDetail
