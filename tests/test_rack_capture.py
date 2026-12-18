import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.devices.commands import HomingAxes
from app.devices.controller import SimulatedExecutor
from app.devices.status import AXES, Position, now
from app.main import create_app

pytestmark = pytest.mark.usefixtures("rack_database")

CAPTURE = "/api/v1/devices/p1/toolhead-position"
RACK = "/api/v1/devices/p1/racks/TU"


@pytest.fixture
def live_settings(tmp_path: Path) -> Settings:
    return Settings(
        device_mode="live",
        homing_inhibit_file=tmp_path / "homing-inhibit",
    )


def mock_moonraker(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    original_client = httpx.AsyncClient

    def mock_client(**kwargs: Any) -> httpx.AsyncClient:
        return original_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)


def telemetry(
    *,
    axes: str = "xyz",
    position: list[float] | None = None,
    velocity: float = 0,
    print_time: float = 100,
    idle: str = "Ready",
    job: str = "standby",
) -> dict[str, Any]:
    return {
        "eventtime": 1234.5,
        "status": {
            "toolhead": {
                "homed_axes": axes,
                "position": position if position is not None else [12.5, 23, 34, 0],
                "print_time": print_time,
                "estimated_print_time": 101,
            },
            "webhooks": {"state": "ready"},
            "idle_timeout": {"state": idle},
            "print_stats": {"state": job},
            "motion_report": {"live_velocity": velocity},
            "gcode_move": {"gcode_position": [2.5, 3, 4], "homing_origin": [10, 20, 30]},
        },
    }


def respond(
    request: httpx.Request, payload: dict[str, Any], *, info_state: str = "ready"
) -> httpx.Response:
    assert request.method == "GET"
    if request.url.path == "/printer/info":
        return httpx.Response(200, json={"result": {"state": info_state}})
    assert request.url.path == "/printer/objects/query"
    assert request.url.params["toolhead"] == "homed_axes,position,print_time,estimated_print_time"
    assert request.url.params["motion_report"] == "live_velocity"
    assert "gcode_move" not in request.url.params
    return httpx.Response(200, json={"result": payload})


def test_live_capture_and_explicit_save(
    live_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    points = iter(([12.5, 23, 34], [17.5, 23, 35], [12.5, 29, 34]))

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/printer/info":
            return respond(request, {})
        return respond(request, telemetry(position=next(points), job="complete"))

    mock_moonraker(monkeypatch, handle)
    with TestClient(create_app(live_settings)) as client:
        started = now()
        a1, a2, b1 = [client.get(CAPTURE) for _ in range(3)]
        assert [response.status_code for response in (a1, a2, b1)] == [200, 200, 200]
        assert a1.headers["cache-control"] == "no-store"
        capture = a1.json()
        assert capture["mode"] == "live"
        assert capture["coordinate_frame"] == "klipper_machine"
        assert capture["coordinates"] == {"x": 12.5, "y": 23, "z": 34}
        assert capture["homed_axes"] == ["x", "y", "z"]
        assert capture["firmware_state"] == "ready"
        assert capture["stationary"] is True
        assert capture["physically_verified"] is False
        assert started <= datetime.fromisoformat(capture["captured_at"]) <= now()
        rack = client.get(RACK).json()
        assert rack["revision"] == 1
        assert rack["references"] == {"a1": None, "a2": None, "b1": None}

        payload = {"a1": capture, "a2": a2.json(), "b1": b1.json()}
        saved = client.put(f"{RACK}/references", json=payload)
        assert saved.status_code == 200
        assert saved.json()["references"]["a1"] == capture["coordinates"]
        assert saved.json()["reference_mode"] == "live"
        assert saved.json()["taught"] is True
        assert saved.json()["physically_verified"] is False


@pytest.mark.parametrize(
    ("inputs", "code", "status"),
    [
        ({"axes": "xy"}, "invalid_machine_state", 409),
        ({"axes": "xxyz"}, "invalid_telemetry", 503),
        ({"position": [1, 2]}, "invalid_telemetry", 503),
        ({"position": [1, 2, "3"]}, "invalid_telemetry", 503),
        ({"position": [1, 2, True]}, "invalid_telemetry", 503),
        ({"idle": "Printing"}, "invalid_machine_state", 409),
        ({"velocity": 4}, "invalid_machine_state", 409),
        ({"print_time": 102}, "invalid_machine_state", 409),
        ({"job": "paused"}, "invalid_machine_state", 409),
        ({"job": "printing"}, "invalid_machine_state", 409),
    ],
)
def test_live_capture_rejects_unconfirmed_state(
    live_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    inputs: dict[str, Any],
    code: str,
    status: int,
) -> None:
    mock_moonraker(monkeypatch, lambda request: respond(request, telemetry(**inputs)))
    with TestClient(create_app(live_settings)) as client:
        response = client.get(CAPTURE)
        assert response.status_code == status
        assert response.json()["detail"]["code"] == code


@pytest.mark.parametrize("unready_at_info", [True, False])
def test_live_capture_rejects_unready_klipper(
    live_settings: Settings, monkeypatch: pytest.MonkeyPatch, unready_at_info: bool
) -> None:
    sample = telemetry()
    sample["status"]["webhooks"]["state"] = "shutdown"
    mock_moonraker(
        monkeypatch,
        lambda request: respond(
            request, sample, info_state="startup" if unready_at_info else "ready"
        ),
    )
    with TestClient(create_app(live_settings)) as client:
        response = client.get(CAPTURE)
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "firmware_not_ready"


def test_capture_rejects_disconnected_moonraker(
    live_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def disconnected(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        raise httpx.ConnectTimeout("Moonraker unavailable", request=request)

    mock_moonraker(monkeypatch, disconnected)
    with TestClient(create_app(live_settings)) as client:
        response = client.get(CAPTURE)
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "device_disconnected"


def test_capture_rejects_stale_telemetry(
    live_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.devices.moonraker.now", lambda: now() - timedelta(minutes=1))
    mock_moonraker(monkeypatch, lambda request: respond(request, telemetry()))
    with TestClient(create_app(live_settings)) as client:
        response = client.get(CAPTURE)
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "stale_telemetry"


def test_capture_rejects_active_operation(
    live_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hold_homing(executor: SimulatedExecutor, axes: HomingAxes) -> None:
        await asyncio.Future()

    monkeypatch.setattr(SimulatedExecutor, "home", hold_homing)
    settings = live_settings.model_copy(
        update={"device_mode": "simulation", "simulation_commands_enabled": True}
    )
    with TestClient(create_app(settings)) as client:
        assert client.post("/api/v1/devices/p1/home", json={"axes": "all"}).status_code == 202
        response = client.get(CAPTURE)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "concurrent_operation"


def test_simulated_capture_cannot_teach_live_rack(
    live_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(live_settings.model_copy(update={"device_mode": "simulation"}))
    with TestClient(app) as client:
        assert client.get(CAPTURE).status_code == 409
        assert (
            client.put(
                RACK, json={"name": "Tip rack", "rack_type": "pipette_tip", "rows": 1, "columns": 1}
            ).status_code
            == 200
        )
        app.state.device.apply_simulated_operation(
            position=Position(x=1, y=2, z=3), homed_axes=AXES
        )
        response = client.get(CAPTURE)
        assert response.status_code == 200
        capture = response.json()
        assert capture["mode"] == "simulation"
        assert capture["coordinate_frame"] == "simulated_machine"
        assert capture["coordinates"] == {"x": 1, "y": 2, "z": 3}
        assert client.put(f"{RACK}/references", json={"a1": capture}).status_code == 200

    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("A rack reference write contacted Moonraker")

    mock_moonraker(monkeypatch, unexpected)
    with TestClient(create_app(live_settings)) as client:
        rack = client.get(RACK).json()
        assert rack["reference_mode"] == "simulation"
        assert rack["taught"] is False
        assert rack["references"]["a1"] is None
        assert client.get(f"{RACK}/positions/A1").status_code == 409

        for payload in (
            {"a1": capture, "manual_machine_coordinates": True},
            {"a1": capture["coordinates"]},
        ):
            assert client.put(f"{RACK}/references", json=payload).status_code == 422
        assert client.get(RACK).json() == rack
