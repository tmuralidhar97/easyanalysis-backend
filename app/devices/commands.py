from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    RootModel,
    StringConstraints,
    ValidationError,
    field_validator,
)

from app.devices.errors import ControlError, ControlErrorCode
from app.devices.status import AXES, Axis, Position

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Volume = Annotated[FiniteFloat, Field(gt=0)]


class HomingAxes(StrEnum):
    ALL = "all"
    X = "x"
    Y = "y"
    Z = "z"

    @property
    def expected_axes(self) -> frozenset[Axis]:
        if self in {HomingAxes.ALL, HomingAxes.Z}:
            return AXES
        if self is HomingAxes.X:
            return frozenset({"x"})
        return frozenset({"y"})


class _Command(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class HomeAll(_Command):
    kind: Literal["home_all"] = "home_all"


class HomeAxes(_Command):
    kind: Literal["home_axes"] = "home_axes"
    axes: Annotated[tuple[Axis, ...], Field(min_length=1, max_length=3)]

    @field_validator("axes")
    @classmethod
    def check_unique_axes(cls, axes: tuple[Axis, ...]) -> tuple[Axis, ...]:
        if len(set(axes)) != len(axes):
            raise ValueError("Homing axes must be unique")
        return axes


class MoveAbsolute(_Command):
    kind: Literal["move_absolute"] = "move_absolute"
    target: Position


class MoveRelative(_Command):
    kind: Literal["move_relative"] = "move_relative"
    offset: Position


class MoveToSafeHeight(_Command):
    kind: Literal["move_to_safe_height"] = "move_to_safe_height"


class MoveToStation(_Command):
    kind: Literal["move_to_station"] = "move_to_station"
    station: Identifier


class Aspirate(_Command):
    kind: Literal["aspirate"] = "aspirate"
    volume_ul: Volume


class Dispense(_Command):
    kind: Literal["dispense"] = "dispense"
    volume_ul: Volume


class EjectPipette(_Command):
    kind: Literal["eject_pipette"] = "eject_pipette"


class CollectSample(_Command):
    kind: Literal["collect_sample"] = "collect_sample"
    sample_id: Identifier


class Stop(_Command):
    kind: Literal["stop"] = "stop"


Command = Annotated[
    HomeAll
    | HomeAxes
    | MoveAbsolute
    | MoveRelative
    | MoveToSafeHeight
    | MoveToStation
    | Aspirate
    | Dispense
    | EjectPipette
    | CollectSample
    | Stop,
    Field(discriminator="kind"),
]
_CommandPayload = RootModel[Command]


def parse_command_json(payload: str | bytes) -> Command:
    try:
        return _CommandPayload.model_validate_json(payload).root
    except ValidationError:
        raise ControlError(ControlErrorCode.INVALID_COMMAND, "Invalid command payload.") from None
