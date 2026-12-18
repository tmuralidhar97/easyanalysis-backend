import asyncio
from collections.abc import Iterator
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.devices.commands import HomingAxes
from app.devices.controller import SimulatedExecutor
from app.devices.status import now
from app.main import create_app
from app.tip_inventory import TipInventoryRow

pytestmark = pytest.mark.usefixtures("rack_database")

RACK = "/api/v1/devices/p1/racks/TU"
INVENTORY = f"{RACK}/tip-inventory"
LOAD = {"action": "load", "expected_revision": 1, "operator_confirmed": True}


@pytest.fixture
def settings() -> Settings:
    return Settings(device_mode="live")


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def test_unconfirmed_positions_are_unknown(
    client: TestClient, rack_database: sessionmaker[Session]
) -> None:
    response = client.get(INVENTORY)
    assert response.status_code == 200
    result = response.json()
    rack = client.get(RACK).json()
    assert result["rack_revision"] == rack["revision"]
    assert len(result["positions"]) == rack["rows"] * rack["columns"]
    assert result["positions"][0] == {
        "rack_id": "TU",
        "position_id": "A1",
        "status": "unknown",
        "updated_at": None,
    }
    assert all(tip["status"] == "unknown" for tip in result["positions"])
    assert result["positions"][-1]["position_id"] == "D6"
    assert result["out_of_bounds"] == []
    with rack_database() as session:
        assert session.scalars(select(TipInventoryRow)).all() == []


def test_operator_load_replace_remove_and_restart(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        loaded = client.put(f"{INVENTORY}/a1", json=LOAD)
        assert loaded.status_code == 200
        assert loaded.json()["status"] == "available"
        assert loaded.json()["position_id"] == "A1"
        assert datetime.fromisoformat(loaded.json()["updated_at"]).utcoffset() is not None
        replaced = client.put(f"{INVENTORY}/A1", json={**LOAD, "action": "replace"})
        assert replaced.status_code == 200
        assert replaced.json()["status"] == "available"
        removed = client.put(f"{INVENTORY}/A1", json={**LOAD, "action": "remove"})
        assert removed.status_code == 200
        assert removed.json()["status"] == "empty"
        assert client.get(RACK).json()["revision"] == 1

    with TestClient(create_app(settings)) as restarted:
        assert restarted.get(INVENTORY).json()["positions"][0] == removed.json()
        assert restarted.put(f"{INVENTORY}/A1", json=LOAD).json()["status"] == "available"


@pytest.mark.parametrize(
    ("position", "body", "status"),
    [
        ("A1", {**LOAD, "operator_confirmed": False}, 422),
        ("A1", {**LOAD, "operator_confirmed": "true"}, 422),
        ("A1", {**LOAD, "action": "in_use"}, 422),
        ("A1", {**LOAD, "expected_revision": 9}, 409),
        ("A01", LOAD, 422),
        ("Z1", LOAD, 422),
    ],
)
def test_invalid_updates_leave_inventory_unknown(
    client: TestClient, position: str, body: dict[str, object], status: int
) -> None:
    assert client.put(f"{INVENTORY}/{position}", json=body).status_code == status
    assert client.get(INVENTORY).json()["positions"][0]["status"] == "unknown"


def test_only_pipette_tip_racks_have_inventory(client: TestClient) -> None:
    for rack_id, status in (("Q", 422), ("U", 422), ("missing", 404)):
        url = f"/api/v1/devices/p1/racks/{rack_id}/tip-inventory"
        assert client.get(url).status_code == status
        assert client.put(f"{url}/A1", json=LOAD).status_code == status


def test_in_use_is_protected_and_used_requires_replacement(
    client: TestClient, rack_database: sessionmaker[Session]
) -> None:
    updated_at = now().replace(tzinfo=None)
    with rack_database.begin() as session:
        session.add_all(
            [
                TipInventoryRow(
                    rack_id="TU", position_id="A1", status="in_use", updated_at=updated_at
                ),
                TipInventoryRow(
                    rack_id="TU", position_id="A2", status="used", updated_at=updated_at
                ),
            ]
        )
    for action in ("load", "replace", "remove"):
        response = client.put(f"{INVENTORY}/A1", json={**LOAD, "action": action})
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "tip_inventory_conflict"
    assert client.put(f"{INVENTORY}/A2", json=LOAD).status_code == 409
    snapshot = client.get(INVENTORY).json()
    assert [tip["status"] for tip in snapshot["positions"][:2]] == ["in_use", "used"]
    replacement = client.put(f"{INVENTORY}/A2", json={**LOAD, "action": "replace"})
    assert replacement.status_code == 200
    assert replacement.json()["status"] == "available"


def test_active_homing_blocks_inventory_updates(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hold_homing(executor: SimulatedExecutor, axes: HomingAxes) -> None:
        await asyncio.Future()

    monkeypatch.setattr(SimulatedExecutor, "home", hold_homing)
    simulation = settings.model_copy(
        update={"device_mode": "simulation", "simulation_commands_enabled": True}
    )
    with TestClient(create_app(simulation)) as client:
        assert client.post("/api/v1/devices/p1/home", json={"axes": "all"}).status_code == 202
        response = client.put(f"{INVENTORY}/A1", json=LOAD)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "concurrent_operation"
        assert client.get(INVENTORY).json()["positions"][0]["status"] == "unknown"


def test_resize_preserves_recorded_positions_and_shows_new_slots_as_unknown(
    client: TestClient,
) -> None:
    loaded = client.put(f"{INVENTORY}/D6", json=LOAD).json()
    settings = {"name": "Tip rack", "rack_type": "pipette_tip", "rows": 1, "columns": 2}
    assert client.put(RACK, json=settings).status_code == 200
    shrunk = client.get(INVENTORY).json()
    assert [tip["position_id"] for tip in shrunk["positions"]] == ["A1", "A2"]
    assert shrunk["out_of_bounds"] == [loaded]
    assert (
        client.put(
            f"{INVENTORY}/D6", json={**LOAD, "expected_revision": shrunk["rack_revision"]}
        ).status_code
        == 422
    )

    assert client.put(RACK, json={**settings, "rows": 27, "columns": 6}).status_code == 200
    expanded = client.get(INVENTORY).json()
    positions = {tip["position_id"]: tip for tip in expanded["positions"]}
    assert positions["D6"] == loaded
    assert positions["AA6"]["status"] == "unknown"
    assert expanded["out_of_bounds"] == []
    assert (
        client.put(
            f"{INVENTORY}/aa6", json={**LOAD, "expected_revision": expanded["rack_revision"]}
        ).json()["position_id"]
        == "AA6"
    )


@pytest.mark.parametrize(
    ("rack_id", "position_id", "status"),
    [("missing", "A2", "empty"), ("TU", "A1", "empty"), ("TU", "A2", "invalid")],
)
def test_database_constraints(
    client: TestClient,
    rack_database: sessionmaker[Session],
    rack_id: str,
    position_id: str,
    status: str,
) -> None:
    assert client.put(f"{INVENTORY}/A1", json=LOAD).status_code == 200
    with pytest.raises(IntegrityError), rack_database.begin() as session:
        session.execute(
            insert(TipInventoryRow),
            {
                "rack_id": rack_id,
                "position_id": position_id,
                "status": status,
                "updated_at": now().replace(tzinfo=None),
            },
        )
