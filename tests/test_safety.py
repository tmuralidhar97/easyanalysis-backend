from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.devices.commands import (
    Aspirate,
    Command,
    HomeAll,
    HomeAxes,
    MoveAbsolute,
    MoveRelative,
    MoveToSafeHeight,
    MoveToStation,
)
from app.devices.errors import ControlError, ControlErrorCode
from app.devices.safety import SafetyEvidence, telemetry_is_fresh, validate_operation
from app.devices.state import MachineState
from app.devices.status import DeviceStatus, Position


@pytest.mark.parametrize(
    ("changes", "state", "fresh", "code"),
    [
        ({"connected": False}, MachineState.DISCONNECTED, True, ControlErrorCode.DISCONNECTED),
        (
            {"firmware_state": "startup"},
            MachineState.NOT_READY,
            True,
            ControlErrorCode.FIRMWARE_NOT_READY,
        ),
        ({}, MachineState.IDLE, False, ControlErrorCode.STALE_TELEMETRY),
        ({"mode": "live"}, MachineState.IDLE, True, ControlErrorCode.CONTROL_DISABLED),
        ({"homed_axes": ["x", "y"]}, MachineState.UNHOMED, True, ControlErrorCode.INVALID_STATE),
        ({}, MachineState.FAULT, True, ControlErrorCode.INVALID_STATE),
        ({}, MachineState.STOPPED, True, ControlErrorCode.INVALID_STATE),
    ],
)
def test_command_rejected_for_unusable_telemetry_or_state(
    telemetry: DeviceStatus,
    evidence: SafetyEvidence,
    changes: dict[str, object],
    state: MachineState,
    fresh: bool,
    code: ControlErrorCode,
) -> None:
    with pytest.raises(ControlError) as error:
        validate_operation(
            MoveToSafeHeight(),
            telemetry.model_copy(update=changes),
            state=state,
            fresh=fresh,
            evidence=evidence,
        )
    assert error.value.code == code


@pytest.mark.parametrize("offset", [timedelta(seconds=-4), timedelta(microseconds=1), None])
def test_old_future_and_naive_timestamps_are_unusable(
    telemetry: DeviceStatus, observed_at: datetime, offset: timedelta | None
) -> None:
    sample_time = observed_at.replace(tzinfo=None) if offset is None else observed_at + offset
    assert not telemetry_is_fresh(
        telemetry.model_copy(update={"observed_at": sample_time}),
        now=observed_at,
        max_age=timedelta(seconds=3),
    )


def test_homing_requires_the_exact_validated_procedure(
    telemetry: DeviceStatus, evidence: SafetyEvidence
) -> None:
    telemetry = telemetry.model_copy(update={"homed_axes": []})
    cases: list[tuple[Command, SafetyEvidence]] = [
        (HomeAll(), SafetyEvidence()),
        (HomeAxes(axes=("x",)), evidence),
    ]
    for command, supplied in cases:
        with pytest.raises(ControlError) as error:
            validate_operation(
                command, telemetry, state=MachineState.UNHOMED, fresh=True, evidence=supplied
            )
        assert error.value.code == ControlErrorCode.UNVALIDATED_HARDWARE
    assert validate_operation(
        HomeAxes(axes=("z",)), telemetry, state=MachineState.UNHOMED, fresh=True, evidence=evidence
    ).homing_axes == {"z"}


@pytest.mark.parametrize("condition", [None, False])
def test_homing_requires_confirmed_physical_conditions(
    telemetry: DeviceStatus, evidence: SafetyEvidence, condition: bool | None
) -> None:
    with pytest.raises(ControlError) as error:
        validate_operation(
            HomeAll(),
            telemetry,
            state=MachineState.IDLE,
            fresh=True,
            evidence=replace(evidence, physical_conditions_safe=condition),
        )
    assert error.value.code == ControlErrorCode.UNSAFE_CONDITIONS


@pytest.mark.parametrize(
    ("command", "clearance", "code"),
    [
        (MoveAbsolute(target=Position(x=6, y=0, z=2)), True, ControlErrorCode.UNSAFE_CONDITIONS),
        (MoveAbsolute(target=Position(x=1, y=0, z=1)), True, ControlErrorCode.UNSAFE_CONDITIONS),
        (MoveAbsolute(target=Position(x=0, y=0, z=1)), None, ControlErrorCode.UNSAFE_CONDITIONS),
        (MoveToSafeHeight(), False, ControlErrorCode.UNSAFE_CONDITIONS),
        (MoveToStation(station="unknown"), True, ControlErrorCode.UNVALIDATED_HARDWARE),
        (Aspirate(volume_ul=1), True, ControlErrorCode.UNVALIDATED_HARDWARE),
    ],
)
def test_unvalidated_or_unsafe_operation_rejected(
    telemetry: DeviceStatus,
    evidence: SafetyEvidence,
    command: Command,
    clearance: bool | None,
    code: ControlErrorCode,
) -> None:
    with pytest.raises(ControlError) as error:
        validate_operation(
            command,
            telemetry,
            state=MachineState.IDLE,
            fresh=True,
            evidence=replace(evidence, path_is_clear=lambda start, target: clearance),
        )
    assert error.value.code == code


@pytest.mark.parametrize(
    ("command", "target"),
    [
        (MoveRelative(offset=Position(x=1, y=2, z=1)), Position(x=1, y=2, z=3)),
        (MoveToSafeHeight(), Position(x=0, y=0, z=2)),
        (MoveToStation(station="fixture"), Position(x=1, y=2, z=2)),
    ],
)
def test_validated_motion_resolves_target(
    telemetry: DeviceStatus, evidence: SafetyEvidence, command: Command, target: Position
) -> None:
    plan = validate_operation(
        command, telemetry, state=MachineState.IDLE, fresh=True, evidence=evidence
    )
    assert plan.target == target
