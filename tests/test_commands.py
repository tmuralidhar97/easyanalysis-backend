import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Literal

import pytest

from app.devices.commands import HomeAll, HomeAxes, MoveToSafeHeight, Stop, parse_command_json
from app.devices.controller import MachineController, SimulatedExecutor
from app.devices.errors import ControlError, ControlErrorCode
from app.devices.safety import OperationPlan, SafetyEvidence
from app.devices.state import MachineState
from app.devices.status import DeviceStatus, SimulatedDevice


class MockDevice:
    def __init__(self, status: DeviceStatus) -> None:
        self.telemetry = status
        self.reads = 0

    async def status(self) -> DeviceStatus:
        self.reads += 1
        return self.telemetry


def simulation_controller(
    device: MockDevice,
    evidence: SafetyEvidence,
    executor: Callable[[OperationPlan], Awaitable[None]],
) -> MachineController:
    return MachineController(
        device,
        mode="simulation",
        simulation_authorized=True,
        max_telemetry_age=timedelta(seconds=3),
        evidence=evidence,
        simulated_executor=executor,
        clock=lambda: device.telemetry.observed_at,
    )


def test_parse_typed_command() -> None:
    assert parse_command_json('{"kind":"home_axes","axes":["z"]}') == HomeAxes(axes=("z",))


@pytest.mark.parametrize(
    "payload",
    [
        '{"kind":"raw","script":"untrusted"}',
        '{"kind":"home_all","script":"untrusted"}',
        '{"kind":"home_axes","axes":[]}',
        '{"kind":"home_axes","axes":["x","x"]}',
        '{"kind":"home_axes","axes":["a"]}',
        '{"kind":"move_absolute","target":{"x":1,"y":2,"z":1e1000}}',
        '{"kind":"move_relative","offset":{"x":"1","y":2,"z":3}}',
        '{"kind":"move_absolute","target":{"x":1,"y":2,"z":3,"unknown":4}}',
        '{"kind":"aspirate","volume_ul":-1}',
        '{"kind":"move_to_station","station":" "}',
    ],
)
def test_invalid_commands_get_structured_error(payload: str) -> None:
    with pytest.raises(ControlError, match="Invalid command payload") as error:
        parse_command_json(payload)
    assert error.value.code == ControlErrorCode.INVALID_COMMAND


@pytest.mark.parametrize(
    ("mode", "allow"), [("simulation", False), ("live", False), ("live", True)]
)
def test_authorization_rejects_before_telemetry_and_dispatch(
    telemetry: DeviceStatus, mode: Literal["simulation", "live"], allow: bool
) -> None:
    device = MockDevice(telemetry)

    async def executor(plan: OperationPlan) -> None:
        pytest.fail("Disabled command reached the executor.")

    controller = MachineController(
        device,
        mode=mode,
        simulation_authorized=allow,
        max_telemetry_age=timedelta(seconds=3),
        simulated_executor=executor,
    )
    for command in (HomeAll(), Stop()):
        with pytest.raises(ControlError) as error:
            asyncio.run(controller.execute(command))
        assert error.value.code == ControlErrorCode.CONTROL_DISABLED
    assert device.reads == 0


def test_simulated_home_move_and_latched_stop(evidence: SafetyEvidence) -> None:
    async def run() -> None:
        device = SimulatedDevice()
        controller = MachineController(
            device,
            mode="simulation",
            simulation_authorized=True,
            max_telemetry_age=timedelta(seconds=3),
            evidence=evidence,
            simulated_executor=SimulatedExecutor(device),
        )
        assert await controller.execute(HomeAxes(axes=("z",))) == MachineState.UNHOMED
        assert (await device.status()).homed_axes == ["z"]
        assert await controller.execute(HomeAll()) == MachineState.IDLE
        assert await controller.execute(MoveToSafeHeight()) == MachineState.IDLE
        status = await device.status()
        assert status.position is not None and status.position.z == 2
        assert status.motion_enabled is False
        assert await controller.execute(Stop()) == MachineState.STOPPED
        with pytest.raises(ControlError) as error:
            await controller.execute(HomeAll())
        assert error.value.code == ControlErrorCode.INVALID_STATE

    asyncio.run(run())


def test_telemetry_expiring_during_validation_prevents_dispatch(
    telemetry: DeviceStatus, evidence: SafetyEvidence, observed_at: datetime
) -> None:
    times = iter((observed_at, observed_at + timedelta(seconds=4)))

    async def executor(plan: OperationPlan) -> None:
        pytest.fail("Stale telemetry reached the executor.")

    controller = MachineController(
        MockDevice(telemetry),
        mode="simulation",
        simulation_authorized=True,
        max_telemetry_age=timedelta(seconds=3),
        evidence=evidence,
        simulated_executor=executor,
        clock=lambda: next(times),
    )
    with pytest.raises(ControlError) as error:
        asyncio.run(controller.execute(HomeAll()))
    assert error.value.code == ControlErrorCode.STALE_TELEMETRY
    assert controller.state == MachineState.NOT_READY


def test_concurrent_commands_rejected_and_cancelled_operation_is_uncertain(
    telemetry: DeviceStatus, evidence: SafetyEvidence
) -> None:
    async def run() -> None:
        started = asyncio.Event()
        blocked = asyncio.Event()

        async def executor(plan: OperationPlan) -> None:
            started.set()
            await blocked.wait()

        controller = simulation_controller(MockDevice(telemetry), evidence, executor)
        operation = asyncio.create_task(controller.execute(HomeAll()))
        await asyncio.wait_for(started.wait(), timeout=1)
        assert controller.state == MachineState.HOMING
        for command in (HomeAll(), Stop()):
            with pytest.raises(ControlError) as error:
                await controller.execute(command)
            assert error.value.code == ControlErrorCode.CONCURRENT_OPERATION
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation
        assert controller.state == MachineState.FAULT
        assert controller.fault_code == ControlErrorCode.UNKNOWN_OUTCOME

    asyncio.run(run())


@pytest.mark.parametrize(
    "changes",
    [{"connected": False}, {"homed_axes": []}, {"firmware_state": "shutdown"}],
)
def test_unconfirmed_completion_latches_fault_without_retry(
    telemetry: DeviceStatus, evidence: SafetyEvidence, changes: dict[str, object]
) -> None:
    async def run() -> None:
        attempts = 0
        device = MockDevice(telemetry)

        async def executor(plan: OperationPlan) -> None:
            nonlocal attempts
            attempts += 1
            device.telemetry = telemetry.model_copy(update=changes)

        controller = simulation_controller(device, evidence, executor)
        with pytest.raises(ControlError) as error:
            await controller.execute(HomeAll())
        assert error.value.code == ControlErrorCode.UNKNOWN_OUTCOME
        assert controller.fault_code == ControlErrorCode.UNKNOWN_OUTCOME
        assert controller.state == MachineState.FAULT
        device.telemetry = telemetry
        with pytest.raises(ControlError) as error:
            await controller.execute(HomeAll())
        assert error.value.code == ControlErrorCode.INVALID_STATE
        assert controller.state == MachineState.FAULT
        assert attempts == 1

    asyncio.run(run())
