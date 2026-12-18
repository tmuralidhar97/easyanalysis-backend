from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

TipStatus = Literal["available", "in_use", "used", "empty", "unknown"]
TipOperation = Literal["pickup", "return"]
TipAttachmentStatus = Literal[
    "unknown", "empty", "moving", "awaiting_confirmation", "attached", "unresolved"
]


class TipInventoryPosition(BaseModel):
    rack_id: str
    position_id: str
    status: TipStatus
    updated_at: AwareDatetime | None


class TipInventorySnapshot(BaseModel):
    rack_id: str
    rack_revision: int
    positions: list[TipInventoryPosition]
    out_of_bounds: list[TipInventoryPosition]


class TipInventoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["load", "replace", "remove"]
    expected_revision: Annotated[int, Field(ge=1)]
    operator_confirmed: bool


class TipAttachmentState(BaseModel):
    mode: Literal["live", "simulation"]
    status: TipAttachmentStatus
    position_id: str | None = None
    rack_revision: int | None = None
    operation: TipOperation | None = None
    operation_id: UUID | None = None
    updated_at: AwareDatetime | None = None


class TipTransferConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: UUID
    successful: Annotated[bool, Field(strict=True)]


class TipReconciliation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: UUID | None = None
    operator_confirmed: Annotated[bool, Field(strict=True)]
    outcome: Literal["empty", "attached", "returned"]
