import asyncio
import json
import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.devices.commands import HomingAxes
from app.devices.controller import SimulatedExecutor
from app.devices.errors import ControlError
from app.devices.homing import PhysicalSafetyCheck
from app.devices.moonraker import MoonrakerDevice
from app.devices.status import DeviceStatus, SimulatedDevice, now
from app.main import create_app

pytestmark = pytest.mark.usefixtures("rack_database")

BASE = "/api/v1/devices/p1"


class MockMoonraker:
    def __init__(self) -> None:
        self.connected = True
        self.firmware = "ready"
        self.before_axes = ""
        self.after_axes = "xyz"
        self.after_states: list[str] = []
        self.initial_motion_state: str | None = "Ready"
        self.command_result = "ok"
        self.lose_response = False
        self.disconnect_after = False
        self.wait_for_release: Event | None = None
        self.scripts: list[str] = []
        self.after_queries = 0
        self.command_timeout: float | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.url.path == "/printer/gcode/script"
            self.scripts.append(json.loads(request.content)["script"])
            self.command_timeout = request.extensions["timeout"]["read"]
            if self.wait_for_release is not None:
                while not self.wait_for_release.is_set():
                    await asyncio.sleep(0.005)
            if self.lose_response:
                raise httpx.ReadError("mock disconnect", request=request)
            return httpx.Response(200, json={"result": self.command_result})

        assert request.method == "GET"
        if not self.connected or (self.scripts and self.disconnect_after):
            raise httpx.ConnectError("mock disconnect", request=request)
        if request.url.path == "/printer/info":
            return httpx.Response(200, json={"result": {"state": self.firmware}})
        assert request.url.path == "/printer/objects/query"
        motion_state = self.initial_motion_state
        homed = self.before_axes
        if self.scripts:
            self.after_queries += 1
            homed = self.after_axes
            motion_state = self.after_states.pop(0) if self.after_states else "Ready"
        return httpx.Response(
            200,
            json={
                "result": {
                    "status": {
                        "toolhead": {"homed_axes": homed, "position": [0, 0, 0, 0]},
                        "print_stats": {"state": "standby"},
                        "idle_timeout": {"state": motion_state},
                    }
                }
            },
        )


@pytest.fixture
def live_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[..., tuple[TestClient, MockMoonraker, Path]]:
    monkeypatch.chdir(tmp_path)
    original_client = httpx.AsyncClient

    def make(
        *,
        enabled: bool = True,
        procedures: str = "all,x,y,z",
        safety: PhysicalSafetyCheck | None = lambda axes, status: True,
        manual_safety_check: bool = False,
        timeout: float = 2,
    ) -> tuple[TestClient, MockMoonraker, Path]:
        moonraker = MockMoonraker()

        def mocked_client(**kwargs: Any) -> httpx.AsyncClient:
            return original_client(transport=httpx.MockTransport(moonraker), **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", mocked_client)
        marker = tmp_path / ".p1-homing-unresolved"
        settings = Settings(
            device_mode="live",
            machine_control_enabled=enabled,
            homing_validated_axes=procedures,
            homing_manual_safety_check=manual_safety_check,
            homing_timeout_seconds=timeout,
            homing_inhibit_file=marker,
        )
        return TestClient(create_app(settings, physical_safety=safety)), moonraker, marker

    return make


def poll_operation(
    client: TestClient, location: str, statuses: set[str] | None = None
) -> dict[str, Any]:
    expected = statuses if statuses is not None else {"completed", "failed", "unknown"}
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        response = client.get(location)
        assert response.status_code == 200
        operation = response.json()
        if operation["status"] in expected:
            return operation
        time.sleep(0.01)
    pytest.fail(f"Operation did not reach {sorted(expected)}.")


@pytest.mark.parametrize(
    ("axes", "script", "homed"),
    [("all", "G28", "xyz"), ("x", "G28 X", "x"), ("y", "G28 Y", "y"), ("z", "G28 Z", "xyz")],
)
def test_mock_live_homing_mapping_and_post_ack_verification(
    live_app: Callable[..., tuple[TestClient, MockMoonraker, Path]],
    axes: str,
    script: str,
    homed: str,
) -> None:
    client, moonraker, marker = live_app()
    moonraker.after_axes = homed
    moonraker.after_states = ["Printing", "Ready"]
    with client:
        response = client.post(f"{BASE}/home", json={"axes": axes})
        assert response.status_code == 202
        assert response.json()["status"] == "accepted"
        operation = poll_operation(client, response.headers["Location"])
        assert operation["status"] == "completed"
        assert operation["started_at"] and operation["finished_at"]
        assert not marker.exists()
    assert moonraker.scripts == [script]
    assert moonraker.after_queries == 2
    assert moonraker.command_timeout == 2


@pytest.mark.parametrize(
    ("axes", "expected"), [("all", "xyz"), ("x", "x"), ("y", "y"), ("z", "xyz")]
)
def test_simulated_homing_never_creates_network_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, axes: str, expected: str
) -> None:
    def unexpected_client(**kwargs: Any) -> None:
        pytest.fail("Simulation attempted to construct a Moonraker client.")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(httpx, "AsyncClient", unexpected_client)
    settings = Settings(device_mode="simulation", simulation_commands_enabled=True)
    with TestClient(create_app(settings)) as client:
        controls = client.get(f"{BASE}/control-status").json()
        assert controls["machine_control_enabled"] is False
        assert controls["operation_in_progress"] is False
        assert all(item["allowed"] for item in controls["homing"].values())
        response = client.post(f"{BASE}/home", json={"axes": axes})
        assert response.status_code == 202
        operation = poll_operation(client, response.headers["Location"])
        assert operation["status"] == "completed"
        status = client.get(f"{BASE}/status").json()
        assert status["homed_axes"] == list(expected)
        assert status["motion_enabled"] is False


@pytest.mark.parametrize(
    ("options", "code", "reason"),
    [
        ({"enabled": False}, "machine_control_disabled", "MACHINE_CONTROL_ENABLED"),
        ({"procedures": "all,x,y"}, "unvalidated_hardware", "has not been validated"),
        ({"safety": None}, "unsafe_conditions", "no physical safety integration"),
        ({"safety": lambda axes, status: False}, "unsafe_conditions", "conditions are unconfirmed"),
    ],
)
def test_live_control_requires_all_independent_gates(
    live_app: Callable[..., tuple[TestClient, MockMoonraker, Path]],
    options: dict[str, Any],
    code: str,
    reason: str,
) -> None:
    client, moonraker, marker = live_app(**options)
    if options.get("safety", True) is None:
        moonraker.connected = False
    with client:
        denied = client.post(f"{BASE}/home", json={"axes": "z"})
        assert denied.status_code == 403
        assert denied.json()["detail"]["code"] == code
        status = client.get(f"{BASE}/control-status").json()
        assert status["homing"]["z"]["allowed"] is False
        assert reason in denied.json()["detail"]["message"]
        assert status["homing"]["z"]["reason"] == denied.json()["detail"]["message"]
        if code == "unvalidated_hardware":
            assert status["homing"]["all"]["allowed"] is True
    assert not moonraker.scripts
    assert not marker.exists()


def test_manual_safety_confirmation_is_required_for_each_new_request(
    live_app: Callable[..., tuple[TestClient, MockMoonraker, Path]],
) -> None:
    client, moonraker, marker = live_app(safety=None, manual_safety_check=True, procedures="all")
    confirmed = {"axes": "all", "operator_confirmed": True}
    headers = {"Idempotency-Key": "manual-homing"}
    with client:
        controls = client.get(f"{BASE}/control-status").json()
        assert controls["operator_confirmation_required"] is True
        assert controls["homing"]["all"]["allowed"] is True
        assert controls["homing"]["z"]["allowed"] is False
        denied = client.post(f"{BASE}/home", json={"axes": "all"}, headers=headers)
        assert denied.status_code == 403
        assert denied.json()["detail"]["code"] == "unsafe_conditions"
        assert not moonraker.scripts
        assert not marker.exists()

        invalid = client.post(f"{BASE}/home", json={**confirmed, "operator_confirmed": "true"})
        assert invalid.status_code == 422

        accepted = client.post(f"{BASE}/home", json=confirmed, headers=headers)
        assert accepted.status_code == 202
        assert poll_operation(client, accepted.headers["Location"])["status"] == "completed"
        assert client.post(f"{BASE}/home", json={"axes": "all"}, headers=headers).json() == (
            accepted.json()
        )
        assert client.post(f"{BASE}/home", json={"axes": "all"}).status_code == 403
    assert moonraker.scripts == ["G28"]


@pytest.mark.parametrize(
    ("safety", "motion_state", "code"),
    [
        (None, "Printing", "invalid_machine_state"),
        (lambda axes, status: False, "Ready", "unsafe_conditions"),
    ],
)
def test_manual_confirmation_still_requires_stationary_state_and_configured_safety_check(
    live_app: Callable[..., tuple[TestClient, MockMoonraker, Path]],
    safety: PhysicalSafetyCheck | None,
    motion_state: str,
    code: str,
) -> None:
    client, moonraker, marker = live_app(safety=safety, manual_safety_check=True)
    moonraker.initial_motion_state = motion_state
    with client:
        response = client.post(f"{BASE}/home", json={"axes": "all", "operator_confirmed": True})
        assert response.json()["detail"]["code"] == code
    assert not moonraker.scripts
    assert not marker.exists()


@pytest.mark.parametrize(
    ("property_name", "value", "code", "http_status"),
    [
        ("connected", False, "device_disconnected", 503),
        ("firmware", "startup", "firmware_not_ready", 503),
        ("initial_motion_state", None, "invalid_machine_state", 409),
        ("initial_motion_state", "Printing", "invalid_machine_state", 409),
    ],
)
def test_live_telemetry_rechecked_on_post(
    live_app: Callable[..., tuple[TestClient, MockMoonraker, Path]],
    property_name: str,
    value: str | bool | None,
    code: str,
    http_status: int,
) -> None:
    client, moonraker, marker = live_app()
    with client:
        assert client.get(f"{BASE}/control-status").json()["homing"]["all"]["allowed"]
        setattr(moonraker, property_name, value)
        response = client.post(f"{BASE}/home", json={"axes": "all"})
        assert response.status_code == http_status
        assert response.json()["detail"]["code"] == code
    assert not moonraker.scripts
    assert not marker.exists()


def test_stale_telemetry_blocks_homing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    original_status = SimulatedDevice.status

    async def old_status(device: SimulatedDevice) -> DeviceStatus:
        status = await original_status(device)
        return status.model_copy(update={"observed_at": now() - timedelta(days=1)})

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(SimulatedDevice, "status", old_status)
    with TestClient(
        create_app(Settings(device_mode="simulation", simulation_commands_enabled=True))
    ) as client:
        response = client.post(f"{BASE}/home", json={"axes": "all"})
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "stale_telemetry"


def test_invalid_requests_and_unknown_operation_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with TestClient(create_app(Settings(device_mode="simulation"))) as client:
        for body in ({"axes": "xy"}, {"axes": "G28"}, {"axes": "all", "script": "G28"}, {}):
            response = client.post(f"{BASE}/home", json=body)
            assert response.status_code == 422
            assert response.json()["detail"]["code"] == "invalid_command"
        missing = client.get(f"{BASE}/operations/{uuid4()}")
        assert missing.status_code == 404
        assert missing.json()["detail"]["code"] == "operation_not_found"


def test_conflicts_and_idempotent_replays(
    live_app: Callable[..., tuple[TestClient, MockMoonraker, Path]],
) -> None:
    client, moonraker, marker = live_app()
    release = Event()
    moonraker.wait_for_release = release
    key = {"Idempotency-Key": "fixture-request"}
    with client:
        response = client.post(f"{BASE}/home", json={"axes": "all"}, headers=key)
        assert response.status_code == 202
        location = response.headers["Location"]
        assert poll_operation(client, location, {"running"})["finished_at"] is None
        assert client.get(f"{BASE}/control-status").json()["operation_in_progress"] is True
        overlap = client.post(f"{BASE}/home", json={"axes": "all"})
        assert overlap.status_code == 409
        assert overlap.json()["detail"]["code"] == "concurrent_operation"
        replay = client.post(f"{BASE}/home", json={"axes": "all"}, headers=key)
        assert replay.json() == response.json()
        conflict = client.post(f"{BASE}/home", json={"axes": "x"}, headers=key)
        assert conflict.json()["detail"]["code"] == "idempotency_conflict"
        release.set()
        assert poll_operation(client, location)["status"] == "completed"
        replay = client.post(f"{BASE}/home", json={"axes": "all"}, headers=key)
        assert replay.json() == response.json()
    assert moonraker.scripts == ["G28"]
    assert not marker.exists()


@pytest.mark.parametrize(
    ("scenario", "code"),
    [
        ("timeout", "homing_timeout"),
        ("lost_response", "moonraker_communication_failure"),
        ("lost_telemetry", "device_disconnected"),
        ("invalid_ack", "moonraker_communication_failure"),
    ],
)
def test_unknown_outcome_inhibits_next_attempt_even_after_restart(
    live_app: Callable[..., tuple[TestClient, MockMoonraker, Path]], scenario: str, code: str
) -> None:
    client, moonraker, marker = live_app(timeout=0.1 if scenario == "timeout" else 2)
    moonraker.before_axes = "xyz"
    moonraker.lose_response = scenario == "lost_response"
    moonraker.disconnect_after = scenario == "lost_telemetry"
    if scenario == "timeout":
        moonraker.wait_for_release = Event()
    if scenario == "invalid_ack":
        moonraker.command_result = "accepted"
    with client:
        response = client.post(f"{BASE}/home", json={"axes": "all"})
        operation = poll_operation(client, response.headers["Location"])
        assert operation["status"] == "unknown"
        assert operation["error_code"] == code
        assert marker.read_text().strip() == operation["operation_id"]
        blocked = client.post(f"{BASE}/home", json={"axes": "all"})
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["code"] == "unknown_operation_outcome"
    assert moonraker.scripts == ["G28"]
    restarted, recovered_connection, _ = live_app()
    with restarted:
        blocked = restarted.post(f"{BASE}/home", json={"axes": "x"})
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["code"] == "unknown_operation_outcome"
    assert not recovered_connection.scripts


def test_home_z_requires_all_axes_even_after_successful_script(
    live_app: Callable[..., tuple[TestClient, MockMoonraker, Path]],
) -> None:
    client, moonraker, marker = live_app()
    moonraker.after_axes = "z"
    with client:
        response = client.post(f"{BASE}/home", json={"axes": "z"})
        operation = poll_operation(client, response.headers["Location"])
        assert operation["status"] == "failed"
        assert operation["error_code"] == "homing_failed"
        assert marker.exists()
        assert client.post(f"{BASE}/home", json={"axes": "x"}).status_code == 409
    assert moonraker.scripts == ["G28 Z"]


@pytest.mark.parametrize(
    ("disconnect", "outcome", "code"),
    [(False, "failed", "homing_failed"), (True, "unknown", "device_disconnected")],
)
def test_simulation_can_model_failure_without_hardware(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, disconnect: bool, outcome: str, code: str
) -> None:
    monkeypatch.chdir(tmp_path)
    initial_status = SimulatedDevice.status
    lost = False

    async def mock_home(executor: SimulatedExecutor, axes: HomingAxes) -> None:
        nonlocal lost
        lost = disconnect

    async def mock_status(device: SimulatedDevice) -> DeviceStatus:
        status = await initial_status(device)
        return status.model_copy(update={"connected": False}) if lost else status

    monkeypatch.setattr(SimulatedExecutor, "home", mock_home)
    monkeypatch.setattr(SimulatedDevice, "status", mock_status)
    with TestClient(
        create_app(Settings(device_mode="simulation", simulation_commands_enabled=True))
    ) as client:
        response = client.post(f"{BASE}/home", json={"axes": "x"})
        operation = poll_operation(client, response.headers["Location"])
        assert operation["status"] == outcome
        assert operation["error_code"] == code
        assert client.post(f"{BASE}/home", json={"axes": "x"}).status_code == 409


def test_shutdown_during_live_dispatch_retains_inhibit_until_reconciled(
    live_app: Callable[..., tuple[TestClient, MockMoonraker, Path]],
) -> None:
    client, moonraker, marker = live_app()
    moonraker.wait_for_release = Event()
    with client:
        response = client.post(f"{BASE}/home", json={"axes": "all"})
        poll_operation(client, response.headers["Location"], {"running"})
        assert marker.exists()
    assert moonraker.scripts == ["G28"]

    restarted, new_transport, _ = live_app()
    with restarted:
        assert restarted.post(f"{BASE}/home", json={"axes": "all"}).status_code == 409
    assert not new_transport.scripts

    # Model an operator clearing the marker after reconciliation, with the backend stopped.
    marker.unlink()
    reconciled, new_transport, _ = live_app()
    with reconciled:
        response = reconciled.post(f"{BASE}/home", json={"axes": "all"})
        assert response.status_code == 202
        assert poll_operation(reconciled, response.headers["Location"])["status"] == "completed"
    assert new_transport.scripts == ["G28"]


def test_moonraker_rejects_untyped_script() -> None:
    async def run() -> None:
        async def unexpected(request: httpx.Request) -> httpx.Response:
            pytest.fail("Untyped input reached HTTP.")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(unexpected), base_url="http://test"
        ) as client:
            with pytest.raises(ControlError, match="Invalid homing axes"):
                untyped_axes: Any = "G28"
                await MoonrakerDevice(client).home(untyped_axes, timeout=2)

    asyncio.run(run())
