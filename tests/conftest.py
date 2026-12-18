from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker

from app.database import open_database
from app.devices.safety import SafetyEvidence, Station, TravelLimits, ValidatedHardware
from app.devices.status import AXES, DeviceStatus, Position
from app.rack_database import RackRow


@pytest.fixture(autouse=True)
def isolate_database_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = str(URL.create("sqlite", database=(tmp_path / "racks.db").as_posix()))
    monkeypatch.setenv("DATABASE_URL", url)
    return url


@pytest.fixture(autouse=True)
def isolate_p1_inhibit_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOMING_INHIBIT_FILE", str(tmp_path / "p1-operation"))


@pytest.fixture
def rack_database(isolate_database_settings: str) -> Iterator[sessionmaker[Session]]:
    with open_database(isolate_database_settings) as sessions:
        with sessions.begin() as session:
            RackRow.metadata.create_all(session.connection())
        yield sessions


@pytest.fixture
def observed_at() -> datetime:
    return datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def telemetry(observed_at: datetime) -> DeviceStatus:
    return DeviceStatus(
        mode="simulation",
        connected=True,
        firmware_state="ready",
        homed_axes=sorted(AXES),
        position=Position(x=0, y=0, z=2),
        job_state="standby",
        observed_at=observed_at,
        detail="Synthetic test fixture.",
    )


@pytest.fixture
def evidence() -> SafetyEvidence:
    return SafetyEvidence(
        hardware=ValidatedHardware(
            limits=TravelLimits(
                minimum=Position(x=-5, y=-5, z=0),
                maximum=Position(x=5, y=5, z=5),
            ),
            safe_travel_height=2,
            homing_procedures=frozenset({AXES, frozenset({"z"})}),
            stations=(Station("fixture", Position(x=1, y=2, z=2)),),
        ),
        physical_conditions_safe=True,
        path_is_clear=lambda start, target: True,
    )
