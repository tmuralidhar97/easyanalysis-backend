import asyncio
import json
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
        homing_inhibit_file=tmp_path / "p1-operation",
    )


class MockJogPrinter:
    def __init__(self) -> None:
        self.scripts: list[str] = []
        self.x = 10.0
        self.axes = "xyz"
        self.job = "standby"
        self.fail_dispatch = False
        self.apply_move = True
        self.idle = "Idle"

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.url.path == "/printer/gcode/script"
            self.scripts.append(json.loads(request.content)["script"])
            if self.apply_move:
                self.x += 1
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
                            "position": [self.x, 10, 10],
                            "print_time": 10,
                            "estimated_print_time": 11,
                            "axis_minimum": [0, 0, 0],
                            "axis_maximum": [100, 100, 100],
                        },
                        "print_stats": {"state": self.job},
                        "idle_timeout": {"state": self.idle},
                        "motion_report": {"live_velocity": 0},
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
