import pytest

from app.devices.errors import ControlError, ControlErrorCode
from app.devices.state import MachineState, MachineStateTracker
from app.devices.status import DeviceStatus


def test_invalid_state_transition_leaves_state_unchanged() -> None:
    tracker = MachineStateTracker()
    with pytest.raises(ControlError) as error:
        tracker.transition(MachineState.BUSY)
    assert error.value.code == ControlErrorCode.INVALID_STATE
    assert tracker.state == MachineState.DISCONNECTED


@pytest.mark.parametrize(
    ("changes", "fresh", "expected"),
    [
        ({"connected": False}, True, MachineState.DISCONNECTED),
        ({}, False, MachineState.NOT_READY),
        ({"firmware_state": None}, True, MachineState.NOT_READY),
        ({"firmware_state": "shutdown"}, True, MachineState.FAULT),
        ({"position": None}, True, MachineState.NOT_READY),
        ({"job_state": None}, True, MachineState.NOT_READY),
        ({"job_state": "printing"}, True, MachineState.NOT_READY),
        ({"homed_axes": ["x", "z"]}, True, MachineState.UNHOMED),
        ({}, True, MachineState.IDLE),
    ],
)
def test_idle_state_from_telemetry(
    telemetry: DeviceStatus, changes: dict[str, object], fresh: bool, expected: MachineState
) -> None:
    tracker = MachineStateTracker()
    tracker.observe(telemetry.model_copy(update=changes), fresh=fresh)
    assert tracker.state == expected


@pytest.mark.parametrize("latched", [MachineState.FAULT, MachineState.STOPPED])
def test_ready_telemetry_cannot_clear_latched_state(
    telemetry: DeviceStatus, latched: MachineState
) -> None:
    tracker = MachineStateTracker()
    tracker.transition(latched)
    tracker.observe(telemetry, fresh=True)
    with pytest.raises(ControlError):
        tracker.transition(MachineState.IDLE)
    assert tracker.state == latched


@pytest.mark.parametrize("active", [MachineState.HOMING, MachineState.BUSY])
def test_telemetry_cannot_finish_an_active_operation(
    telemetry: DeviceStatus, active: MachineState
) -> None:
    tracker = MachineStateTracker()
    tracker.observe(telemetry, fresh=True)
    tracker.transition(active)
    tracker.observe(telemetry.model_copy(update={"connected": False}), fresh=True)
    tracker.observe(telemetry, fresh=True)
    with pytest.raises(ControlError):
        tracker.transition(MachineState.STOPPED)
    assert tracker.state == active
    tracker.transition(MachineState.FAULT)
