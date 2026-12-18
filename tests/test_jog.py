import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.devices.commands import HomingAxes
from app.devices.controller import SimulatedExecutor
from app.devices.status import AXES, Position
from app.main import create_app

pytestmark = pytest.mark.usefixtures("rack_database")

BASE = "/api/v1/devices/p1"
BODY = {"axis": "x", "direction": "positive", "step_mm": 1, "operator_confirmed": True}
KEY = {"Idempotency-Key": "one-jog"}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        device_mode="live",
        machine_control_enabled=True,
        manual_jog_enabled=True,
        manual_jog_xy_speed_mm_s=4,
        manual_jog_z_speed_mm_s=1,
        rack_navigation_safe_z_mm=10,
        homing_inhibit_file=tmp_path / "p1-operation",
    )


class MockJogPrinter:
    def __init__(self) -> None:
        self.scripts: list[str] = []
        self.x = 10.0
        self.z = 10.0
        self.mesh: list[list[float]] = [[]]
        self.axes = "xyz"
        self.job = "standby"
        self.fail_dispatch = False
        self.apply_move = True
        self.idle = "Idle"

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.url.path == "/printer/gcode/script"
            script = json.loads(request.content)["script"]
            self.scripts.append(script)
            if self.apply_move:
                delta = script.splitlines()[3].split()[1]
                if delta.startswith("Z"):
                    self.z += float(delta[1:])
                else:
                    self.x += float(delta[1:])
            if self.fail_dispatch:
                raise httpx.ReadTimeout("Lost response", request=request)
            return httpx.Response(200, json={"result": "ok"})
        if request.url.path == "/printer/info":
            return httpx.Response(200, json={"result": {"state": "ready"}})
        assert request.url.path == "/printer/objects/query"
        assert "axis_minimum" in request.url.params["toolhead"]
        return httpx.Response(
            200,
            json={
                "result": {
                    "eventtime": 1234,
                    "status": {
                        "webhooks": {"state": "ready"},
                        "toolhead": {
                            "homed_axes": self.axes,
                            "position": [self.x, 10, self.z],
                            "print_time": 10,
                            "estimated_print_time": 11,
                            "axis_minimum": [0, 0, 0],
                            "axis_maximum": [100, 100, 100],
                        },
                        "print_stats": {"state": self.job},
                        "idle_timeout": {"state": self.idle},
                        "motion_report": {"live_velocity": 0},
                        "gcode_move": {"position": [self.x, 10, self.z]},
                        "configfile": {"settings": {}},
                        "bed_mesh": {"mesh_matrix": self.mesh},
                    },
                }
            },
        )


@pytest.fixture
def printer(monkeypatch: pytest.MonkeyPatch) -> MockJogPrinter:
    mocked = MockJogPrinter()
    original_client = httpx.AsyncClient

    def mock_client(**kwargs: Any) -> httpx.AsyncClient:
        return original_client(transport=httpx.MockTransport(mocked.handle), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    return mocked


def test_live_jog_and_idempotent_replay(settings: Settings, printer: MockJogPrinter) -> None:
    with TestClient(create_app(settings)) as client:
        status = client.get(f"{BASE}/jog-status").json()
        assert status == {"allowed": True, "reason": None, "operator_confirmation_required": True}
        assert printer.scripts == []
        response = client.post(f"{BASE}/jog", json=BODY, headers=KEY)
        assert response.status_code == 200
        assert response.json() == {"mode": "live", "position": {"x": 11, "y": 10, "z": 10}}
        assert client.post(f"{BASE}/jog", json=BODY, headers=KEY).json() == response.json()
        different = {**BODY, "direction": "negative"}
        assert client.post(f"{BASE}/jog", json=different, headers=KEY).status_code == 409
        assert printer.scripts == [
            (
                "SAVE_GCODE_STATE NAME=p1_manual_jog\nG91\nM220 S100\nG1 X1 F240\nM400\n"
                "RESTORE_GCODE_STATE NAME=p1_manual_jog MOVE=0"
            )
        ]
        assert not settings.homing_inhibit_file.exists()


@pytest.mark.parametrize(
    ("body", "setup", "expected"),
    [
        ({"operator_confirmed": False}, {}, 403),
        ({"step_mm": 0.2}, {}, 422),
        ({"step_mm": True}, {}, 422),
        ({"step_mm": "1"}, {}, 422),
        ({"axis": "e"}, {}, 422),
        ({"axis": "x\nG28"}, {}, 422),
        ({}, {"x": 100}, 403),
        ({}, {"axes": "xy"}, 409),
        ({}, {"job": "paused"}, 409),
        ({}, {"idle": "Printing"}, 409),
    ],
)
def test_rejected_jogs_never_submit(
    settings: Settings,
    printer: MockJogPrinter,
    body: dict[str, Any],
    setup: dict[str, Any],
    expected: int,
) -> None:
    for key, value in setup.items():
        setattr(printer, key, value)
    with TestClient(create_app(settings)) as client:
        assert (
            client.post(f"{BASE}/jog", json={**BODY, **body}, headers=KEY).status_code == expected
        )
    assert printer.scripts == []


def test_live_requires_explicit_enablement(settings: Settings, printer: MockJogPrinter) -> None:
    with TestClient(
        create_app(settings.model_copy(update={"manual_jog_enabled": False}))
    ) as client:
        assert client.get(f"{BASE}/jog-status").json()["allowed"] is False
        assert client.post(f"{BASE}/jog", json=BODY, headers=KEY).status_code == 403
    assert not printer.scripts


@pytest.mark.parametrize(
    ("safe_z", "start_z", "request_body"),
    [(None, 10, BODY), (10, 9.9, BODY), (10, 10.5, {**BODY, "axis": "z", "direction": "negative"})],
)
def test_normal_jog_cannot_enter_or_traverse_below_safe_height(
    settings: Settings,
    printer: MockJogPrinter,
    safe_z: float | None,
    start_z: float,
    request_body: dict[str, object],
) -> None:
    config = settings.model_copy(update={"rack_navigation_safe_z_mm": safe_z})
    printer.z = start_z
    with TestClient(create_app(config)) as client:
        rejected = client.post(f"{BASE}/jog", json=request_body, headers=KEY)
        assert rejected.status_code == 403
        assert rejected.json()["detail"]["code"] == "unsafe_conditions"
        assert not printer.scripts
        upward = client.post(f"{BASE}/jog", json={**BODY, "axis": "z"}, headers=KEY)
        assert upward.status_code == 200
        assert upward.json()["position"]["z"] == pytest.approx(start_z + 1)


def test_explicit_maintenance_allows_supervised_low_clearance_jog(
    settings: Settings, printer: MockJogPrinter
) -> None:
    config = settings.model_copy(update={"p1_low_clearance_maintenance_enabled": True})
    printer.z = 9
    with TestClient(create_app(config)) as client:
        assert client.post(f"{BASE}/jog", json=BODY, headers=KEY).status_code == 200
        assert len(printer.scripts) == 1


def test_live_jog_rejects_coordinate_compensation(
    settings: Settings, printer: MockJogPrinter
) -> None:
    printer.mesh = [[0]]
    with TestClient(create_app(settings)) as client:
        response = client.post(f"{BASE}/jog", json=BODY, headers=KEY)
        assert response.status_code == 403
        assert "bed mesh" in response.json()["detail"]["message"]
        assert not printer.scripts


def test_live_p1_ownership_blocks_other_process_and_releases_on_shutdown(
    settings: Settings,
) -> None:
    command = [
        sys.executable,
        "-c",
        (
            "import sys\nfrom pathlib import Path\nfrom app.devices.ownership import claim_live_p1\n"
            "with claim_live_p1(Path(sys.argv[1])):\n    pass"
        ),
        str(settings.homing_inhibit_file),
    ]
    with TestClient(create_app(settings)):
        competing = subprocess.run(command, check=False, capture_output=True, text=True, timeout=10)
        assert competing.returncode != 0
        assert "Could not acquire live P1 ownership" in competing.stderr
        with (
            pytest.raises(RuntimeError, match="Could not acquire live P1 ownership"),
            TestClient(create_app(settings)),
        ):
            pytest.fail("A second live backend started")
    subsequent = subprocess.run(command, check=False, capture_output=True, text=True, timeout=10)
    assert subsequent.returncode == 0, subsequent.stderr


@pytest.mark.parametrize("fail_dispatch", [True, False])
def test_unknown_jog_survives_restart(
    settings: Settings, printer: MockJogPrinter, fail_dispatch: bool
) -> None:
    printer.fail_dispatch = fail_dispatch
    printer.apply_move = fail_dispatch
    with TestClient(create_app(settings)) as client:
        response = client.post(f"{BASE}/jog", json=BODY, headers=KEY)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "unknown_operation_outcome"
        assert settings.homing_inhibit_file.exists()
    with TestClient(create_app(settings)) as restarted:
        assert restarted.get(f"{BASE}/jog-status").json()["allowed"] is False
        assert restarted.post(f"{BASE}/jog", json=BODY, headers=KEY).status_code == 409
    assert len(printer.scripts) == 1


def test_simulation_jogs_only_the_requested_axis(settings: Settings) -> None:
    app = create_app(
        settings.model_copy(
            update={
                "device_mode": "simulation",
                "simulation_commands_enabled": True,
            }
        )
    )
    with TestClient(app) as client:
        assert client.get(f"{BASE}/jog-status").json()["allowed"] is False
        app.state.device.apply_simulated_operation(
            position=Position(x=0, y=0, z=0), homed_axes=AXES
        )
        assert client.get(f"{BASE}/jog-status").json()["allowed"] is True
        result = client.post(
            f"{BASE}/jog", json={"axis": "z", "direction": "negative", "step_mm": 0.1}, headers=KEY
        )
        assert result.status_code == 200
        assert result.json() == {"mode": "simulation", "position": {"x": 0, "y": 0, "z": -0.1}}


def test_jog_rejected_while_homing(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    async def hold_homing(executor: SimulatedExecutor, axes: HomingAxes) -> None:
        await asyncio.Future()

    monkeypatch.setattr(SimulatedExecutor, "home", hold_homing)
    app = create_app(
        settings.model_copy(
            update={"device_mode": "simulation", "simulation_commands_enabled": True}
        )
    )
    with TestClient(app) as client:
        assert client.post(f"{BASE}/home", json={"axes": "all"}).status_code == 202
        assert client.get(f"{BASE}/jog-status").json()["allowed"] is False
        response = client.post(f"{BASE}/jog", json=BODY, headers=KEY)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "concurrent_operation"
