from enum import StrEnum

from app.devices.errors import ControlError, ControlErrorCode
from app.devices.status import AXES, DeviceStatus


class MachineState(StrEnum):
    DISCONNECTED = "disconnected"
    NOT_READY = "not_ready"
    UNHOMED = "unhomed"
    HOMING = "homing"
    IDLE = "idle"
    BUSY = "busy"
    FAULT = "fault"
    STOPPED = "stopped"


_QUIESCENT = frozenset(
    {MachineState.DISCONNECTED, MachineState.NOT_READY, MachineState.UNHOMED, MachineState.IDLE}
)
_LATCHED = frozenset({MachineState.FAULT, MachineState.STOPPED})
_TRANSITIONS = {
    MachineState.DISCONNECTED: _QUIESCENT | _LATCHED,
    MachineState.NOT_READY: _QUIESCENT | _LATCHED,
    MachineState.UNHOMED: _QUIESCENT | _LATCHED | {MachineState.HOMING},
    MachineState.IDLE: _QUIESCENT | _LATCHED | {MachineState.HOMING, MachineState.BUSY},
    MachineState.HOMING: {MachineState.UNHOMED, MachineState.IDLE, MachineState.FAULT},
    MachineState.BUSY: {MachineState.IDLE, MachineState.FAULT},
    MachineState.FAULT: {MachineState.FAULT},
    MachineState.STOPPED: {MachineState.STOPPED},
}


def observed_state(status: DeviceStatus, *, fresh: bool) -> MachineState:
    if not status.connected:
        return MachineState.DISCONNECTED
    if not fresh:
        return MachineState.NOT_READY
    if status.firmware_state in {"error", "shutdown"}:
        return MachineState.FAULT
    if status.firmware_state != "ready" or status.position is None or status.job_state != "standby":
        return MachineState.NOT_READY
    if AXES.issubset(status.homed_axes):
        return MachineState.IDLE
    return MachineState.UNHOMED


class MachineStateTracker:
    def __init__(self) -> None:
        self._state = MachineState.DISCONNECTED

    @property
    def state(self) -> MachineState:
        return self._state

    def transition(self, target: MachineState) -> None:
        if target not in _TRANSITIONS[self._state]:
            raise ControlError(
                ControlErrorCode.INVALID_STATE,
                f"Cannot transition from {self._state.value} to {target.value}.",
            )
        self._state = target

    def observe(self, status: DeviceStatus, *, fresh: bool) -> None:
        if self._state in _QUIESCENT:
            self.transition(observed_state(status, fresh=fresh))
