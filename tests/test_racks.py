import asyncio
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.devices.commands import HomingAxes
from app.devices.controller import SimulatedExecutor
from app.devices.errors import ControlError
from app.devices.racks import RackPositionCalculator, default_racks
from app.devices.status import Position
from app.main import create_app
from app.rack_database import RackRow, create_rack_store
from app.schemas.racks import RackReferences

pytestmark = pytest.mark.usefixtures("rack_database")

BASE = "/api/v1/devices/p1/racks"
REFERENCES = RackReferences(
    a1=Position(x=10, y=20, z=30),
    a2=Position(x=13, y=24, z=31),
    b1=Position(x=2, y=26, z=28),
)


@pytest.fixture
def settings() -> Settings:
    return Settings(device_mode="simulation")


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def test_default_configurations(client: TestClient) -> None:
    response = client.get(BASE)
    assert response.status_code == 200
    racks = response.json()
    assert [(r["rack_id"], r["name"], r["rack_type"], r["rows"], r["columns"]) for r in racks] == [
        ("TU", "Pipette tip rack", "pipette_tip", 4, 6),
        ("U", "Original sample rack", "original_sample", 2, 6),
        ("Q", "Cuvette rack", "cuvette", 4, 5),
    ]
    for rack in racks:
        assert rack["references"] == {"a1": None, "a2": None, "b1": None}
        assert rack["revision"] == 1
        assert rack["taught"] is rack["physically_verified"] is False
        assert client.get(f"{BASE}/{rack['rack_id']}").json() == rack
    assert client.get(f"{BASE}/missing").status_code == 404


@pytest.mark.parametrize(
    ("position_id", "expected"),
    [
        ("A1", Position(x=10, y=20, z=30)),
        ("A2", Position(x=13, y=24, z=31)),
        ("B1", Position(x=2, y=26, z=28)),
        ("B3", Position(x=8, y=34, z=30)),
        ("D6", Position(x=1, y=58, z=29)),
    ],
)
def test_rotated_rack_with_unequal_spacing_and_planar_z(
    position_id: str, expected: Position
) -> None:
    rack = default_racks()[0].model_copy(update={"references": REFERENCES, "taught": True})
    result = RackPositionCalculator().calculate(rack, position_id)
    assert result.coordinates == expected
    assert result.physically_verified is False


@pytest.mark.parametrize(
    "position_id", ["", "AA1", "E1", "A7", "A0", "A01", "1A", "A-1", "A 1", "A1 "]
)
def test_invalid_position_identifiers(position_id: str) -> None:
    rack = default_racks()[0].model_copy(update={"references": REFERENCES, "taught": True})
    with pytest.raises(ControlError, match="Position ID is invalid"):
        RackPositionCalculator().calculate(rack, position_id)


@pytest.mark.parametrize("missing", ["a1", "a2", "b1"])
def test_missing_references(client: TestClient, missing: str) -> None:
    assert client.get(f"{BASE}/TU/positions/A1").status_code == 409
    assert client.get(f"{BASE}/TU/positions").status_code == 409
    body = REFERENCES.model_dump(exclude={missing})
    response = client.put(f"{BASE}/TU/references", json=body)
    assert response.status_code == 422
    assert missing.upper() in response.json()["detail"]["message"]


@pytest.mark.parametrize(
    ("reference", "value"),
    [
        ("a1", {"x": "10", "y": 20, "z": 30}),
        ("a1", {"x": True, "y": 20, "z": 30}),
        ("a1", {"x": 10, "y": 20}),
        ("a2", {"x": 10, "y": 20, "z": 30}),
        ("b1", {"x": 4, "y": 12, "z": 28}),
    ],
)
def test_invalid_or_degenerate_references(
    client: TestClient, reference: str, value: dict[str, Any]
) -> None:
    response = client.put(
        f"{BASE}/TU/references", json={**REFERENCES.model_dump(), reference: value}
    )
    assert response.status_code == 422
    assert client.get(f"{BASE}/TU").json()["revision"] == 1


def test_non_finite_references(client: TestClient) -> None:
    body = REFERENCES.model_dump_json().replace('"x":10.0', '"x":1e999')
    response = client.put(
        f"{BASE}/TU/references", content=body, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("field", "value"),
    [("rows", 0), ("columns", -1), ("rows", True), ("columns", "6"), ("rows", 1.5)],
)
def test_invalid_dimensions(client: TestClient, field: str, value: object) -> None:
    body = {"name": "Tip rack", "rack_type": "pipette_tip", "rows": 4, "columns": 6}
    response = client.put(f"{BASE}/TU", json={**body, field: value})
    assert response.status_code == 422
    assert client.get(f"{BASE}/TU").json()["revision"] == 1


@pytest.mark.parametrize(
    ("rows", "columns", "keys", "position_id", "coordinates"),
    [
        (1, 6, {"a1", "a2"}, "A6", {"x": 25, "y": 40, "z": 35}),
        (4, 1, {"a1", "b1"}, "D1", {"x": -14, "y": 38, "z": 24}),
        (1, 1, {"a1"}, "A1", {"x": 10, "y": 20, "z": 30}),
        (27, 1, {"a1", "b1"}, "AA1", {"x": -198, "y": 176, "z": -22}),
    ],
)
def test_narrow_racks(
    client: TestClient,
    rows: int,
    columns: int,
    keys: set[str],
    position_id: str,
    coordinates: dict[str, int],
) -> None:
    body = {"name": "Tip rack", "rack_type": "pipette_tip", "rows": rows, "columns": columns}
    assert client.put(f"{BASE}/TU", json=body).status_code == 200
    taught = client.put(f"{BASE}/TU/references", json=REFERENCES.model_dump(include=keys))
    assert taught.status_code == 200
    result = client.get(f"{BASE}/TU/positions/{position_id.lower()}").json()
    assert result["position_id"] == position_id
    assert result["coordinates"] == coordinates
    positions = client.get(f"{BASE}/TU/positions").json()
    assert len(positions) == rows * columns
    assert positions[0]["position_id"] == "A1"
    assert positions[-1] == result


def test_revision_invalidation_and_persistence(
    settings: Settings, rack_database: sessionmaker[Session]
) -> None:
    body = {"name": "Tip rack", "rack_type": "pipette_tip", "rows": 4, "columns": 6}
    with TestClient(create_app(settings)) as client:
        taught = client.put(f"{BASE}/TU/references", json=REFERENCES.model_dump()).json()
        assert taught["taught"] is True
        assert taught["physically_verified"] is False
        assert taught["revision"] == 2
        assert client.put(f"{BASE}/TU/references", json=REFERENCES.model_dump()).json() == taught
        assert client.put(f"{BASE}/TU", json=body).json()["taught"] is True
        positions = client.get(f"{BASE}/TU/positions").json()
        assert len(positions) == 24
        assert positions[-1]["position_id"] == "D6"
        assert all(position["physically_verified"] is False for position in positions)
    # A future verification workflow can populate this field in storage.
    with rack_database.begin() as session:
        row = session.get(RackRow, "TU")
        assert row is not None
        row.physically_verified = True

    with TestClient(create_app(settings)) as restarted:
        rack = restarted.get(f"{BASE}/TU").json()
        assert rack == {**taught, "name": body["name"], "revision": 3, "physically_verified": True}
        assert restarted.get(f"{BASE}/TU/positions/D6").json()["physically_verified"] is False
        resized = restarted.put(f"{BASE}/TU", json={**body, "rows": 3}).json()
        assert resized["revision"] == 4
        assert resized["taught"] is resized["physically_verified"] is False
        assert resized["references"] == REFERENCES.model_dump()
        assert restarted.get(f"{BASE}/TU/positions/A1").status_code == 409
        retaught = restarted.put(f"{BASE}/TU/references", json=REFERENCES.model_dump()).json()
        assert retaught["taught"] is True
        assert retaught["revision"] == 5

    with TestClient(create_app(settings)) as restarted:
        assert restarted.get(f"{BASE}/TU").json() == retaught
        corner = restarted.get(f"{BASE}/TU/positions/C6").json()
        assert corner["coordinates"] == {"x": 9, "y": 52, "z": 31}


def test_changed_references_reset_verification(rack_database: sessionmaker[Session]) -> None:
    store = create_rack_store(rack_database, mode="simulation")
    rack = store.save_references("TU", REFERENCES)
    with rack_database.begin() as session:
        row = session.get(RackRow, "TU")
        assert row is not None
        row.physically_verified = True
    changed = REFERENCES.model_copy(update={"a2": Position(x=14, y=24, z=31)})
    updated = store.save_references(rack.rack_id, changed)
    assert updated.revision == rack.revision + 1
    assert updated.taught is True
    assert updated.physically_verified is False


def test_failed_persistence_leaves_configuration_unchanged(
    rack_database: sessionmaker[Session],
) -> None:
    store = create_rack_store(rack_database, mode="simulation")
    rack = store.save_references("TU", REFERENCES)
    with rack_database.begin() as session:
        session.execute(
            text(
                "CREATE TRIGGER reject_reference_write BEFORE INSERT ON p1_rack_references "
                "BEGIN SELECT RAISE(ABORT, 'rejected reference'); END"
            )
        )
    changed = REFERENCES.model_copy(update={"a2": Position(x=14, y=24, z=31)})
    with pytest.raises(ControlError, match="Could not save"):
        store.save_references("TU", changed)
    assert store.get("TU") == rack


def test_active_homing_blocks_rack_mutations(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hold_homing(executor: SimulatedExecutor, axes: HomingAxes) -> None:
        await asyncio.Future()

    monkeypatch.setattr(SimulatedExecutor, "home", hold_homing)
    app = create_app(settings.model_copy(update={"simulation_commands_enabled": True}))
    with TestClient(app) as client:
        assert client.post("/api/v1/devices/p1/home", json={"axes": "all"}).status_code == 202
        assert client.get(f"{BASE}/TU").status_code == 200
        body = {"name": "Tip rack", "rack_type": "pipette_tip", "rows": 4, "columns": 6}
        for path, payload in (
            (f"{BASE}/TU", body),
            (f"{BASE}/TU/references", REFERENCES.model_dump()),
        ):
            response = client.put(path, json=payload)
            assert response.status_code == 409
            assert response.json()["detail"]["code"] == "concurrent_operation"
        rack = client.get(f"{BASE}/TU").json()
        assert rack["revision"] == 1
        assert rack["taught"] is False


def test_live_rack_writes_persist_without_moonraker(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, rack_database: sessionmaker[Session]
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Rack configuration contacted Moonraker: {request.method} {request.url.path}")

    original_client = httpx.AsyncClient

    def mock_client(**kwargs: Any) -> httpx.AsyncClient:
        return original_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    with TestClient(create_app(settings.model_copy(update={"device_mode": "live"}))) as client:
        body = {"name": "Tip rack", "rack_type": "pipette_tip", "rows": 3, "columns": 6}
        resized = client.put(f"{BASE}/TU", json=body)
        assert resized.status_code == 200
        assert resized.json()["rows"] == 3

        taught = client.put(
            f"{BASE}/TU/references",
            json={**REFERENCES.model_dump(), "manual_machine_coordinates": True},
        )
        assert taught.status_code == 200
        assert taught.json()["taught"] is True

    rack = create_rack_store(rack_database, mode="live").get("TU")
    assert rack.rows == 3
    assert rack.references == REFERENCES
