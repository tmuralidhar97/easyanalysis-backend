import asyncio
import json
import time
from datetime import timedelta
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.automation import AutomationJournal
from app.config import Settings
from app.devices.commands import HomingAxes
from app.devices.controller import SimulatedExecutor
from app.devices.moonraker import MoonrakerDevice
from app.devices.status import AXES, Position, now
from app.main import create_app
from app.rack_database import create_rack_store
from app.schemas.racks import RackReferences
from app.tip_inventory import TipInventoryRow
from app.tip_transfer import TipAttachmentRow

pytestmark = pytest.mark.usefixtures("rack_database")

RACK = "/api/v1/devices/p1/racks/TU"
POSITION = f"{RACK}/positions/B2"
MOVE = f"{POSITION}/move-above"
LOWER = f"{POSITION}/lower"
RAISE = "/api/v1/devices/p1/raise-to-safe-height"
REQUEST = {"expected_revision": 2, "operator_confirmed": True}
REFERENCES = RackReferences(
    a1=Position(x=20, y=30, z=5),
    a2=Position(x=25, y=30, z=5),
    b1=Position(x=20, y=37, z=5),
)


@pytest.fixture
def settings(tmp_path: Path, rack_database: sessionmaker[Session]) -> Settings:
    config = Settings(
        device_mode="live",
        machine_control_enabled=True,
        rack_navigation_enabled=True,
        rack_navigation_safe_z_mm=40,
        rack_navigation_xy_speed_mm_s=20,
        rack_navigation_z_speed_mm_s=2,
        rack_navigation_tolerance_mm=0.1,
        homing_inhibit_file=tmp_path / "p1-operation",
    )
    create_rack_store(rack_database, mode="live").save_references("TU", REFERENCES)
    return config


class NavigationPrinter:
    def __init__(self) -> None:
        self.position = [10.0, 15.0, 12.0]
        self.axes = "xyz"
        self.axis_minimum = [0, 0, 0]
        self.axis_maximum = [100, 100, 100]
        self.job = "standby"
        self.scripts: list[str] = []
        self.events: list[str] = []
        self.fault: str | None = None
        self.post_ack_timeouts = 0
        self.ready = True
        self.live_velocity = 0.0
        self.mesh: object = [[]]
        self.thermal_adjustment: dict[str, object] | None = {"enabled": None}
        self.thermal_configured = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.url.path == "/printer/gcode/script"
            script = json.loads(request.content)["script"]
            self.scripts.append(script)
            if script == "EJECT_PIPETTE\nM400":
                self.events.append("eject")
                return httpx.Response(200, json={"result": "ok"})
            lines = script.splitlines()
            assert lines[:3] == ["SAVE_GCODE_STATE NAME=p1_rack_travel", "G91", "M220 S100"]
            assert lines[-2:] == ["M400", "RESTORE_GCODE_STATE NAME=p1_rack_travel MOVE=0"]
            self.events.append(lines[3])
            if self.fault == "lost_ack":
                raise httpx.ReadTimeout("Lost response", request=request)
            for word in lines[3].split()[1:]:
                axis, distance = word[0], float(word[1:])
                if axis in "XYZ":
                    self.position["XYZ".index(axis)] += distance
            if self.fault == "under_clearance":
                self.position[2] -= 0.05
            if self.fault == "xy_mismatch" and len(self.scripts) == 2:
                self.position[0] += 0.2
            if self.fault == "drift_x":
                self.position[0] += 0.075
            if self.fault == "lost_final_ack" and len(self.scripts) == 3:
                raise httpx.ReadTimeout("Lost final response", request=request)
            return httpx.Response(200, json={"result": "ok"})
        if request.url.path == "/printer/info":
            if self.scripts and self.post_ack_timeouts:
                self.post_ack_timeouts -= 1
                raise httpx.ReadTimeout("Lost telemetry response", request=request)
            return httpx.Response(
                200, json={"result": {"state": "ready" if self.ready else "startup"}}
            )
        assert request.url.path == "/printer/objects/query"
        if "axis_minimum" in request.url.params["toolhead"]:
            assert request.url.params["gcode_move"] == "position"
        self.events.append("telemetry")
        x, y, z = self.position
        return httpx.Response(
            200,
            json={
                "result": {
                    "eventtime": 1234,
                    "status": {
                        "webhooks": {"state": "ready"},
                        "toolhead": {
                            "homed_axes": self.axes,
                            "position": self.position,
                            "print_time": 10,
                            "estimated_print_time": 11,
                            "axis_minimum": self.axis_minimum,
                            "axis_maximum": self.axis_maximum,
                        },
                        "print_stats": {"state": self.job},
                        "idle_timeout": {"state": "Idle"},
                        "motion_report": {"live_velocity": self.live_velocity},
                        "gcode_move": {
                            "position": self.position,
                            "gcode_position": [x - 3, y + 5, z - 7],
                            "homing_origin": [3, -5, 7],
                            "absolute_coordinates": True,
                        },
                        "bed_mesh": {
                            "profile_name": "",
                            "mesh_min": [0.0, 0.0],
                            "mesh_max": [0.0, 0.0],
                            "probed_matrix": [[]],
                            "mesh_matrix": self.mesh,
                            "profiles": {},
                        },
                        **(
                            {"z_thermal_adjust": self.thermal_adjustment}
                            if self.thermal_adjustment is not None
                            else {}
                        ),
                        "configfile": {
                            "settings": {
                                "printer": {"kinematics": "corexy"},
                                **({"z_thermal_adjust": {}} if self.thermal_configured else {}),
                            },
                        },
                    },
                }
            },
        )


@pytest.fixture
def printer(monkeypatch: pytest.MonkeyPatch) -> NavigationPrinter:
    mocked = NavigationPrinter()
    original_client = httpx.AsyncClient

    def mock_client(**kwargs: Any) -> httpx.AsyncClient:
        return original_client(transport=httpx.MockTransport(mocked.handle), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    return mocked


def test_live_lifts_then_traverses_with_offsets(
    settings: Settings, printer: NavigationPrinter
) -> None:
    with TestClient(create_app(settings)) as client:
        response = client.post(MOVE, json=REQUEST)
        assert response.status_code == 200
        result = response.json()
        assert result["mode"] == "live"
        assert result["rack_id"] == "TU"
        assert result["position_id"] == "B2"
        assert result["revision"] == 2
        assert result["target"] == result["position"] == {"x": 25, "y": 37, "z": 40}
        assert result["physically_verified"] is False
        assert client.get(RACK).json()["physically_verified"] is False
        assert client.get(POSITION).json()["coordinates"]["z"] == 5
    assert printer.events == [
        "telemetry",
        "G1 Z28.0 F120",
        "telemetry",
        "G1 X15.0 Y22.0 F1200",
        "telemetry",
    ]
    assert not settings.homing_inhibit_file.exists()


def test_already_above_keeps_current_height(settings: Settings, printer: NavigationPrinter) -> None:
    printer.position[2] = 50
    with TestClient(create_app(settings)) as client:
        response = client.post(MOVE, json=REQUEST)
        assert response.status_code == 200
        assert response.json()["position"]["z"] == 50
    assert printer.events == ["telemetry", "G1 X15.0 Y22.0 F1200", "telemetry"]


@pytest.mark.parametrize("mesh", [[], [[]]])
def test_preview_accepts_inactive_sv08_bed_mesh(
    settings: Settings, printer: NavigationPrinter, mesh: list[list[float]]
) -> None:
    printer.mesh = mesh
    with TestClient(create_app(settings)) as client:
        response = client.get(MOVE)
    assert response.status_code == 200
    assert response.json()["allowed"] is True
    assert not printer.scripts


@pytest.mark.parametrize("mesh", [[[0.0, 0.0]], [[], [0.0]], [[0.1]]])
def test_preview_blocks_any_populated_bed_mesh(
    settings: Settings, printer: NavigationPrinter, mesh: list[list[float]]
) -> None:
    printer.mesh = mesh
    with TestClient(create_app(settings)) as client:
        response = client.get(MOVE)
    assert response.status_code == 200
    assert response.json()["allowed"] is False
    assert response.json()["reason_code"] == "unsafe_conditions"
    assert response.json()["reason"] == "Rack navigation is blocked by an active Klipper bed mesh."
    assert not printer.scripts


@pytest.mark.parametrize("mesh", [None, [0.0], [["0.0"]]])
def test_preview_still_rejects_malformed_mesh(
    settings: Settings, printer: NavigationPrinter, mesh: object
) -> None:
    printer.mesh = mesh
    with TestClient(create_app(settings)) as client:
        response = client.get(MOVE)
    assert response.status_code == 200
    assert response.json()["allowed"] is False
    assert response.json()["reason_code"] == "invalid_telemetry"
    assert response.json()["reason"] == "Moonraker returned invalid P1 rack navigation telemetry."
    assert not printer.scripts


@pytest.mark.parametrize(
    ("configured", "thermal", "code", "reason"),
    [
        (False, {"enabled": None}, None, None),
        (False, None, None, None),
        (False, {}, None, None),
        (True, {"enabled": False}, None, None),
        (True, {"enabled": True}, "unsafe_conditions", "z_thermal_adjust is enabled"),
        (False, {"enabled": True}, "unsafe_conditions", "z_thermal_adjust is enabled"),
        (True, {"enabled": None}, "invalid_telemetry", "z_thermal_adjust is configured"),
        (True, None, "invalid_telemetry", "z_thermal_adjust is configured"),
        (True, {}, "invalid_telemetry", "z_thermal_adjust is configured"),
        (False, {"enabled": "false"}, "invalid_telemetry", "malformed z_thermal_adjust telemetry"),
    ],
)
def test_preview_validates_thermal_adjustment_against_configuration(
    settings: Settings,
    printer: NavigationPrinter,
    configured: bool,
    thermal: dict[str, object] | None,
    code: str | None,
    reason: str | None,
) -> None:
    printer.thermal_adjustment = thermal
    printer.thermal_configured = configured
    with TestClient(create_app(settings)) as client:
        response = client.get(MOVE)
    assert response.status_code == 200
    preview = response.json()
    assert preview["allowed"] is (code is None)
    assert preview["reason_code"] == code
    if reason is None:
        assert preview["reason"] is None
    else:
        assert reason in preview["reason"]
    assert preview["target"] == ({"x": 25, "y": 37, "z": 40} if code is None else None)
    assert not printer.scripts


@pytest.mark.parametrize(("start_z", "target_z", "lift"), [(12, 40, True), (50, 50, False)])
def test_preview_matches_move_without_dispatching(
    settings: Settings, printer: NavigationPrinter, start_z: int, target_z: int, lift: bool
) -> None:
    printer.position[2] = start_z
    with TestClient(create_app(settings)) as client:
        response = client.get(MOVE)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        preview = response.json()
        assert preview == {
            "rack_id": "TU",
            "position_id": "B2",
            "revision": 2,
            "mode": "live",
            "allowed": True,
            "reason": None,
            "reason_code": None,
            "safe_z_mm": 40,
            "current_position": {"x": 10, "y": 15, "z": start_z},
            "target": {"x": 25, "y": 37, "z": target_z},
            "lift_required": lift,
            "physically_verified": False,
        }
        assert not printer.scripts
        assert not settings.homing_inhibit_file.exists()

        moved = client.post(MOVE, json=REQUEST)
        assert moved.status_code == 200
        assert moved.json()["target"] == preview["target"]


@pytest.mark.parametrize(
    ("changes", "axes", "code", "safe_z"),
    [
        ({"rack_navigation_enabled": False}, "xyz", "machine_control_disabled", 40),
        ({"rack_navigation_safe_z_mm": None}, "xyz", "machine_control_disabled", None),
        ({}, "xy", "invalid_machine_state", 40),
    ],
)
def test_preview_reports_blockers(
    settings: Settings,
    printer: NavigationPrinter,
    changes: dict[str, Any],
    axes: str,
    code: str,
    safe_z: int | None,
) -> None:
    printer.axes = axes
    with TestClient(create_app(settings.model_copy(update=changes))) as client:
        response = client.get(MOVE)
        assert response.status_code == 200
        preview = response.json()
        assert preview["allowed"] is False
        assert preview["reason_code"] == code
        assert preview["reason"]
        assert preview["safe_z_mm"] == safe_z
        assert preview["current_position"] is preview["target"] is preview["lift_required"] is None
    assert not printer.scripts


@pytest.mark.parametrize(
    ("path", "body", "setup", "code", "status"),
    [
        (MOVE, {"expected_revision": 1}, {}, "rack_revision_conflict", 409),
        (MOVE, {"operator_confirmed": False}, {}, "unsafe_conditions", 403),
        (MOVE, {"x": 20}, {}, "invalid_command", 422),
        (f"{RACK}/positions/Z99/move-above", {}, {}, "invalid_command", 422),
        (MOVE, {}, {"axes": "xy"}, "invalid_machine_state", 409),
        (MOVE, {}, {"axis_maximum": [100, 100, 35]}, "unsafe_conditions", 403),
        (MOVE, {}, {"axis_maximum": [24, 100, 100]}, "unsafe_conditions", 403),
        (MOVE, {}, {"job": "paused"}, "invalid_machine_state", 409),
        (MOVE, {}, {"ready": False}, "firmware_not_ready", 503),
        (MOVE, {}, {"mesh": [[0.1]]}, "unsafe_conditions", 403),
    ],
)
def test_invalid_requests_never_submit_motion(
    settings: Settings,
    printer: NavigationPrinter,
    path: str,
    body: dict[str, Any],
    setup: dict[str, Any],
    code: str,
    status: int,
) -> None:
    for key, value in setup.items():
        setattr(printer, key, value)
    with TestClient(create_app(settings)) as client:
        response = client.post(path, json={**REQUEST, **body})
        assert response.status_code == status
        assert response.json()["detail"]["code"] == code
    assert not printer.scripts


@pytest.mark.parametrize(
    "changes",
    [
        {"rack_navigation_enabled": False},
        {"rack_navigation_safe_z_mm": None},
        {"rack_navigation_xy_speed_mm_s": None},
        {"rack_navigation_tolerance_mm": None},
        {"machine_control_enabled": False},
    ],
)
def test_navigation_requires_enablement_and_configuration(
    settings: Settings, printer: NavigationPrinter, changes: dict[str, Any]
) -> None:
    with TestClient(create_app(settings.model_copy(update=changes))) as client:
        assert client.post(MOVE, json=REQUEST).status_code == 403
    assert printer.events == []


def test_navigation_rejects_stale_telemetry(
    settings: Settings, printer: NavigationPrinter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.devices.moonraker.now", lambda: now() - timedelta(minutes=1))
    with TestClient(create_app(settings)) as client:
        response = client.post(MOVE, json=REQUEST)
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "stale_telemetry"
    assert not printer.scripts


def test_live_navigation_rejects_simulated_references(
    settings: Settings, printer: NavigationPrinter, rack_database: sessionmaker[Session]
) -> None:
    store = create_rack_store(rack_database, mode="simulation")
    rack = store.save_references("TU", REFERENCES)
    with TestClient(create_app(settings)) as client:
        response = client.post(MOVE, json={**REQUEST, "expected_revision": rack.revision})
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "rack_not_taught"
    assert printer.events == []


@pytest.mark.parametrize(
    ("fault", "commands"), [("lost_ack", 1), ("under_clearance", 1), ("xy_mismatch", 2)]
)
def test_fault_stops_sequence_and_keeps_inhibit(
    settings: Settings, printer: NavigationPrinter, fault: str, commands: int
) -> None:
    printer.fault = fault
    with TestClient(create_app(settings)) as client:
        response = client.post(MOVE, json=REQUEST)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "unknown_operation_outcome"
        assert settings.homing_inhibit_file.exists()
    with TestClient(create_app(settings)) as client:
        assert client.post(MOVE, json=REQUEST).status_code == 409
    assert len(printer.scripts) == commands


def test_simulation_and_operation_conflict(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    simulation = settings.model_copy(
        update={"device_mode": "simulation", "simulation_commands_enabled": True}
    )
    app = create_app(simulation)
    with TestClient(app) as client:
        app.state.device.apply_simulated_operation(
            position=Position(x=10, y=15, z=12), homed_axes=AXES
        )
        response = client.post(MOVE, json=REQUEST)
        assert response.status_code == 200
        assert response.json()["mode"] == "simulation"
        assert response.json()["position"] == {"x": 25, "y": 37, "z": 40}

    async def hold_homing(executor: SimulatedExecutor, axes: HomingAxes) -> None:
        await asyncio.Future()

    monkeypatch.setattr(SimulatedExecutor, "home", hold_homing)
    with TestClient(create_app(simulation)) as client:
        assert client.post("/api/v1/devices/p1/home", json={"axes": "all"}).status_code == 202
        preview = client.get(MOVE)
        assert preview.status_code == 200
        assert preview.json()["reason_code"] == "concurrent_operation"
        assert preview.json()["target"] is None
        response = client.post(MOVE, json=REQUEST)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "concurrent_operation"
        for path, body in ((LOWER, REQUEST), (RAISE, {"operator_confirmed": True})):
            response = client.post(path, json=body)
            assert response.status_code == 409
            assert response.json()["detail"]["code"] == "concurrent_operation"


def test_lower_and_raise_are_z_only(settings: Settings, printer: NavigationPrinter) -> None:
    printer.position = [25.05, 37, 40]
    with TestClient(create_app(settings)) as client:
        response = client.post(LOWER, json=REQUEST)
        assert response.status_code == 200
        lowered = response.json()
        assert lowered["position"] == lowered["target"] == {"x": 25.05, "y": 37, "z": 5}
        assert (lowered["rack_id"], lowered["position_id"], lowered["revision"]) == ("TU", "B2", 2)
        assert lowered["moved"] is True
        assert lowered["physically_verified"] is False

        response = client.post(RAISE, json={"operator_confirmed": True})
        assert response.status_code == 200
        raised = response.json()
        assert raised["position"] == raised["target"] == {"x": 25.05, "y": 37, "z": 40}
        assert raised["moved"] is True
        assert raised["physically_verified"] is False
        assert client.get(POSITION).json()["physically_verified"] is False
        assert not settings.homing_inhibit_file.exists()
    assert printer.events == [
        "telemetry",
        "G1 Z-35.0 F120",
        "telemetry",
        "telemetry",
        "G1 Z35.0 F120",
        "telemetry",
    ]


@pytest.mark.parametrize("start_z", [40, 55])
def test_raise_leaves_toolhead_at_or_above_safe_height(
    settings: Settings, printer: NavigationPrinter, start_z: int
) -> None:
    printer.position[2] = start_z
    with TestClient(create_app(settings)) as client:
        response = client.post(RAISE, json={"operator_confirmed": True})
        assert response.status_code == 200
        assert response.json()["position"]["z"] == start_z
        assert response.json()["moved"] is False
        assert not settings.homing_inhibit_file.exists()
    assert printer.events == ["telemetry"]


@pytest.mark.parametrize(
    ("body", "setup", "code", "status"),
    [
        ({"operator_confirmed": False}, {}, "unsafe_conditions", 403),
        ({"expected_revision": 1}, {}, "rack_revision_conflict", 409),
        ({"z": 10}, {}, "invalid_command", 422),
        ({}, {"position": [25.2, 37, 40]}, "unsafe_conditions", 403),
        ({}, {"position": [25, 37, 39.95]}, "unsafe_conditions", 403),
        ({}, {"axis_minimum": [0, 0, 6]}, "unsafe_conditions", 403),
        ({}, {"axes": "xy"}, "invalid_machine_state", 409),
        ({}, {"job": "paused"}, "invalid_machine_state", 409),
    ],
)
def test_lower_rejects_unsafe_requests_before_command(
    settings: Settings,
    printer: NavigationPrinter,
    body: dict[str, Any],
    setup: dict[str, Any],
    code: str,
    status: int,
) -> None:
    printer.position = [25, 37, 40]
    for key, value in setup.items():
        setattr(printer, key, value)
    with TestClient(create_app(settings)) as client:
        response = client.post(LOWER, json={**REQUEST, **body})
        assert response.status_code == status
        assert response.json()["detail"]["code"] == code
    assert not printer.scripts


def test_raise_rejects_unconfirmed_path_and_out_of_bounds_height(
    settings: Settings, printer: NavigationPrinter
) -> None:
    printer.axis_maximum[2] = 35
    with TestClient(create_app(settings)) as client:
        for confirmed in (False, True):
            response = client.post(RAISE, json={"operator_confirmed": confirmed})
            assert response.status_code == 403
            assert response.json()["detail"]["code"] == "unsafe_conditions"
    assert not printer.scripts


@pytest.mark.parametrize(
    ("path", "body", "start_z", "fault"),
    [(LOWER, REQUEST, 40, "drift_x"), (RAISE, {"operator_confirmed": True}, 12, "under_clearance")],
)
def test_vertical_completion_requires_rack_xy_or_minimum_clearance(
    settings: Settings,
    printer: NavigationPrinter,
    path: str,
    body: dict[str, Any],
    start_z: int,
    fault: str,
) -> None:
    printer.position = [25.05, 37, start_z]
    printer.fault = fault
    with TestClient(create_app(settings)) as client:
        response = client.post(path, json=body)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "unknown_operation_outcome"
        assert settings.homing_inhibit_file.exists()
        assert client.post(RAISE, json={"operator_confirmed": True}).status_code == 409
    assert len(printer.scripts) == 1


def test_vertical_travel_in_simulation(settings: Settings) -> None:
    simulation = settings.model_copy(
        update={"device_mode": "simulation", "simulation_commands_enabled": True}
    )
    app = create_app(simulation)
    with TestClient(app) as client:
        app.state.device.apply_simulated_operation(
            position=Position(x=25, y=37, z=40), homed_axes=AXES
        )
        lowered = client.post(LOWER, json=REQUEST)
        assert lowered.status_code == 200
        assert lowered.json()["mode"] == "simulation"
        assert lowered.json()["position"] == {"x": 25, "y": 37, "z": 5}
        raised = client.post(RAISE, json={"operator_confirmed": True})
        assert raised.status_code == 200
        assert raised.json()["mode"] == "simulation"
        assert raised.json()["position"] == {"x": 25, "y": 37, "z": 40}


def test_vertical_previews_report_eligible_moves_and_no_op(
    settings: Settings, printer: NavigationPrinter
) -> None:
    printer.position = [25, 37, 45]
    with TestClient(create_app(settings)) as client:
        lower = client.get(LOWER)
        assert lower.status_code == 200
        assert lower.headers["cache-control"] == "no-store"
        assert lower.json()["allowed"] is True
        assert lower.json()["revision"] == 2
        assert lower.json()["target"] == {"x": 25, "y": 37, "z": 5}
        assert lower.json()["movement_required"] is True
        raise_preview = client.get(RAISE).json()
        assert raise_preview["allowed"] is True
        assert raise_preview["movement_required"] is False
        assert raise_preview["target"] == {"x": 25, "y": 37, "z": 45}

        printer.position = [25, 37, 5]
        lower = client.get(LOWER).json()
        assert lower["allowed"] is False
        assert lower["reason_code"] == "unsafe_conditions"
        assert lower["target"] is None
        assert client.get(RAISE).json()["target"] == {"x": 25, "y": 37, "z": 40}
    assert not settings.homing_inhibit_file.exists()
    assert not printer.scripts


def test_single_action_moves_to_first_tip_then_uses_local_clearance(
    settings: Settings, printer: NavigationPrinter
) -> None:
    printer.live_velocity = -4.440892098500626e-16
    first = f"{RACK}/positions/A1/move-to"
    next_tip = f"{RACK}/positions/A5/move-to"
    with TestClient(create_app(settings)) as client:
        preview = client.get(first).json()
        assert preview["allowed"] is True
        assert preview["travel_z_mm"] == 40
        assert preview["target"] == {"x": 20, "y": 30, "z": 5}
        assert not printer.scripts
        response = client.post(first, json=REQUEST)
        assert response.status_code == 200
        assert response.json()["position"] == preview["target"]
        assert response.json()["physically_verified"] is False

        printer.events.clear()
        preview = client.get(next_tip, params={"from_position_id": "A1"}).json()
        assert preview["allowed"] is True
        assert preview["travel_z_mm"] == 15
        assert preview["target"] == {"x": 40, "y": 30, "z": 5}
        assert printer.events == ["telemetry"]
        response = client.post(next_tip, json={**REQUEST, "from_position_id": "A1"})
        assert response.status_code == 200
        assert response.json()["position"] == preview["target"]
        assert [event for event in printer.events if event != "telemetry"] == [
            "G1 Z10.0 F120",
            "G1 X20.0 F1200",
            "G1 Z-10.0 F120",
        ]
    assert not settings.homing_inhibit_file.exists()


def test_motion_velocity_still_blocks_navigation(
    settings: Settings, printer: NavigationPrinter
) -> None:
    printer.live_velocity = 0.000001
    with TestClient(create_app(settings)) as client:
        preview = client.get(MOVE).json()
        assert preview["allowed"] is False
        assert preview["reason_code"] == "invalid_machine_state"
        assert client.post(MOVE, json=REQUEST).status_code == 409
    assert not printer.scripts


def test_single_action_rejects_assumed_source_and_stops_after_failed_lift(
    settings: Settings, printer: NavigationPrinter
) -> None:
    path = f"{RACK}/positions/A5/move-to"
    payload = {**REQUEST, "from_position_id": "A1"}
    with TestClient(create_app(settings)) as client:
        preview = client.get(path, params={"from_position_id": "A1"}).json()
        assert preview["allowed"] is False
        assert preview["target"] is None
        assert client.post(path, json=payload).status_code == 403
        assert not printer.scripts

        printer.position = [20, 30, 5]
        printer.fault = "under_clearance"
        response = client.post(path, json=payload)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "unknown_operation_outcome"
        assert len(printer.scripts) == 1
        assert settings.homing_inhibit_file.exists()


def test_local_clearance_uses_higher_destination_on_sloped_rack_in_simulation(
    settings: Settings, rack_database: sessionmaker[Session]
) -> None:
    simulation = settings.model_copy(
        update={"device_mode": "simulation", "simulation_commands_enabled": True}
    )
    sloped = REFERENCES.model_copy(update={"a2": Position(x=25, y=30, z=6)})
    store = create_rack_store(rack_database, mode="simulation")
    rack = store.save_references("TU", sloped)
    path = f"{RACK}/positions/A5/move-to"
    app = create_app(simulation)
    with TestClient(app) as client:
        app.state.device.apply_simulated_operation(position=sloped.a1, homed_axes=AXES)
        preview = client.get(path, params={"from_position_id": "A1"}).json()
        assert preview["allowed"] is True
        assert preview["travel_z_mm"] == 19
        response = client.post(
            path,
            json={**REQUEST, "from_position_id": "A1", "expected_revision": rack.revision},
        )
        assert response.status_code == 200
        assert response.json()["position"] == {"x": 40, "y": 30, "z": 9}


SAMPLE = "/api/v1/devices/p1/racks/U/positions/A2"
CUVETTE = "/api/v1/devices/p1/racks/Q/positions/B2"
SAMPLE_REFERENCES = RackReferences(
    a1=Position(x=40, y=20, z=10),
    a2=Position(x=45, y=20, z=11),
    b1=Position(x=40, y=25, z=10),
)
CUVETTE_REFERENCES = RackReferences(
    a1=Position(x=60, y=50, z=8),
    a2=Position(x=66, y=50, z=8),
    b1=Position(x=60, y=56, z=9),
)


@pytest.fixture
def working_settings(settings: Settings, rack_database: sessionmaker[Session]) -> Settings:
    store = create_rack_store(rack_database, mode="live")
    sample = store.save_references("U", SAMPLE_REFERENCES)
    cuvette = store.save_references("Q", CUVETTE_REFERENCES)
    tip_rack_revision = store.get("TU").revision
    with rack_database.begin() as session:
        updated_at = now().replace(tzinfo=None)
        session.add(
            TipInventoryRow(rack_id="TU", position_id="A1", status="in_use", updated_at=updated_at)
        )
        session.flush()
        session.add(
            TipAttachmentRow(
                id=1,
                status="attached",
                rack_id="TU",
                position_id="A1",
                rack_revision=tip_rack_revision,
                updated_at=updated_at,
            )
        )
    return settings.model_copy(
        update={
            "p1_sample_working_height_verified_revision": sample.revision,
            "p1_cuvette_working_height_verified_revision": cuvette.revision,
        }
    )


def test_working_approaches_and_retraction_use_verified_paths(
    working_settings: Settings, printer: NavigationPrinter
) -> None:
    with TestClient(create_app(working_settings)) as client:
        sample_preview = client.get(f"{SAMPLE}/move-to").json()
        assert sample_preview["allowed"] is True
        assert sample_preview["target"] == {"x": 45, "y": 20, "z": 11}
        sample = client.post(f"{SAMPLE}/approach", json=REQUEST)
        assert sample.status_code == 200
        assert sample.json()["position"] == sample_preview["target"]
        assert sample.json()["physically_verified"] is False
        assert printer.events == [
            "telemetry",
            "telemetry",
            "G1 Z28.0 F120",
            "telemetry",
            "G1 X35.0 Y5.0 F1200",
            "telemetry",
            "G1 Z-29.0 F120",
            "telemetry",
        ]
        retracted = client.post(RAISE, json={"operator_confirmed": True})
        assert retracted.status_code == 200
        assert retracted.json()["position"] == {"x": 45, "y": 20, "z": 40}
        printer.events.clear()
        cuvette = client.post(f"{CUVETTE}/approach", json=REQUEST)
        assert cuvette.status_code == 200
        assert cuvette.json()["position"] == {"x": 66, "y": 56, "z": 9}
        assert [event for event in printer.events if event != "telemetry"] == [
            "G1 X21.0 Y36.0 F1200",
            "G1 Z-31.0 F120",
        ]
        assert client.get("/api/v1/devices/p1/tip-attachment").json()["status"] == "attached"
    assert not working_settings.homing_inhibit_file.exists()


@pytest.mark.parametrize("verified_revision", [None, 1])
def test_working_descent_requires_current_verified_revision_on_all_entry_points(
    working_settings: Settings, printer: NavigationPrinter, verified_revision: int | None
) -> None:
    unapproved = working_settings.model_copy(
        update={"p1_sample_working_height_verified_revision": verified_revision}
    )
    with TestClient(create_app(unapproved)) as client:
        for action in ("move-to", "lower"):
            preview = client.get(f"{SAMPLE}/{action}").json()
            assert preview["allowed"] is False
            assert preview["reason_code"] == "unvalidated_hardware"
            assert client.post(f"{SAMPLE}/{action}", json=REQUEST).status_code == 403
        assert client.post(f"{SAMPLE}/approach", json=REQUEST).status_code == 403
        assert client.get(f"{SAMPLE}/move-above").json()["allowed"] is True
    assert not printer.scripts


def test_approach_rejects_stale_request_out_of_bounds_and_invalid_motion_state(
    working_settings: Settings, printer: NavigationPrinter
) -> None:
    with TestClient(create_app(working_settings)) as client:
        assert (
            client.post(f"{SAMPLE}/approach", json={**REQUEST, "expected_revision": 1}).status_code
            == 409
        )
        assert (
            client.post(
                f"{SAMPLE}/approach", json={**REQUEST, "operator_confirmed": False}
            ).status_code
            == 403
        )
        assert (
            client.post(f"{SAMPLE.replace('/A2', '/C1')}/approach", json=REQUEST).status_code == 422
        )
        printer.axes = "xy"
        assert client.post(f"{CUVETTE}/approach", json=REQUEST).status_code == 409
        printer.axes = "xyz"
        printer.mesh = [["invalid"]]
        assert client.post(f"{CUVETTE}/approach", json=REQUEST).status_code == 503
    assert not printer.scripts


@pytest.mark.parametrize("attachment", ["unresolved", "empty", "unknown"])
def test_approach_requires_a_confirmed_tip(
    working_settings: Settings,
    printer: NavigationPrinter,
    rack_database: sessionmaker[Session],
    attachment: str,
) -> None:
    with rack_database.begin() as session:
        row = session.get(TipAttachmentRow, 1)
        assert row is not None
        if attachment == "unknown":
            session.delete(row)
        else:
            row.status = attachment
    with TestClient(create_app(working_settings)) as client:
        response = client.post(f"{CUVETTE}/approach", json=REQUEST)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "tip_attachment_conflict"
    assert not printer.scripts


def test_failed_horizontal_approach_inhibits_movement_across_restart(
    working_settings: Settings, printer: NavigationPrinter
) -> None:
    printer.fault = "xy_mismatch"
    with TestClient(create_app(working_settings)) as client:
        response = client.post(f"{SAMPLE}/approach", json=REQUEST)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "unknown_operation_outcome"
        assert len(printer.scripts) == 2
        assert printer.position[2] == 40
    with TestClient(create_app(working_settings)) as restarted:
        assert restarted.post(f"{CUVETTE}/approach", json=REQUEST).status_code == 409
        assert restarted.post(RAISE, json={"operator_confirmed": True}).status_code == 409
    assert len(printer.scripts) == 2
    assert working_settings.homing_inhibit_file.exists()


def test_acknowledged_approach_retries_telemetry_without_replaying_motion(
    working_settings: Settings, printer: NavigationPrinter
) -> None:
    printer.post_ack_timeouts = 1
    with TestClient(create_app(working_settings)) as client:
        response = client.post(f"{SAMPLE}/approach", json=REQUEST)
        assert response.status_code == 200
        assert response.json()["position"] == {"x": 45, "y": 20, "z": 11}
        assert len(printer.scripts) == 3
        assert not working_settings.homing_inhibit_file.exists()
        response = client.post(f"{CUVETTE}/approach", json=REQUEST)
        assert response.status_code == 200
        assert response.json()["position"] == {"x": 66, "y": 56, "z": 9}
        assert len(printer.scripts) == 6


def test_approach_reports_the_cause_of_a_required_reconciliation(
    working_settings: Settings, printer: NavigationPrinter
) -> None:
    printer.fault = "under_clearance"
    with TestClient(create_app(working_settings)) as client:
        response = client.post(f"{SAMPLE}/approach", json=REQUEST)
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["code"] == "unknown_operation_outcome"
        assert "below the required clearance" in detail["message"]
        assert len(printer.scripts) == 1
        assert working_settings.homing_inhibit_file.exists()


def test_reteaching_requires_working_height_reverification(
    working_settings: Settings, printer: NavigationPrinter, rack_database: sessionmaker[Session]
) -> None:
    store = create_rack_store(rack_database, mode="live")
    updated = store.save_references(
        "Q", CUVETTE_REFERENCES.model_copy(update={"a2": Position(x=66, y=50, z=10)})
    )
    with TestClient(create_app(working_settings)) as client:
        response = client.post(
            f"{CUVETTE}/approach", json={**REQUEST, "expected_revision": updated.revision}
        )
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "unvalidated_hardware"
    assert not printer.scripts


def test_low_clearance_maintenance_blocks_only_working_descents(
    working_settings: Settings, printer: NavigationPrinter
) -> None:
    maintenance = working_settings.model_copy(update={"p1_low_clearance_maintenance_enabled": True})
    with TestClient(create_app(maintenance)) as client:
        for position in (SAMPLE, CUVETTE):
            preview = client.get(f"{position}/move-to").json()
            assert preview["allowed"] is False
            assert preview["reason_code"] == "machine_control_disabled"
            for action in ("approach", "move-to", "lower"):
                assert client.post(f"{position}/{action}", json=REQUEST).status_code == 403
        assert not printer.scripts
        response = client.post(f"{SAMPLE}/move-above", json=REQUEST)
        assert response.status_code == 200
        assert response.json()["position"]["z"] == 40


AUTOMATION = "/api/v1/devices/p1/automation"
DRY_RUN = {
    "tu": {"position_id": "A1", "expected_revision": 2},
    "u": {"position_id": "A2", "expected_revision": 2},
    "q": {"position_id": "B2", "expected_revision": 2},
    "operator_confirmed": True,
}


@pytest.fixture
def dry_run_settings(working_settings: Settings, rack_database: sessionmaker[Session]) -> Settings:
    with rack_database.begin() as session:
        attachment = session.get(TipAttachmentRow, 1)
        tip = session.get(TipInventoryRow, ("TU", "A1"))
        assert attachment is not None and tip is not None
        attachment.status = "empty"
        attachment.rack_id, attachment.position_id, attachment.rack_revision = None, None, None
        tip.status = "available"
    return working_settings.model_copy(update={"p1_tip_transfer_enabled": True})


def _wait_automation(client: TestClient, predicate: Any) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    status = None
    while time.monotonic() < deadline:
        status = client.get(AUTOMATION).json()
        if status is not None and predicate(status):
            return status
        time.sleep(0.01)
    pytest.fail(f"Timed out waiting for P1 automation. Last status: {status}")


def _waiting_automation(client: TestClient, step: str) -> dict[str, Any]:
    return _wait_automation(
        client,
        lambda status: status["current_step"] == step and status["waiting_for_confirmation"],
    )


def _confirm_automation(
    client: TestClient, status: dict[str, Any], *, success: bool = True
) -> None:
    response = client.post(
        f"{AUTOMATION}/{status['run_id']}/confirm",
        json={"operation_id": status["confirmation_operation_id"], "successful": success},
    )
    assert response.status_code == 202, response.text


def test_complete_dry_run_uses_working_z_and_returns_original_tip(
    dry_run_settings: Settings, printer: NavigationPrinter, rack_database: sessionmaker[Session]
) -> None:
    with TestClient(create_app(dry_run_settings)) as client:
        accepted = client.post(AUTOMATION, json=DRY_RUN)
        assert accepted.status_code == 202, accepted.text
        pickup = _waiting_automation(client, "confirm_attachment")
        assert client.post(AUTOMATION, json=DRY_RUN).status_code == 409
        assert client.post(f"{SAMPLE}/approach", json=REQUEST).status_code == 409
        assert client.post(RAISE, json={"operator_confirmed": True}).status_code == 409
        assert (
            client.put(
                "/api/v1/devices/p1/racks/U",
                json={"name": "new", "rack_type": "original_sample", "rows": 2, "columns": 6},
            ).status_code
            == 409
        )
        _confirm_automation(client, pickup)
        returned = _waiting_automation(client, "confirm_return")
        assert returned["skipped_steps"] == ["aspiration", "dispensing"]
        assert printer.position == [20, 30, 40]
        assert [event for event in printer.events if event != "telemetry"] == [
            "G1 Z28.0 F120",
            "G1 X10.0 Y15.0 F1200",
            "G1 Z-35.0 F120",
            "G1 Z35.0 F120",
            "G1 X25.0 Y-10.0 F1200",
            "G1 Z-29.0 F120",
            "G1 Z29.0 F120",
            "G1 X21.0 Y36.0 F1200",
            "G1 Z-31.0 F120",
            "G1 Z31.0 F120",
            "G1 X-46.0 Y-26.0 F1200",
            "G1 Z-35.0 F120",
            "eject",
            "G1 Z35.0 F120",
        ]
        _confirm_automation(client, returned)
        finished = _wait_automation(client, lambda status: status["state"] == "completed")
        assert finished["run_id"] == accepted.json()["run_id"]
        assert finished["completed_steps"][-1] == "confirm_return"
        assert not finished["motion_may_be_active"]
    with rack_database() as session:
        tip = session.get(TipInventoryRow, ("TU", "A1"))
        assert tip is not None and tip.status == "used"


def test_dry_run_preflight_rejects_bad_positions_and_unverified_heights(
    dry_run_settings: Settings, printer: NavigationPrinter
) -> None:
    with TestClient(create_app(dry_run_settings)) as client:
        for rack in ("tu", "u", "q"):
            invalid = {**DRY_RUN, rack: {"position_id": "A99", "expected_revision": 2}}
            assert client.post(AUTOMATION, json=invalid).status_code == 422
    unverified = dry_run_settings.model_copy(
        update={"p1_cuvette_working_height_verified_revision": None}
    )
    with TestClient(create_app(unverified)) as client:
        response = client.post(AUTOMATION, json=DRY_RUN)
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "unvalidated_hardware"
    assert not printer.scripts


def test_failed_attachment_stops_dry_run(
    dry_run_settings: Settings, printer: NavigationPrinter
) -> None:
    with TestClient(create_app(dry_run_settings)) as client:
        assert client.post(AUTOMATION, json=DRY_RUN).status_code == 202
        status = _waiting_automation(client, "confirm_attachment")
        _confirm_automation(client, status, success=False)
        failed = _wait_automation(client, lambda status: status["state"] == "unresolved")
        assert failed["error"]["code"] == "tip_attachment_conflict"
        assert not failed["motion_may_be_active"]
        assert client.get("/api/v1/devices/p1/tip-attachment").json()["position_id"] == "A1"
    assert len(printer.scripts) == 4


def test_failed_approach_keeps_attachment_and_never_issues_return(
    dry_run_settings: Settings, printer: NavigationPrinter
) -> None:
    with TestClient(create_app(dry_run_settings)) as client:
        assert client.post(AUTOMATION, json=DRY_RUN).status_code == 202
        status = _waiting_automation(client, "confirm_attachment")
        printer.fault = "lost_ack"
        _confirm_automation(client, status)
        failed = _wait_automation(client, lambda status: status["state"] == "unresolved")
        assert failed["current_step"] == "approach_sample"
        assert failed["motion_may_be_active"]
        assert dry_run_settings.homing_inhibit_file.exists()
        assert client.get("/api/v1/devices/p1/tip-attachment").json()["status"] == "attached"
    assert len(printer.scripts) == 5
    assert "eject" not in printer.events


def test_dry_run_stop_waits_for_current_command_and_blocks_next_dispatch(
    dry_run_settings: Settings, printer: NavigationPrinter, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = Event(), Event()
    navigate = MoonrakerDevice.navigate_relative

    async def hold_move(device: MoonrakerDevice, delta: Position, speed: float) -> None:
        started.set()
        assert await asyncio.to_thread(release.wait, 5)
        await navigate(device, delta, speed)

    monkeypatch.setattr(MoonrakerDevice, "navigate_relative", hold_move)
    with TestClient(create_app(dry_run_settings)) as client:
        accepted = client.post(AUTOMATION, json=DRY_RUN).json()
        try:
            assert started.wait(5)
            response = client.post(f"{AUTOMATION}/{accepted['run_id']}/stop")
            assert response.status_code == 202
            assert response.json()["motion_may_be_active"]
            assert response.json()["stop_requested"]
        finally:
            release.set()
        stopped = _wait_automation(client, lambda status: status["state"] == "unresolved")
        assert not stopped["motion_may_be_active"]
    assert len(printer.scripts) == 1


def test_interrupted_automation_is_reported_without_resuming(
    dry_run_settings: Settings, printer: NavigationPrinter, rack_database: sessionmaker[Session]
) -> None:
    with TestClient(create_app(dry_run_settings)) as client:
        assert client.post(AUTOMATION, json=DRY_RUN).status_code == 202
        waiting = _waiting_automation(client, "confirm_attachment")
    # A hard restart can leave the journal exactly as it was before graceful shutdown.
    with rack_database.begin() as session:
        journal = session.get(AutomationJournal, "live")
        assert journal is not None
        journal.snapshot = waiting
    with TestClient(create_app(dry_run_settings)) as client:
        restarted = client.get(AUTOMATION).json()
        assert restarted["run_id"] == waiting["run_id"]
        assert restarted["state"] == "unresolved"
        assert not restarted["waiting_for_confirmation"]
        assert (
            client.get("/api/v1/devices/p1/tip-attachment").json()["status"]
            == "awaiting_confirmation"
        )
        assert client.post(AUTOMATION, json=DRY_RUN).status_code == 409
    assert len(printer.scripts) == 4


def test_stop_while_awaiting_inspection_releases_lock_without_resuming(
    dry_run_settings: Settings, printer: NavigationPrinter
) -> None:
    with TestClient(create_app(dry_run_settings)) as client:
        assert client.post(AUTOMATION, json=DRY_RUN).status_code == 202
        waiting = _waiting_automation(client, "confirm_attachment")
        wrong = client.post(
            f"{AUTOMATION}/{waiting['run_id']}/confirm",
            json={"operation_id": waiting["run_id"], "successful": True},
        )
        assert wrong.status_code == 409
        stop = client.post(f"{AUTOMATION}/{waiting['run_id']}/stop")
        assert stop.status_code == 202
        assert not stop.json()["motion_may_be_active"]
        _wait_automation(client, lambda status: status["state"] == "stopped")
        confirm = client.post(
            "/api/v1/devices/p1/tip-attachment/confirm",
            json={"operation_id": waiting["confirmation_operation_id"], "successful": True},
        )
        assert confirm.status_code == 200 and confirm.json()["status"] == "attached"
    assert len(printer.scripts) == 4


def test_simulated_dry_run_keeps_live_inventory_unchanged(
    dry_run_settings: Settings, rack_database: sessionmaker[Session], printer: NavigationPrinter
) -> None:
    store = create_rack_store(rack_database, mode="simulation")
    tu = store.save_references("TU", REFERENCES)
    u = store.save_references("U", SAMPLE_REFERENCES)
    q = store.save_references("Q", CUVETTE_REFERENCES)
    settings = dry_run_settings.model_copy(
        update={
            "device_mode": "simulation",
            "simulation_commands_enabled": True,
            "p1_sample_working_height_verified_revision": u.revision,
            "p1_cuvette_working_height_verified_revision": q.revision,
        }
    )
    payload = {
        "tu": {"position_id": "A1", "expected_revision": tu.revision},
        "u": {"position_id": "A2", "expected_revision": u.revision},
        "q": {"position_id": "B2", "expected_revision": q.revision},
        "operator_confirmed": True,
    }
    app = create_app(settings)
    with TestClient(app) as client:
        app.state.device.apply_simulated_operation(
            position=Position(x=10, y=15, z=12), homed_axes=AXES
        )
        accepted = client.post(AUTOMATION, json=payload)
        assert accepted.status_code == 202, accepted.text
        _confirm_automation(client, _waiting_automation(client, "confirm_attachment"))
        _confirm_automation(client, _waiting_automation(client, "confirm_return"))
        assert (
            _wait_automation(client, lambda status: status["state"] == "completed")["mode"]
            == "simulation"
        )
    with rack_database() as session:
        tip = session.get(TipInventoryRow, ("TU", "A1"))
        assert tip is not None and tip.status == "available"
    assert not printer.scripts


def test_simulated_approach_requires_simulated_tip_and_preserves_live_inventory(
    working_settings: Settings, printer: NavigationPrinter, rack_database: sessionmaker[Session]
) -> None:
    store = create_rack_store(rack_database, mode="simulation")
    cuvette = store.save_references("Q", CUVETTE_REFERENCES)
    simulation = working_settings.model_copy(
        update={
            "device_mode": "simulation",
            "simulation_commands_enabled": True,
            "p1_cuvette_working_height_verified_revision": cuvette.revision,
        }
    )
    payload = {**REQUEST, "expected_revision": cuvette.revision}
    with TestClient(create_app(simulation)) as client:
        assert client.post(f"{CUVETTE}/approach", json=payload).status_code == 409
    app = create_app(simulation.model_copy(update={"p1_simulated_working_tip_attached": True}))
    with TestClient(app) as client:
        app.state.device.apply_simulated_operation(
            position=Position(x=10, y=15, z=12), homed_axes=AXES
        )
        result = client.post(f"{CUVETTE}/approach", json=payload)
        assert result.status_code == 200
        assert result.json()["mode"] == "simulation"
        assert result.json()["position"] == {"x": 66, "y": 56, "z": 9}
        assert client.post(RAISE, json={"operator_confirmed": True}).json()["position"] == {
            "x": 66,
            "y": 56,
            "z": 40,
        }
    with rack_database() as session:
        attachment = session.get(TipAttachmentRow, 1)
        tip = session.get(TipInventoryRow, ("TU", "A1"))
        assert attachment is not None and attachment.status == "attached"
        assert tip is not None and tip.status == "in_use"
    assert not printer.events


def test_working_approach_uses_existing_operation_lock(
    working_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    rack_database: sessionmaker[Session],
) -> None:
    async def hold_homing(executor: SimulatedExecutor, axes: HomingAxes) -> None:
        await asyncio.Future()

    monkeypatch.setattr(SimulatedExecutor, "home", hold_homing)
    rack = create_rack_store(rack_database, mode="simulation").save_references(
        "U", SAMPLE_REFERENCES
    )
    simulation = working_settings.model_copy(
        update={
            "device_mode": "simulation",
            "simulation_commands_enabled": True,
            "p1_simulated_working_tip_attached": True,
            "p1_sample_working_height_verified_revision": rack.revision,
        }
    )
    with TestClient(create_app(simulation)) as client:
        assert client.post("/api/v1/devices/p1/home", json={"axes": "all"}).status_code == 202
        response = client.post(
            f"{SAMPLE}/approach", json={**REQUEST, "expected_revision": rack.revision}
        )
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "concurrent_operation"


def test_reconcile_completed_move_with_lost_final_ack(
    settings: Settings, printer: NavigationPrinter
) -> None:
    move = f"{RACK}/positions/A4/move-to"
    recovery = "/api/v1/devices/p1/operation-recovery"
    printer.fault = "lost_final_ack"
    with TestClient(create_app(settings)) as client:
        failed = client.post(move, json=REQUEST)
        assert failed.status_code == 409, failed.text
        assert failed.json()["detail"]["code"] == "unknown_operation_outcome"
        assert client.get(move).json()["allowed"] is False
        assert len(printer.scripts) == 3
        assert printer.position == [35.0, 30.0, 5.0]

        reviewed = client.get(recovery).json()
        operation_id = reviewed["operation_id"]
        assert operation_id
        assert reviewed["position"] == {"x": 35, "y": 30, "z": 5}

        payload = {"operation_id": operation_id, "operator_confirmed": True}
        assert (
            client.post(recovery, json={**payload, "operator_confirmed": False}).status_code == 403
        )
        assert (
            client.post(recovery, json={**payload, "operation_id": str(uuid4())}).status_code == 409
        )
        printer.live_velocity = 1.0
        assert client.post(recovery, json=payload).status_code == 409
        assert settings.homing_inhibit_file.exists()
        printer.live_velocity = 0.0

        cleared = client.post(recovery, json=payload)
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["operation_id"] is None
        assert not settings.homing_inhibit_file.exists()
        assert client.get(move).json()["allowed"] is True
        assert len(printer.scripts) == 3
