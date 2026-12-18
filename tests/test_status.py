import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.devices.commands import HomeAll
from app.devices.errors import ControlError, ControlErrorCode
from app.devices.moonraker import MoonrakerDevice
from app.devices.status import DeviceStatus
from app.main import create_app

pytestmark = pytest.mark.usefixtures("rack_database")


def test_simulation_telemetry_compatibility(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_client(**kwargs: Any) -> None:
        pytest.fail("Simulation tried to create an HTTP client.")

    monkeypatch.setattr(httpx, "AsyncClient", unexpected_client)
    with TestClient(
        create_app(Settings(device_mode="simulation", simulation_commands_enabled=True))
    ) as client:
        assert client.get("/api/v1/health").json()["status"] == "ok"
        status = client.get("/api/v1/devices/p1/status")
        assert status.headers["cache-control"] == "no-store"
        data = status.json()
        assert data["mode"] == "simulation"
        assert data["motion_enabled"] is False
        assert data["homed_axes"] == []
        assert client.post("/api/v1/devices/p1/status").status_code == 405
        invalid = client.post("/api/v1/devices/p1/home")
        assert invalid.status_code == 422
        assert invalid.json()["detail"]["code"] == "invalid_command"


def read_status(handler: Callable[[httpx.Request], httpx.Response]) -> DeviceStatus:
    async def run() -> DeviceStatus:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://test"
        ) as client:
            return await MoonrakerDevice(client).status()

    return asyncio.run(run())


def live_status_handler(request: httpx.Request) -> httpx.Response:
    assert request.method == "GET"
    if request.url.path == "/printer/info":
        return httpx.Response(200, json={"result": {"state": "ready"}})
    assert request.url.path == "/printer/objects/query"
    return httpx.Response(
        200,
        json={
            "result": {
                "status": {
                    "toolhead": {"homed_axes": "xyz", "position": [12, 23, 34, 0]},
                    "print_stats": {"state": "standby"},
                }
            }
        },
    )


def test_live_status() -> None:
    result = read_status(live_status_handler)
    assert result.connected and result.position is not None
    assert result.position.z == 34
    assert result.homed_axes == ["x", "y", "z"]
    assert result.motion_enabled is False


def test_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("test", request=request)

    result = read_status(handler)
    assert not result.connected and result.position is None


def test_invalid_response() -> None:
    result = read_status(lambda _: httpx.Response(200, json={"error": "bad"}))
    assert not result.connected and result.position is None


def test_invalid_object_query_result() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/printer/info":
            return httpx.Response(200, json={"result": {"state": "ready"}})
        return httpx.Response(200, json={"result": []})

    result = read_status(handler)
    assert not result.connected and result.position is None


def test_not_ready() -> None:
    result = read_status(lambda _: httpx.Response(200, json={"result": {"state": "shutdown"}}))
    assert result.connected and result.firmware_state == "shutdown"
    assert result.position is None


def test_live_route_and_controller_only_use_read_endpoints(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return live_status_handler(request)

    original_client = httpx.AsyncClient

    def mock_client(**kwargs: Any) -> httpx.AsyncClient:
        return original_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    monkeypatch.chdir(tmp_path)
    app = create_app(Settings(device_mode="live", simulation_commands_enabled=True))
    with TestClient(app) as client:
        response = client.get("/api/v1/devices/p1/status")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["position"] == {"x": 12, "y": 23, "z": 34}
        assert response.json()["motion_enabled"] is False
        with pytest.raises(ControlError) as error:
            asyncio.run(app.state.controller.execute(HomeAll()))
        assert error.value.code == ControlErrorCode.CONTROL_DISABLED
    assert requests == ["/printer/info", "/printer/objects/query"]
