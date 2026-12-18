from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.database import open_database
from app.devices.errors import ControlError, ControlErrorCode
from app.devices.racks import default_racks
from app.main import create_app
from app.rack_database import RackReferenceRow, SQLiteRackStorage, add_racks, read_racks
from app.schemas.racks import RackConfiguration, RackReferences

BASE = "/api/v1/devices/p1/racks"
REFERENCES = RackReferences.model_validate(
    {
        "a1": {"x": 1.125, "y": 2, "z": 3},
        "a2": {"x": 3, "y": 2, "z": 3.125},
        "b1": {"x": 1.125, "y": 5, "z": 3},
    }
)


@pytest.fixture
def settings() -> Settings:
    return Settings(device_mode="simulation")


@pytest.fixture
def migration(settings: Settings) -> Config:
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.attributes["database_url"] = settings.database_url
    return config


@pytest.fixture
def sessions(settings: Settings, migration: Config) -> Iterator[sessionmaker[Session]]:
    command.upgrade(migration, "head")
    with open_database(settings.database_url) as factory:
        yield factory


def test_upgrade_preserves_existing_racks(
    migration: Config, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    offline_backup = tmp_path / ".p1-racks.json.bak"
    offline_backup.write_bytes(b"Offline snapshot")
    (tmp_path / ".p1-racks.json").write_bytes(b"Invalid JSON must be ignored")
    command.upgrade(migration, "0001_rack_storage")
    tip, sample, cuvette = default_racks()
    existing = [
        tip.model_copy(
            update={
                "name": "Taught tips",
                "rows": 3,
                "revision": 4,
                "taught": True,
                "physically_verified": True,
                "reference_mode": "live",
                "references": REFERENCES,
            }
        ),
        RackConfiguration(
            rack_id="X",
            name="Legacy sample rack",
            rack_type="sample",
            rows=1,
            columns=1,
            revision=10,
            references=RackReferences(b1=REFERENCES.b1),
        ),
        sample,
        cuvette.model_copy(
            update={
                "revision": 8,
                "taught": True,
                "reference_mode": "simulation",
                "references": REFERENCES,
            }
        ),
    ]
    with open_database(settings.database_url) as factory:
        with factory.begin() as session:
            add_racks(session, existing)
            session.execute(text("INSERT INTO p1_rack_import_receipt VALUES (1, 'source-hash')"))
        with factory() as session:
            assert read_racks(session) == existing

        command.upgrade(migration, "head")

        with factory() as session:
            schema = inspect(session.connection())
            assert not schema.has_table("p1_rack_import_receipt")
            assert schema.has_table("p1_tip_inventory")
            assert read_racks(session) == existing
            assert session.execute(text("PRAGMA foreign_key_check")).all() == []

    with TestClient(create_app(settings)) as client:
        assert client.get(BASE).json() == [rack.model_dump(mode="json") for rack in existing]
        a2 = REFERENCES.a2
        assert a2 is not None
        assert client.get(f"{BASE}/TU/positions/A2").json()["coordinates"] == a2.model_dump()

    with TestClient(create_app(settings.model_copy(update={"device_mode": "live"}))) as client:
        simulated = client.get(f"{BASE}/Q").json()
        assert simulated["taught"] is False
        assert simulated["references"]["a1"] is None
        assert simulated["reference_mode"] == "simulation"
        assert client.get(f"{BASE}/TU").json()["physically_verified"] is True
    assert offline_backup.read_bytes() == b"Offline snapshot"


def test_clean_install_seeds_defaults_and_persists_api_writes(
    sessions: sessionmaker[Session], settings: Settings
) -> None:
    with sessions() as session:
        assert not inspect(session.connection()).has_table("p1_rack_import_receipt")
        assert read_racks(session) == []

    with TestClient(create_app(settings)) as client:
        assert client.get(BASE).json() == [rack.model_dump(mode="json") for rack in default_racks()]
        taught = client.put(f"{BASE}/TU/references", json=REFERENCES.model_dump())
        assert taught.status_code == 200
        assert taught.json()["revision"] == 2
        assert taught.json()["reference_mode"] == "simulation"

    with TestClient(create_app(settings)) as client:
        assert client.get(f"{BASE}/TU").json() == taught.json()


def test_sqlite_enforces_rack_reference_foreign_keys(sessions: sessionmaker[Session]) -> None:
    with sessions() as first, sessions() as second:
        for session in (first, second):
            assert session.connection().exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
    with pytest.raises(IntegrityError), sessions.begin() as session:
        session.add(RackReferenceRow(rack_id="missing", position_id="a1", x=1, y=2, z=3))
    with sessions() as session:
        assert session.scalar(select(RackReferenceRow)) is None


def test_sqlite_rejects_stale_revision_write(
    sessions: sessionmaker[Session], settings: Settings
) -> None:
    with TestClient(create_app(settings)) as client:
        assert [rack["rack_id"] for rack in client.get(BASE).json()] == ["TU", "U", "Q"]
    storage = SQLiteRackStorage(sessions)
    original = storage.get("TU")
    assert original is not None
    current = original.model_copy(update={"revision": 2, "name": "New name"})
    storage.save(original, current)
    with pytest.raises(ControlError) as error:
        storage.save(original, original.model_copy(update={"revision": 2, "name": "Stale edit"}))
    assert error.value.code == ControlErrorCode.RACK_REVISION_CONFLICT
    assert storage.get("TU") == current
