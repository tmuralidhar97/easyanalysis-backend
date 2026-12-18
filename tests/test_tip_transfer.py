import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.devices.status import now
from app.main import create_app
from app.tip_transfer import TipAttachmentRow

pytestmark = pytest.mark.usefixtures("rack_database")

P1 = "/api/v1/devices/p1"
RACK = f"{P1}/racks/TU"
INVENTORY = f"{RACK}/tip-inventory"
STATE = f"{P1}/tip-attachment"
PICK = f"{RACK}/positions/A2/pick-up-tip"
RETURN = f"{P1}/return-tip"
REQUEST = {"expected_revision": 2, "operator_confirmed": True}
REFERENCES = {
    "a1": {"x": 20, "y": 30, "z": 5},
    "a2": {"x": 25, "y": 30, "z": 5},
    "b1": {"x": 20, "y": 37, "z": 5},
    "manual_machine_coordinates": True,
}


class Printer:
    def __init__(self) -> None:
        self.position = [10.0, 15.0, 12.0]
        self.axes = "xyz"
        self.velocity = 0.0
        self.fail_eject = False
        self.fail_first_move = False
        self.scripts: list[str] = []
        self.entered, self.release = Event(), Event()
        self.hold_first_move = False
        self.sessions: sessionmaker[Session] | None = None

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.url.path == "/printer/gcode/script"
            assert self.sessions is not None
            with self.sessions() as session:
                row = session.get(TipAttachmentRow, 1)
                assert row is not None and row.status == "moving"
                assert row.position_id == "A2" and row.operation_id is not None
            script = json.loads(request.content)["script"]
            if script.startswith("EJECT_PIPETTE"):
                assert script.splitlines() == ["EJECT_PIPETTE", "M400"]
                self.scripts.append("eject")
                if self.fail_eject:
                    raise httpx.ReadTimeout("Lost ejection acknowledgement", request=request)
            else:
                move = script.splitlines()[3]
                self.scripts.append(move)
                if len(self.scripts) == 1 and self.hold_first_move:
                    self.entered.set()
                    assert await asyncio.to_thread(self.release.wait, 5)
                if len(self.scripts) == 1 and self.fail_first_move:
                    raise httpx.ReadTimeout("Lost move acknowledgement", request=request)
                for word in move.split()[1:]:
                    if word[0] in "XYZ":
                        self.position["XYZ".index(word[0])] += float(word[1:])
            return httpx.Response(200, json={"result": "ok"})
        if request.url.path == "/printer/info":
            return httpx.Response(200, json={"result": {"state": "ready"}})
        assert request.url.path == "/printer/objects/query"
        return httpx.Response(
            200,
            json={
                "result": {
                    "eventtime": 1000,
                    "status": {
                        "webhooks": {"state": "ready"},
                        "print_stats": {"state": "standby"},
                        "idle_timeout": {"state": "Idle"},
                        "motion_report": {"live_velocity": self.velocity},
                        "toolhead": {
                            "homed_axes": self.axes,
                            "position": self.position,
                            "print_time": 10,
                            "estimated_print_time": 11,
                            "axis_minimum": [0, 0, 0],
                            "axis_maximum": [100, 100, 100],
                        },
                        "gcode_move": {"position": self.position},
                        "configfile": {"settings": {}},
                    },
                }
            },
        )


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        device_mode="live",
        machine_control_enabled=True,
        rack_navigation_enabled=True,
        rack_navigation_safe_z_mm=40,
        rack_navigation_xy_speed_mm_s=20,
        rack_navigation_z_speed_mm_s=2,
        rack_navigation_tolerance_mm=0.1,
        p1_tip_transfer_enabled=True,
        homing_inhibit_file=tmp_path / "operation",
    )


@pytest.fixture
def printer(monkeypatch: pytest.MonkeyPatch, rack_database: sessionmaker[Session]) -> Printer:
    machine = Printer()
    machine.sessions = rack_database
    async_client = httpx.AsyncClient

    def mock_client(**kwargs: Any) -> httpx.AsyncClient:
        return async_client(transport=httpx.MockTransport(machine.handle), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    return machine


def _initialize(client: TestClient) -> None:
    assert client.get(STATE).json()["status"] == "unknown"
    assert client.post(PICK, json=REQUEST).status_code == 409
    initial = client.post(
        f"{STATE}/reconcile", json={"outcome": "empty", "operator_confirmed": True}
    )
    assert initial.status_code == 200, initial.text
    assert initial.json()["status"] == "empty"
    assert client.put(f"{RACK}/references", json=REFERENCES).json()["revision"] == 2
    assert client.put(f"{INVENTORY}/A2", json={**REQUEST, "action": "load"}).status_code == 200


def _tip_status(client: TestClient) -> str:
    return client.get(INVENTORY).json()["positions"][1]["status"]


def _confirm(client: TestClient, operation: dict[str, Any], successful: bool = True) -> str:
    response = client.post(
        f"{STATE}/confirm",
        json={"operation_id": operation["operation_id"], "successful": successful},
    )
    assert response.status_code == 200, response.text
    return response.json()["status"]


def test_pickup_and_return_use_original_slot_and_require_confirmation(
    settings: Settings, printer: Printer
) -> None:
    settings = settings.model_copy(update={"p1_tip_return_z_offset_mm": 1})
    with TestClient(create_app(settings)) as client:
        _initialize(client)
        pending = client.post(PICK, json=REQUEST).json()
        assert pending["status"] == "awaiting_confirmation"
        assert pending["operation"] == "pickup"
        assert pending["position_id"] == "A2"
        assert printer.scripts == [
            "G1 Z28.0 F120",
            "G1 X15.0 Y15.0 F1200",
            "G1 Z-35.0 F120",
            "G1 Z35.0 F120",
        ]
        assert _tip_status(client) == "available"
        assert client.post(RETURN, json=REQUEST).status_code == 409
        assert (
            client.put(f"{INVENTORY}/A2", json={**REQUEST, "action": "remove"}).status_code == 409
        )
        assert client.put(f"{RACK}/references", json=REFERENCES).status_code == 409
        assert (
            client.post(f"{P1}/raise-to-safe-height", json={"operator_confirmed": True}).status_code
            == 409
        )
        assert (
            client.post(
                f"{STATE}/confirm", json={"operation_id": str(uuid4()), "successful": True}
            ).status_code
            == 409
        )

    with TestClient(create_app(settings)) as restarted:
        assert restarted.get(STATE).json() == pending
        assert _confirm(restarted, pending) == "attached"
        assert _tip_status(restarted) == "in_use"
        assert restarted.post(PICK, json=REQUEST).status_code == 409
        printer.position[:] = [30, 44, 40]
        returning = restarted.post(RETURN, json=REQUEST).json()
        assert returning["status"] == "awaiting_confirmation"
        assert returning["operation"] == "return"
        assert returning["position_id"] == "A2"
        assert printer.scripts[-4:] == [
            "G1 X-5.0 Y-14.0 F1200",
            "G1 Z-34.0 F120",
            "eject",
            "G1 Z34.0 F120",
        ]
        assert _tip_status(restarted) == "in_use"
        assert _confirm(restarted, returning) == "empty"
        assert _tip_status(restarted) == "used"
        assert printer.position == [25, 30, 40]
        assert not settings.homing_inhibit_file.exists()


def test_rejects_bad_readiness_revision_inventory_and_clearance_before_commands(
    settings: Settings, printer: Printer
) -> None:
    with TestClient(create_app(settings)) as client:
        _initialize(client)
        assert client.post(PICK, json={**REQUEST, "expected_revision": 1}).status_code == 409
        assert client.post(PICK, json={**REQUEST, "operator_confirmed": False}).status_code == 403
        assert client.post(f"{RACK}/positions/A1/pick-up-tip", json=REQUEST).status_code == 409
        assert client.post(f"{RACK}/positions/A99/pick-up-tip", json=REQUEST).status_code == 422
        printer.axes = "xy"
        assert client.post(PICK, json=REQUEST).status_code == 409
        printer.axes, printer.velocity = "xyz", 1
        assert client.post(PICK, json=REQUEST).status_code == 409
        assert client.get(STATE).json()["status"] == "empty"
        assert _tip_status(client) == "available"
        assert printer.scripts == []


def test_timeout_stops_sequence_and_ejection_is_not_replayed(
    settings: Settings, printer: Printer
) -> None:
    with TestClient(create_app(settings)) as client:
        _initialize(client)
        assert _confirm(client, client.post(PICK, json=REQUEST).json()) == "attached"
        printer.fail_eject = True
        response = client.post(RETURN, json=REQUEST)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "unknown_operation_outcome"
        assert printer.scripts[-2:] == ["G1 Z-35.0 F120", "eject"]
        assert settings.homing_inhibit_file.is_file()
        state = client.get(STATE).json()
        assert state["status"] == "unresolved"
        assert _tip_status(client) == "unknown"
        assert client.post(RETURN, json=REQUEST).status_code == 409

    with TestClient(create_app(settings)) as restarted:
        assert restarted.post(RETURN, json=REQUEST).status_code == 409
        assert restarted.get(STATE).json() == state
        reconcile = {
            "operation_id": state["operation_id"],
            "outcome": "returned",
            "operator_confirmed": True,
        }
        printer.velocity = 1
        assert restarted.post(f"{STATE}/reconcile", json=reconcile).status_code == 409
        printer.velocity = 0
        assert restarted.post(f"{STATE}/reconcile", json=reconcile).json()["status"] == "empty"
        assert _tip_status(restarted) == "used"
        assert not settings.homing_inhibit_file.exists()
        assert printer.scripts.count("eject") == 1
        assert printer.scripts[-1] == "eject"


def test_launch_recovers_persisted_interruption_without_dispatch(
    settings: Settings, printer: Printer, rack_database: sessionmaker[Session]
) -> None:
    with TestClient(create_app(settings)) as client:
        _initialize(client)
    interrupted = uuid4()
    with rack_database.begin() as session:
        row = session.get(TipAttachmentRow, 1)
        assert row is not None
        row.status = "moving"
        row.rack_id, row.position_id, row.rack_revision = "TU", "A2", 2
        row.operation, row.operation_id = "pickup", interrupted
        row.updated_at = now().replace(tzinfo=None)
    with TestClient(create_app(settings)) as client:
        assert client.get(STATE).json()["status"] == "unresolved"
        assert _tip_status(client) == "unknown"
        assert client.post(PICK, json=REQUEST).status_code == 409
        assert printer.scripts == []


def test_lost_first_move_ack_does_not_issue_later_motion(
    settings: Settings, printer: Printer
) -> None:
    with TestClient(create_app(settings)) as client:
        _initialize(client)
        printer.fail_first_move = True
        assert client.post(PICK, json=REQUEST).status_code == 409
        assert client.get(STATE).json()["status"] == "unresolved"
        assert _tip_status(client) == "unknown"
        assert client.post(PICK, json=REQUEST).status_code == 409
        assert printer.scripts == ["G1 Z28.0 F120"]


def test_failed_pickup_confirmation_preserves_origin_for_reconciliation(
    settings: Settings, printer: Printer
) -> None:
    with TestClient(create_app(settings)) as client:
        _initialize(client)
        pending = client.post(PICK, json=REQUEST).json()
        assert _confirm(client, pending, successful=False) == "unresolved"
        assert _tip_status(client) == "unknown"
        assert client.post(PICK, json=REQUEST).status_code == 409
        body = {
            "operation_id": pending["operation_id"],
            "outcome": "attached",
            "operator_confirmed": True,
        }
        assert client.post(f"{STATE}/reconcile", json=body).json()["status"] == "attached"
        assert _tip_status(client) == "in_use"
        assert "eject" not in printer.scripts


def test_sequence_locks_other_mutations_and_movement(settings: Settings, printer: Printer) -> None:
    with TestClient(create_app(settings)) as client, ThreadPoolExecutor(max_workers=1) as pool:
        _initialize(client)
        printer.hold_first_move = True
        pending = pool.submit(client.post, PICK, json=REQUEST)
        try:
            assert printer.entered.wait(5)
            for response in (
                client.post(PICK, json=REQUEST),
                client.post(f"{P1}/home", json={"axes": "all"}),
                client.put(f"{RACK}/references", json=REFERENCES),
                client.put(f"{INVENTORY}/A2", json={**REQUEST, "action": "remove"}),
            ):
                assert response.status_code == 409
                assert response.json()["detail"]["code"] == "concurrent_operation"
        finally:
            printer.release.set()
        assert pending.result(timeout=5).json()["status"] == "awaiting_confirmation"


def test_simulation_cannot_change_live_inventory_or_attachment(
    settings: Settings, printer: Printer
) -> None:
    with TestClient(create_app(settings)) as client:
        _initialize(client)
        before = client.get(STATE).json()
    simulation = settings.model_copy(update={"device_mode": "simulation"})
    with TestClient(create_app(simulation)) as client:
        for response in (
            client.post(PICK, json=REQUEST),
            client.post(RETURN, json=REQUEST),
            client.post(
                f"{STATE}/reconcile", json={"outcome": "empty", "operator_confirmed": True}
            ),
            client.put(f"{INVENTORY}/A2", json={**REQUEST, "action": "remove"}),
        ):
            assert response.status_code == 403
        assert client.get(STATE).json()["mode"] == "simulation"
    with TestClient(create_app(settings)) as client:
        assert client.get(STATE).json() == before
        assert _tip_status(client) == "available"
        assert printer.scripts == []
